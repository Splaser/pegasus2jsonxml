import asyncio
import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def prepare_batch(self):
        config = json.loads(self.config.read_bytes())
        db = json.loads(self.db.read_bytes())
        catalog = json.loads(self.catalog.read_bytes())
        second = self.rom.with_name("008.gba")
        second.write_bytes(b"old second")
        self.metadata.write_bytes(self.initial_metadata + b"\ngame: Second\nfile: 008.gba\n")
        db["games"].append({"game": "Second", "id": "second", "file": second.name, "roms": [second.name]})
        self.write_json(self.db, db)
        second_payload = b"updated second"
        (self.source.parent / "second.gba").write_bytes(second_payload)
        catalog["games"].append(self.release("12346", "Second", "gba", "gba", [second_payload]))
        self.write_json(self.catalog, catalog)
        config["folder_updates"] = {"GBA": {"releases": {
            "fixture-id": {"emugif_id": "12345"}, "second": {"emugif_id": "12346"},
        }}}
        self.write_json(self.config, config)
        return second

    @staticmethod
    def release(identifier, title, platform, extension, payloads):
        return rom_sync.normalize({"id": identifier, "title": title, "consoleType": platform, "roms": [
            {"extension": extension, "romSize": len(payload), "romSHA1": hashlib.sha1(payload).hexdigest(),
             "discId": index} for index, payload in enumerate(payloads)
        ]})

    def test_platform_plan_stale_or_missing_source_does_not_add_writes(self):
        second = self.prepare_batch()
        updater = Updater(self.config, self.catalog)
        self.assertEqual(updater.preview_platform("gba", "../")["status"], "failed")
        preview = updater.preview_platform("gba")
        self.assertEqual(preview["games"], 2, preview)
        self.source.write_bytes(b"edited after preview")
        result = updater.apply(preview["plan_id"])
        self.assertEqual(result["status"], "stale", result)
        self.assertEqual(self.rom.read_bytes(), b"old fixture")
        self.assertEqual(second.read_bytes(), b"old second")

        preview = updater.preview_platform("gba")
        self.assertEqual(preview["games"], 1, preview)
        self.assertEqual(preview["counts"]["缺少来源"], 1)
        self.source.write_bytes(b"verified new fixture")
        result = updater.apply(preview["plan_id"])
        self.assertEqual(result["status"], "applied", result)
        self.assertEqual(result["games_verified"], 1)
        self.assertEqual(self.rom.read_bytes(), b"old fixture")
        self.assertEqual(second.read_bytes(), b"updated second")

    def test_platform_stops_after_backup_failure_and_reports_progress(self):
        second = self.prepare_batch()
        updater = Updater(self.config, self.catalog)
        preview = updater.preview_platform("gba")
        with patch("tf_mcp.nas_backup.sync", side_effect=OSError("unavailable")):
            result = updater.apply(preview["plan_id"])
        self.assertEqual(result["status"], "partial", result)
        self.assertEqual(result["stage"], "nas")
        self.assertEqual(result["games_verified"], 1)
        self.assertEqual(result["nas_verified"], 0)
        self.assertEqual(result["backup_pending"], "Fixture")
        self.assertEqual(second.read_bytes(), b"old second")
        self.assertEqual(self.rom.read_bytes(), self.source.read_bytes())
        self.assertEqual(updater.apply(preview["plan_id"])["status"], "already_processed")

    def test_single_game_backup_can_resume_without_an_update_plan_or_source(self):
        updater = Updater(self.config, self.catalog)
        preview = self.preview(updater)
        with patch("tf_mcp.nas_backup.sync", side_effect=OSError("offline")):
            result = updater.apply(preview["plan_id"])
        self.assertEqual(result["status"], "partial", result)
        self.assertEqual(result["stage"], "nas")
        self.assertEqual(result["roms_verified"], 1)
        self.assertEqual(result["backup_pending"], "Fixture")
        self.source.unlink()
        rom = self.rom.read_bytes()
        db = self.db.read_bytes()
        updater = Updater(self.config, self.catalog)
        self.assertEqual(updater.backup("gba", "Fixture")["status"], "ready")
        self.assertEqual(self.backup.read_bytes(), b"old fixture")
        self.rom.write_bytes(b"card changed")
        self.assertEqual(updater.backup("gba", "Fixture", apply=True)["status"], "failed")
        self.assertEqual(updater.backup("gba", "", apply=True)["status"], "failed")
        self.assertEqual(self.backup.read_bytes(), b"old fixture")
        self.rom.write_bytes(rom)
        result = updater.backup("gba", "Fixture", apply=True)
        self.assertEqual(result["status"], "backed_up", result)
        self.assertTrue(result["nas_verified"])
        self.assertEqual(self.backup.read_bytes(), rom)
        self.assertEqual(self.rom.read_bytes(), rom)
        self.assertEqual(self.db.read_bytes(), db)
        self.assertEqual(self.metadata.read_bytes(), self.initial_metadata)
        self.assertEqual(updater.backup("gba", "Fixture", apply=True)["status"], "backed_up")

    def test_platform_selects_the_new_local_release_on_the_installed_branch(self):
        branch = self.source.parent / "staged"
        branch.mkdir()
        self.source.replace(branch / self.source.name)
        wrong = b"another translator"
        (branch / "other.gba").write_bytes(wrong)
        releases = [self.release("10", "Fixture", "gba", "gba", [self.rom.read_bytes()]),
                    self.release("20", "Fixture", "gba", "gba", [(branch / self.source.name).read_bytes()]),
                    self.release("30", "Fixture", "gba", "gba", [wrong]),
                    self.release("40", "Fixture", "gba", "gba", [b"not downloaded"])]
        for index, release in enumerate(releases, 1):
            release.update(orgTitle="Fixture", language="简", sourceRom="Other" if index == 3 else "Original",
                           publishTime=index)
        self.write_json(self.catalog, {"games": releases})
        updater = Updater(self.config, self.catalog)
        preview = updater.preview_platform("gba", "staged")
        self.assertEqual(preview["status"], "ready", preview)
        self.assertEqual([entry["emugif_id"] for entry in preview["sample"]], ["20"])
        self.assertEqual(preview["games_missing_latest"], 1)
        self.assertEqual(preview["missing_latest_sample"], [
            {"game": "Fixture", "installed_emugif_ids": ["10"], "latest_emugif_id": "40",
             "missing": [{"rom_path": "007.gba", "extension": "gba", "size": len(b"not downloaded")}]},
        ])
        result = updater.apply(preview["plan_id"])
        self.assertEqual(result["status"], "applied", result)
        self.assertEqual(self.rom.read_bytes(), (branch / self.source.name).read_bytes())
        preview = updater.preview_platform("gba", "staged")
        self.assertEqual(preview["status"], "no_updates", preview)
        self.assertEqual(preview["counts"], {"新版缺少来源": 1})
        self.assertEqual(preview["missing_latest_sample"][0]["installed_emugif_ids"], ["20"])

    def test_platform_multidisc_preserves_playlist_and_backs_up_all_members(self):
        card = self.root / "card/PS1"
        nas = self.root / "backup/ps1"
        card.mkdir()
        nas.mkdir()
        playlist = b"a.pbp\nb.pbp\n"
        (card / "game.m3u").write_bytes(playlist)
        for name in ("a.pbp", "b.pbp"):
            (card / name).write_bytes(b"old disc")
        metadata = "collection: PS1\nlaunch: emulator {file.path}\n\ngame: Multi\n"
        paths = ["game.m3u", "a.pbp", "b.pbp"]
        (card / "metadata.pegasus.txt").write_text(metadata + "".join(f"file: {name}\n" for name in paths),
                                                  encoding="utf-8")
        self.write_json(self.root / "db/ps1.json", {"platform": "PS1", "games": [
            {"game": "Multi", "id": "multi", "file": paths[0], "roms": paths},
        ]})
        config = json.loads(self.config.read_bytes())
        config["nas_folders"]["ps"] = "ps1"
        config["folder_updates"] = {"PS1": {"releases": {
            "multi": {"emugif_id": "22", "rom_paths": paths[1:]},
        }}}
        self.write_json(self.config, config)
        self.write_json(self.catalog, {"games": [self.release("22", "Multi", "ps", "pbp", [b"disc 1", b"disc 2"])]})
        (self.source.parent / "a.pbp").write_bytes(b"disc 1")
        updater = Updater(self.config, self.catalog)
        preview = updater.preview_platform("ps1")
        self.assertEqual(preview["status"], "no_updates", preview)
        self.assertNotIn("plan_id", preview)
        (self.source.parent / "b.pbp").write_bytes(b"disc 2")
        preview = updater.preview_platform("ps1")
        self.assertEqual(preview["roms"], 2, preview)
        result = updater.apply(preview["plan_id"])
        self.assertEqual(result["status"], "applied", result)
        self.assertEqual(result["roms_written"], 2)
        for folder in (card, nas):
            self.assertEqual((folder / "game.m3u").read_bytes(), playlist)
            self.assertEqual((folder / "a.pbp").read_bytes(), b"disc 1")
            self.assertEqual((folder / "b.pbp").read_bytes(), b"disc 2")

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
                self.assertEqual({tool.name for tool in tools.tools},
                                 {"preview_rom_update", "preview_platform_update", "apply_rom_update", "backup_roms"})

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

                self.backup.write_bytes(b"old fixture")
                arguments = {"platform": "gba", "game": "Fixture"}
                self.assertEqual((await call("backup_roms", arguments))["status"], "ready")
                self.assertEqual(self.backup.read_bytes(), b"old fixture")
                result = await call("backup_roms", {**arguments, "apply": True})
                self.assertEqual(result["status"], "backed_up", result)
                self.assert_applied()

                self.rom.write_bytes(b"old fixture")
                second = self.prepare_batch()
                preview = await call("preview_platform_update", {"platform": "gba"})
                self.assertEqual(preview["games"], 2, preview)
                self.assertEqual(second.read_bytes(), b"old second")
                arguments = {"plan_id": preview["plan_id"]}
                result = await call("apply_rom_update", arguments)
                self.assertEqual(result["status"], "applied", result)
                self.assertEqual(result["nas_verified"], 2)
                self.assertEqual(second.read_bytes(), b"updated second")
                self.assertEqual((self.backup.parent / second.name).read_bytes(), b"updated second")
                self.assertEqual((await call("apply_rom_update", arguments))["status"], "already_applied")

        asyncio.run(exercise())
