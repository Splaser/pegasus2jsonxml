import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tf_updater
from Tools.TFUpdater.emugif import rom_sync
from Tools.metadata_scanner import parse_pegasus_metadata


class CardUpdateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.card = self.root / "card" / "GBA"
        self.card.mkdir(parents=True)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"roms_root": "card", "jsondb_dir": "jsondb", "backup_dir": "backup"}))
        self.catalog = self.root / "catalog.json"
        self.metadata = self.card / "metadata.pegasus.txt"
        self.original = (b"# collection notes\r\ncollection: GBA\r\nlaunch: emulator {file.path}\r\n"
                         b"\r\ngame: Existing game\r\nfile: folder/Existing.gba\r\ncustom-field: keep me\r\n")
        self.metadata.write_bytes(self.original)
        self.rom = b"checked ROM bytes"

    def write_catalog(self, **fields):
        game = rom_sync.normalize({
            "id": "1", "title": "\u6e38\u620f", "consoleType": "gba", "version": "v1", **fields,
            "roms": [{"extension": "gba", "romSize": len(self.rom),
                      "romSHA1": hashlib.sha1(self.rom).hexdigest()}],
        })
        rom_sync.save_catalog(self.catalog, {"games": [game]})

    def run_update(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = tf_updater.main(["--config", str(self.config), "--catalog", str(self.catalog), "update", *args])
        self.assertEqual(status, 0, output.getvalue())

    def test_direct_download_preview_apply_and_repeat(self):
        self.write_catalog(link1="https://example.invalid/title.gba", orgTitle="Original game title")
        with patch.object(rom_sync, "download", side_effect=lambda _, path, limit: path.write_bytes(self.rom)) as get:
            self.run_update("--id", "1")
            self.assertEqual(self.metadata.read_bytes(), self.original)
            get.assert_not_called()
            self.run_update("--id", "1", "--apply")
            self.run_update("--id", "1", "--apply")
            get.assert_called_once()
        rom, = self.card.glob("*.gba")
        self.assertEqual(rom.read_bytes(), self.rom)
        self.assertTrue(self.metadata.read_bytes().startswith(self.original))
        _, games = parse_pegasus_metadata(str(self.metadata))
        self.assertEqual([item["file"] for item in games], ["folder/Existing.gba", rom.name])
        self.assertEqual(games[-1]["x_scrapername"], "Original game title")
        db = json.loads((self.root / "jsondb" / "gba.json").read_text(encoding="utf-8"))
        self.assertEqual([item["file"] for item in db["games"]], ["folder/Existing.gba", rom.name])
        backup, = (self.root / "backup" / "GBA").glob("*.txt")
        self.assertEqual(backup.read_bytes(), self.original)

    def test_already_installed_nested_rom_recovers_jsondb_without_duplicate(self):
        self.write_catalog()
        rom = self.card / "folder" / "Existing.gba"
        rom.parent.mkdir()
        rom.write_bytes(self.rom)
        self.run_update("--apply")
        self.assertEqual(self.metadata.read_bytes(), self.original)
        self.assertEqual(list(self.card.rglob("*.gba")), [rom])
        db = json.loads((self.root / "jsondb" / "gba.json").read_text(encoding="utf-8"))
        self.assertEqual([item["file"] for item in db["games"]], ["folder/Existing.gba"])

    def test_existing_hack_rom_is_not_registered_in_regular_collection(self):
        self.write_catalog()
        rom = self.card / "HACK" / "Existing.gba"
        rom.parent.mkdir()
        rom.write_bytes(self.rom)
        self.run_update("--apply")
        self.assertEqual(rom.read_bytes(), self.rom)
        self.assertEqual(self.metadata.read_bytes(), self.original)
        self.assertFalse((self.root / "jsondb" / "gba.json").exists())

    def test_scrape_preview_uses_shared_multidisc_media_directory(self):
        card = self.card.parent / "PS1"
        first, second = card / "Game" / "Disc 1.chd", card / "Game" / "Disc 2.chd"
        first.parent.mkdir(parents=True)
        first.touch()
        second.touch()
        (card / "metadata.pegasus.txt").write_text(
            "collection: PS1\n\ngame: Game\nfile: Game/Disc 1.chd\nfile: Game/Disc 2.chd\n",
            encoding="utf-8",
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = tf_updater.main(["--config", str(self.config), "scrape", "ps", "Game/Disc 2.chd"])
        self.assertEqual(status, 0, output.getvalue())
        self.assertTrue(output.getvalue().strip().endswith(str(card / "media" / "Game")))
