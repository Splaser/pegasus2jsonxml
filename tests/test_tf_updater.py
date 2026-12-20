import contextlib
import hashlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import tf_updater
from Tools.TFUpdater.emugif import rom_sync
from Tools.json_to_metadata import json_to_metadata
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

    def run_update(self, *args, expected=0):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = tf_updater.main(["--config", str(self.config), "--catalog", str(self.catalog), "update", *args])
        self.assertEqual(status, expected, output.getvalue())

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
        record, = db["games"][-1]["rom_hashes"]
        self.assertTrue(record["exists"])
        self.assertEqual(record["sha256_full"], hashlib.sha256(self.rom).hexdigest())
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

    def test_multidisc_directory_import_retries_and_registers_one_game_in_catalog_order(self):
        card = self.card.parent / "PS"
        card.mkdir()
        downloads = self.root / "downloads"
        downloads.mkdir()
        payloads = [b"first disc", b"second disc"]
        game = rom_sync.normalize({"id": "1", "consoleType": "ps", "title": "Two discs", "roms": [
            {"extension": "chd", "romSize": len(payload), "romSHA1": hashlib.sha1(payload).hexdigest()}
            for payload in payloads
        ]})
        rom_sync.save_catalog(self.catalog, {"games": [game]})
        second, first = downloads / "A.chd", downloads / "Z.chd"
        second.write_bytes(payloads[1])
        flags = ["--from-dir", str(downloads), "--folder", "ps=PS", "--apply"]
        self.run_update(*flags, expected=1)
        self.assertFalse((card / "metadata.pegasus.txt").exists())
        second.unlink()
        first.write_bytes(payloads[0])
        self.run_update(*flags)
        self.run_update(*flags)
        _, games = parse_pegasus_metadata(str(card / "metadata.pegasus.txt"))
        entry, = games
        self.assertEqual([(card / path).read_bytes() for path in entry["roms"]], payloads)
        db_path = self.root / "jsondb" / "ps.json"
        row, = json.loads(db_path.read_bytes())["games"]
        self.assertEqual(row["roms"], entry["roms"])
        self.assertTrue(all(record["exists"] for record in row["rom_hashes"]))
        with contextlib.redirect_stdout(io.StringIO()):
            result = tf_updater.main(["--config", str(self.config), "update-json", "ps", row["id"],
                                      str(first), "--folder", "ps=PS", "--rom-path", row["file"], "--unverified"])
        self.assertEqual(result, 0)

    def test_new_rom_added_to_existing_jsondb_has_hash(self):
        self.write_catalog()
        db_path = self.root / "jsondb" / "gba.json"
        db_path.parent.mkdir()
        old = {"game": "Existing game", "file": "folder/Existing.gba"}
        rom_sync.save_catalog(db_path, {"platform": "GBA", "games": [old]})
        source = self.root / "incoming.gba"
        source.write_bytes(self.rom)
        self.run_update("--from-file", str(source), "--id", "1", "--apply")
        earlier, new = json.loads(db_path.read_bytes())["games"]
        self.assertEqual(earlier, old)
        record, = new["rom_hashes"]
        self.assertTrue(record["exists"])
        self.assertEqual(record["sha256_full"], hashlib.sha256(self.rom).hexdigest())

    @unittest.skipUnless(importlib.util.find_spec("requests"), "requests is optional")
    def test_dc_import_retries_media_and_verifies_playlist_and_resource(self):
        card = self.card.parent / "DC"
        card.mkdir()
        metadata = card / "metadata.pegasus.txt"
        metadata.write_text('collection: DC\nlaunch: am start -n emulator/.Activity -e ROM "{file.path}"\n',
                            encoding="utf-8")
        self.config.write_text(json.dumps({"roms_root": "card", "jsondb_dir": "jsondb", "backup_dir": "backup",
                                           "resource_dir": "Resource", "nas_root": "nas",
                                           "nas_folders": {"dc": "dreamcast"}}), encoding="utf-8")
        nas = self.root / "nas" / "dreamcast"
        nas.mkdir(parents=True)
        downloads = self.root / "incoming" / "edition"
        downloads.mkdir(parents=True)
        payloads = [b"first game disc", b"and the second game disc"]
        records = []
        for index, payload in enumerate(payloads):
            (downloads / f"{2 - index}.chd").write_bytes(payload)
            records.append({"discId": index, "extension": "chd", "romSize": len(payload),
                            "romSHA1": hashlib.sha1(payload).hexdigest()})
        game = rom_sync.normalize({"id": "73", "consoleType": "dc", "title": "Game", "orgTitle": "Original name",
                                   "roms": records[::-1]})
        rom_sync.save_catalog(self.catalog, {"games": [game]})
        details = self.root / "details.json"
        details.write_text(json.dumps({"73": {"game": "Localized Title", "description": "Two-disc edition."}}),
                           encoding="utf-8")
        flags = ["--from-dir", str(downloads.parent), "--recursive", "--id", "73", "--apply", "--scrape", "--verify",
                 "--sync-resource", "--details", str(details)]

        def add_media(platform, directory, **kwargs):
            directory.mkdir(parents=True, exist_ok=True)
            for filename in ("boxFront.jpg", "logo.png", "screenshot.jpg", "video.mp4"):
                (directory / filename).write_bytes(b"downloaded media")

        resource = self.root / "Resource" / "DC" / metadata.name
        resource.parent.mkdir(parents=True)
        resource.write_text(metadata.read_text(encoding="utf-8") + "\ngame: Other title\nfile: Other.chd\n",
                            encoding="utf-8")
        with patch.object(tf_updater, "open_scraper") as open_client:
            open_client.return_value.scrape.side_effect = [RuntimeError("try again"), None, None]
            self.run_update(*flags, expected=1)
            self.assertEqual(list(nas.iterdir()), [])
            open_client.return_value.scrape.side_effect = add_media
            self.run_update(*flags)
            written = metadata.read_bytes(), resource.read_bytes()
            self.run_update(*flags)
            self.assertEqual(written, (metadata.read_bytes(), resource.read_bytes()))

        _, games = parse_pegasus_metadata(str(metadata), infer_assets=False)
        entry, = games
        self.assertEqual(entry["game"], "Localized Title")
        self.assertEqual(entry["description"], "Two-disc edition.")
        self.assertTrue(entry["file"].endswith(".m3u"))
        self.assertEqual({file.name for file in nas.iterdir()}, set(entry["roms"]))
        for name in entry["roms"]:
            self.assertEqual((nas / name).read_bytes(), (card / name).read_bytes())
        playlist = card / entry["file"]
        self.assertEqual(playlist.read_text(encoding="utf-8").splitlines(), entry["roms"][1:])
        self.assertEqual([(card / name).read_bytes() for name in entry["roms"][1:]], payloads)
        self.assertEqual(set(entry["assets"]), {"box_front", "logo", "screenshot", "video"})
        _, records = parse_pegasus_metadata(str(resource), infer_assets=False)
        self.assertEqual(records[-1], entry)
        self.assertEqual(records[0]["game"], "Other title")

        args = ["--config", str(self.config), "verify", "dc", "--game", "Localized Title", "--require-media"]
        backup = ["--config", str(self.config), "backup", "dc", "--game", "Localized Title"]
        disc = nas / entry["roms"][1]
        disc.write_bytes(b"bad NAS copy")
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.assertEqual(tf_updater.main(backup), 0, output.getvalue())
            self.assertEqual(disc.read_bytes(), b"bad NAS copy")
            self.assertEqual(tf_updater.main([*backup, "--apply"]), 0, output.getvalue())
            self.assertEqual(disc.read_bytes(), payloads[0])
            self.assertEqual(tf_updater.main([*args, "--check-jsondb"]), 0, output.getvalue())
            playlist.write_text("\n".join(reversed(entry["roms"][1:])), encoding="utf-8")
            self.assertEqual(tf_updater.main(args), 1)
            self.assertEqual(tf_updater.main([*backup, "--apply"]), 1)
            self.assertNotEqual((nas / playlist.name).read_bytes(), playlist.read_bytes())
            self.assertIn("M3U 盘序", output.getvalue())
            playlist.write_text("\n".join(entry["roms"][1:]), encoding="utf-8")
            cover = entry["assets"]["box_front"]
            metadata.write_bytes(metadata.read_bytes().replace(cover.encode(), cover.swapcase().encode()))
            self.assertEqual(tf_updater.main(args), 1)
            self.assertIn("大小写不符", output.getvalue())

    @unittest.skipUnless(importlib.util.find_spec("requests"), "requests is optional")
    def test_scrape_repairs_missing_explicit_media_paths_in_jsondb(self):
        from Tools.TFUpdater.scraper import service

        card = self.card.parent / "PS1"
        rom = card / "Game" / "Disc 1.chd"
        rom.parent.mkdir(parents=True)
        rom.touch()
        (rom.parent / "Disc 2.chd").touch()
        media = card / "media" / "Game"
        media.mkdir(parents=True)
        (media / "logo.png").write_bytes(b"existing logo")
        (card / "metadata.pegasus.txt").write_text(
            "collection: PS1\n\ngame: Game\nfile: Game/Disc 1.chd\nfile: Game/Disc 2.chd\n"
            "assets.box_front: media/Game/boxfront.png\nassets.logo: media/Game/logo.png\n",
            encoding="utf-8",
        )
        db_path = self.root / "jsondb" / "ps1.json"
        db_path.parent.mkdir()
        rom_sync.save_catalog(db_path, {"platform": "PS1", "games": [{
            "game": "Game", "file": "Game/Disc 1.chd", "roms": ["Game/Disc 1.chd", "Game/Disc 2.chd"],
            "assets": {"box_front": "media/Game/boxfront.png"},
        }]})
        scraper = service.Scraper.__new__(service.Scraper)
        scraper.systems = {"ps": 57}
        with patch.object(scraper, "client", create=True) as client, \
             patch.object(tf_updater, "open_scraper", return_value=scraper), \
             patch.object(service, "pick_target_medias", return_value={
                 "boxfront.png": {"format": "jpg", "url": "https://example.invalid/box"},
             }), \
             patch.object(service, "download_media", side_effect=lambda _, url, path: path.write_bytes(b"JPEG")):
            client.game_info.return_value = {"response": {"jeu": {"systeme": {"id": 57}}}}
            with contextlib.redirect_stdout(io.StringIO()):
                status = tf_updater.main(["--config", str(self.config), "scrape", "ps", "Game/Disc 1.chd",
                                          "--screen-id", "1", "--apply"])
            self.assertEqual(status, 0)
        self.assertEqual((media / "logo.png").read_bytes(), b"existing logo")
        output = Path(json_to_metadata("ps1", db_path, output_root=self.root / "export"))
        self.assertIn("assets.box_front: media/Game/boxFront.jpg", output.read_text(encoding="utf-8"))
