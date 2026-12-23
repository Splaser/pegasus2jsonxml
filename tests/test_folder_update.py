import contextlib
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import tf_updater
from Tools.TFUpdater import folder_update
from Tools.TFUpdater.emugif import rom_sync


class FolderUpdateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.card = self.root / "card"
        self.db_root = self.root / "jsondb"
        self.db_root.mkdir()
        self.incoming = self.root / "downloads"
        self.incoming.mkdir()
        self.catalog = self.root / "catalog.json"
        self.config = self.root / "tf_updater.json"

    def setup_collection(self, folder, games, *, rules=None, card_games=None):
        self.target = self.card / folder
        self.target.mkdir(parents=True)
        self.meta = self.target / "metadata.pegasus.txt"
        self.db = self.db_root / f"{folder.lower()}.json"
        self.original_meta = f"collection: {folder}\nlaunch: emulator {{file.path}}\n\n" + "\n".join(
            f"game: {game['game']}\n" + "".join(f"file: {path}\n" for path in game["roms"])
            for game in (card_games or games)
        )
        self.meta.write_bytes(self.original_meta.encode())
        rom_sync.save_catalog(self.db, {"platform": folder, "games": games})
        rom_sync.save_catalog(self.config, {"roms_root": "card", "jsondb_dir": "jsondb",
                                            "folder_updates": {folder: rules or {}}})

    def release(self, title, identifier, platform, extension, payloads, *, published=0, author="Translator", link=""):
        return rom_sync.normalize({
            "id": str(identifier), "consoleType": platform, "title": title, "orgTitle": title,
            "language": "简", "sourceRom": author, "publishTime": published, "link1": link,
            "roms": [{"extension": extension, "romSize": len(payload), "discId": index,
                      "romSHA1": hashlib.sha1(payload).hexdigest()} for index, payload in enumerate(payloads)],
        })

    def command(self, *flags, expected=0):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            actual = tf_updater.main(["--config", str(self.config), "--catalog", str(self.catalog),
                                      "update-folder", str(self.target), *flags])
        self.assertEqual(actual, expected, output.getvalue())
        self.assertEqual(self.meta.read_bytes(), self.original_meta.encode())
        return output.getvalue()

    @staticmethod
    def game(identifier, name, *paths):
        return {"id": identifier, "game": name, "file": paths[0], "roms": list(paths)}

    def test_gba_batch_preserves_zip_name_and_excludes_hack_protected_and_unknown(self):
        self.setup_collection("GBA", [
            self.game("regular", "Game", "Library.zip"),
            self.game("protected", "FireRed", "FireRed.gba"),
            self.game("hack", "Modified", "old hack/Modified.gba"),
            self.game("missing", "Missing", "Missing.gba"),
        ], rules={"exclude": ["FireRed.gba"], "releases": {
            "protected": {"emugif_id": "2"}, "hack": {"emugif_id": "2"},
        }})
        old, new = b"old content", b"new content"
        library = self.target / "Library.zip"
        with zipfile.ZipFile(library, "w") as archive:
            archive.writestr("upstream/Game.gba", old)
        (self.target / "FireRed.gba").write_bytes(b"custom")
        (self.target / "old hack").mkdir()
        (self.target / "old hack" / "Modified.gba").write_bytes(b"custom hack")
        (self.target / "Unlisted.gba").write_bytes(b"unlisted")
        (self.incoming / "New.gba").write_bytes(new)
        (self.incoming / "broken.zip").write_bytes(b"invalid archive")
        rom_sync.save_catalog(self.catalog, {"games": [
            self.release("Game", 1, "gba", "gba", [old], published=10),
            self.release("Game", 2, "gba", "gba", [new], published=20),
            self.release("Game", 3, "gba", "gba", [b"different branch"], published=30, author="Another team"),
            self.release("Game", 4, "gba", "gba", [b"newer remote"], published=40,
                         link="https://example.invalid/game.gba"),
        ]})

        before = library.read_bytes()
        preview = self.command("--from-dir", str(self.incoming))
        self.assertIn("[可更新] Game [EmuGIF 2]", preview)
        self.assertIn("[未收录] Unlisted.gba", preview)
        self.assertIn("卡上缺 ROM", preview)
        self.assertIn("同分支最新 EmuGIF 4 缺少来源：Library.zip（gba，12 字节）", preview)
        self.assertEqual(library.read_bytes(), before)
        result = self.command("--from-dir", str(self.incoming), "--apply")
        self.assertIn("[已更新] Game [EmuGIF 2]", result)
        self.assertIn("[已排除] FireRed", result)
        self.assertIn("[已排除] Modified", result)
        with zipfile.ZipFile(library) as archive:
            self.assertEqual(archive.namelist(), ["upstream/Game.gba"])
            self.assertEqual(archive.read("upstream/Game.gba"), new)
        self.assertEqual((self.target / "FireRed.gba").read_bytes(), b"custom")
        self.assertEqual((self.target / "old hack" / "Modified.gba").read_bytes(), b"custom hack")
        self.assertFalse(list(self.target.glob("*.bak")))
        preview = self.command("--from-dir", str(self.incoming))
        self.assertIn("[新版缺少来源] Game [EmuGIF 2]", preview)
        self.assertIn("卡上匹配 EmuGIF 2，同分支最新 EmuGIF 4", preview)
        (self.incoming / "latest.gba").write_bytes(b"newer remote")
        self.assertIn("[已更新] Game [EmuGIF 4]", self.command("--from-dir", str(self.incoming), "--apply"))
        self.assertIn("[已匹配] Game [EmuGIF 4]", self.command("--from-dir", str(self.incoming)))
        updated, *_ = json.loads(self.db.read_text(encoding="utf-8"))["games"]
        self.assertEqual(updated["rom_hashes"][0]["sha256_full"], hashlib.sha256(library.read_bytes()).hexdigest())

    def test_stops_after_nas_failure_and_leaves_later_games_for_another_run(self):
        first = self.game("first", "First", "first.gba")
        second = self.game("second", "Second", "second.gba")
        self.setup_collection("GBA", [first, second], card_games=[{**first, "game": "First on card"}, second])
        config = rom_sync.read_settings(self.config)
        config["nas_root"] = "nas"
        rom_sync.save_catalog(self.config, config)
        (self.root / "nas" / "GBA").mkdir(parents=True)
        releases = []
        for title, identifier, filename in (("First", 1, "first.gba"), ("Second", 3, "second.gba")):
            (self.target / filename).write_bytes(b"old data")
            (self.incoming / filename).write_bytes(b"new data")
            releases.extend([self.release(title, identifier, "gba", "gba", [b"old data"], published=10),
                             self.release(title, identifier + 1, "gba", "gba", [b"new data"], published=20)])
        rom_sync.save_catalog(self.catalog, {"games": releases})
        flags = ("--from-dir", str(self.incoming), "--apply")
        with patch("tf_updater.nas_backup.sync", side_effect=OSError("offline")) as sync:
            output = self.command(*flags, expected=1)
        sync.assert_called_once()
        self.assertIn("[待补备份] First", output)
        self.assertIn("Pegasus 标题：First on card", output)
        self.assertIn("已写入：first.gba", output)
        self.assertIn("[未执行] Second", output)
        self.assertEqual((self.target / "first.gba").read_bytes(), b"new data")
        self.assertEqual((self.target / "second.gba").read_bytes(), b"old data")
        self.assertIn("[已更新] Second", self.command(*flags, "--no-nas"))
        self.assertEqual((self.target / "second.gba").read_bytes(), b"new data")

    def test_multidisc_requires_all_sources_and_preserves_playlist(self):
        self.setup_collection("PS1", [self.game("multi", "Game", "Game.m3u", "b.chd", "a.chd")], rules={
            "releases": {"multi": {"emugif_id": "22", "rom_paths": ["a.chd", "b.chd"]}},
        })
        (self.target / "Game.m3u").write_bytes(b"a.chd\nb.chd\n")
        first, second = self.target / "a.chd", self.target / "b.chd"
        first.write_bytes(b"previous disc 1")
        second.write_bytes(b"previous disc 2")
        release = self.release("Game", 22, "ps", "chd", [b"replacement 1", b"replacement 2"])
        release["roms"].reverse()
        rom_sync.save_catalog(self.catalog, {"games": [release]})
        (self.incoming / "1.chd").write_bytes(b"replacement 1")
        self.assertIn("缺少经过校验的来源文件", self.command("--from-dir", str(self.incoming), "--apply", expected=1))
        self.assertEqual(first.read_bytes(), b"previous disc 1")
        self.assertEqual(second.read_bytes(), b"previous disc 2")
        self.assertFalse(list(self.target.glob("*.part")))
        (self.incoming / "2.chd").write_bytes(b"replacement 2")
        self.assertIn("[已更新] Game [EmuGIF 22]", self.command("--from-dir", str(self.incoming), "--apply"))
        self.assertEqual(first.read_bytes(), b"replacement 1")
        self.assertEqual(second.read_bytes(), b"replacement 2")
        self.assertEqual((self.target / "Game.m3u").read_bytes(), b"a.chd\nb.chd\n")

    def test_direct_download_and_baidu_download_preview_then_apply(self):
        self.setup_collection("SFC", [self.game("direct", "Direct", "direct.sfc"),
                                      self.game("baidu", "Baidu", "baidu.sfc")], rules={"releases": {
            "direct": {"emugif_id": "1"}, "baidu": {"emugif_id": "2", "baidu_paths": ["/roms/baidu.sfc"]},
        }})
        rom_sync.save_catalog(self.catalog, {"games": [
            self.release("Direct", 1, "snes", "sfc", [b"direct"], link="https://example.invalid/game.sfc"),
            self.release("Baidu", 2, "snes", "sfc", [b"baidu"]),
        ]})
        direct, baidu = self.target / "direct.sfc", self.target / "baidu.sfc"
        direct.write_bytes(b"old")
        baidu.write_bytes(b"old")

        def cloud(args):
            self.assertEqual(args.path, "/roms/baidu.sfc")
            (args.out_dir / "baidu.sfc").write_bytes(b"baidu")

        with (patch.object(rom_sync, "download", side_effect=lambda _, path, limit: path.write_bytes(b"direct")) as get,
              patch.object(folder_update, "download_baidu", side_effect=cloud) as cloud_get):
            self.command()
            self.assertIn("[缺少来源] Direct", self.command("--from-dir", str(self.incoming)))
            self.command("--from-dir", str(self.incoming), "--apply", expected=1)
            get.assert_not_called()
            cloud_get.assert_not_called()
            self.command("--apply")
            get.assert_called_once()
            cloud_get.assert_called_once()
        self.assertEqual(direct.read_bytes(), b"direct")
        self.assertEqual(baidu.read_bytes(), b"baidu")
