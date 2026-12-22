import asyncio
import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

from Tools.TFUpdater.emugif import rom_sync
from tf_mcp import Updater


class MCPUpdateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        for directory in ("card/GBA", "db", "downloads", "backup/gba"):
            (self.root / directory).mkdir(parents=True)
        self.rom = self.root / "card/GBA/007.gba"
        self.backup = self.root / "backup/gba/007.gba"
        self.metadata = self.rom.with_name("metadata.pegasus.txt")
        self.db = self.root / "db/gba.json"
        self.source = self.root / "downloads/new.gba"
        self.rom.write_bytes(b"old fixture")
        self.backup.write_bytes(self.rom.read_bytes())
        self.source.write_bytes(b"verified new fixture")
        self.initial_metadata = b"collection: GBA\nlaunch: emulator {file.path}\n\ngame: Fixture\nfile: 007.gba\n"
        self.metadata.write_bytes(self.initial_metadata)
        self.write_json(self.db, {"platform": "GBA", "games": [
            {"game": "Fixture", "id": "fixture-id", "file": "007.gba", "roms": ["007.gba"]},
        ]})
        self.config = self.root / "config.json"
        self.catalog = self.root / "catalog.json"
        self.write_json(self.config, {"roms_root": "card", "jsondb_dir": "db", "download_dir": "downloads",
                                      "nas_root": "backup", "nas_folders": {"gba": "gba"}})
        release = rom_sync.normalize({"id": "12345", "title": "Fixture", "consoleType": "gba", "roms": [
            {"extension": "gba", "romSize": self.source.stat().st_size,
             "romSHA1": hashlib.sha1(self.source.read_bytes()).hexdigest()},
        ]})
        self.write_json(self.catalog, {"games": [release]})

    @staticmethod
    def write_json(path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def preview(self, updater, source="new.gba"):
        return updater.preview("gba", "fixture-id", source, "12345")

    def assert_applied(self):
        self.assertEqual(self.rom.read_bytes(), self.source.read_bytes())
        self.assertEqual(self.backup.read_bytes(), self.source.read_bytes())
        self.assertEqual(self.metadata.read_bytes(), self.initial_metadata)
        games = json.loads(self.db.read_bytes())["games"]
        self.assertEqual([row["id"] for row in games], ["fixture-id"])
        self.assertEqual(games[0]["rom_hashes"][0]["sha256_full"],
                         hashlib.sha256(self.source.read_bytes()).hexdigest())

    def test_stale_target_source_and_metadata(self):
        updater = Updater(self.config, self.catalog)
        for path in (self.rom, self.metadata, self.source, self.config, self.backup):
            with self.subTest(path=path):
                original = path.read_bytes()
                preview = self.preview(updater)
                self.assertEqual(preview["status"], "ready", preview)
                path.write_bytes(original + b"changed")
                result = updater.apply(preview["plan_id"])
                self.assertEqual(result["status"], "stale", result)
                path.write_bytes(original)
                self.assertEqual(self.backup.read_bytes(), b"old fixture")

    def test_invalid_source_and_multiple_files_rejected(self):
        updater = Updater(self.config, self.catalog)
        for path in ("../catalog.json", str(self.source)):
            self.assertEqual(self.preview(updater, path)["status"], "failed")
        self.metadata.write_bytes(self.initial_metadata + b"file: other.gba\n")
        self.assertEqual(self.preview(updater)["status"], "failed")
        self.assertEqual(self.rom.read_bytes(), b"old fixture")

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "MCP SDK is an optional dependency")
    def test_mcp_stdio_preview_and_apply(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def exercise():
            parameters = StdioServerParameters(
                command=sys.executable,
                args=[str(Path(__file__).resolve().parents[1] / "tf_mcp.py"),
                      "--config", str(self.config), "--catalog", str(self.catalog)],
            )
            async with stdio_client(parameters) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                self.assertEqual({tool.name for tool in tools.tools}, {"preview_rom_update", "apply_rom_update"})

                async def call(name, arguments):
                    result = await session.call_tool(name, arguments)
                    self.assertFalse(result.isError, result)
                    self.assertEqual(len(result.content), 1)
                    self.assertIsNone(result.structuredContent)
                    return json.loads(result.content[0].text)

                original_db = self.db.read_bytes()
                preview = await call("preview_rom_update", {
                    "platform": "gba", "game": "fixture-id", "source": "new.gba", "emugif_id": "12345",
                })
                self.assertEqual(preview["status"], "ready", preview)
                self.assertEqual(self.rom.read_bytes(), b"old fixture")
                self.assertEqual(self.db.read_bytes(), original_db)
                self.assertEqual(self.backup.read_bytes(), b"old fixture")
                arguments = {"plan_id": preview["plan_id"]}
                result = await call("apply_rom_update", arguments)
                self.assertEqual(result["status"], "applied", result)
                self.assertTrue(result["nas_verified"])
                self.assert_applied()
                log = self.root / ".tf-mcp" / result["log"]
                self.assertIn("NAS 回读通过", log.read_text(encoding="utf-8"))
                self.assertEqual((await call("apply_rom_update", arguments))["status"], "already_applied")
                self.assertEqual((await call("apply_rom_update", {"plan_id": "../config"}))["status"], "unknown_plan")

        asyncio.run(exercise())
