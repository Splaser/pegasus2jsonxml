import contextlib
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from Tools.TFUpdater.emugif import rom_sync


class ImportDirectoryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.downloads = root / "downloads"
        self.downloads.mkdir()
        self.roms = root / "roms"
        self.folder = self.roms / "GBA"
        self.folder.mkdir(parents=True)
        self.args = SimpleNamespace(
            directory=self.downloads, roms_root=self.roms, max_mib=1, folder=[], apply=False,
        )

    def game(self, identifier, payload, *, platform="gba", extension="gba", updated=0):
        return rom_sync.normalize({
            "id": str(identifier),
            "title": f"测试游戏 {identifier}",
            "updateTime": updated,
            "consoleType": platform,
            "roms": [{
                "extension": extension,
                "romSize": len(payload),
                "romSHA1": hashlib.sha1(payload).hexdigest(),
            }],
        })

    def run_batch(self, *games):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = rom_sync.import_directory(self.args, games)
        return result, output.getvalue()

    def test_preview_and_import_renamed_roms_and_zip_members(self):
        bare, archived = b"bare ROM", b"ROM inside archive"
        (self.downloads / "random.gba").write_bytes(bare)
        with zipfile.ZipFile(self.downloads / "netdisk.zip", "w") as archive:
            archive.writestr("../../different.gba", archived)
            archive.writestr("ignored.txt", bare)
        games = (self.game(1, bare), self.game(2, archived))
        result, output = self.run_batch(*games)
        self.assertEqual(result, 0)
        self.assertEqual(output.count("[可导入]"), 2)
        self.assertEqual(list(self.folder.iterdir()), [])

        self.args.apply = True
        result, output = self.run_batch(*games)
        self.assertEqual(result, 0, output)
        self.assertEqual(output.count("[已写入]"), 2)
        self.assertCountEqual([path.read_bytes() for path in self.folder.iterdir()], [bare, archived])
        self.assertFalse((self.roms.parent / "different.gba").exists())
        result, output = self.run_batch(*games)
        self.assertEqual(result, 0, output)
        self.assertEqual(output.count("[已存在]"), 2)

    def test_same_size_different_checksum_is_skipped(self):
        (self.downloads / "different.gba").write_bytes(b"BAD")
        self.args.apply = True
        result, output = self.run_batch(self.game(1, b"ROM"))
        self.assertEqual(result, 0)
        self.assertIn("校验值不匹配", output)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_cross_platform_match_requires_selection(self):
        payload = b"same data"
        (self.downloads / "ambiguous.iso").write_bytes(payload)
        games = (
            self.game(1, payload, platform="ps2", extension="iso"),
            self.game(2, payload, platform="psp", extension="iso"),
        )
        self.args.apply = True
        result, output = self.run_batch(*games)
        self.assertEqual(result, 0)
        self.assertIn("匹配多个平台", output)

    def test_latest_same_platform_record_is_used(self):
        payload = b"same data"
        (self.downloads / "same.gba").write_bytes(payload)
        result, output = self.run_batch(self.game(1, payload, updated=1), self.game(2, payload, updated=2))
        self.assertEqual(result, 0)
        self.assertIn("2 [gba]", output)
        self.assertNotIn("1 [gba]", output)


class UpdateJsonTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.args = SimpleNamespace(
            json_file=self.root / "jsondb.json", game="game-id", file=self.root / "download.zip",
            rom_path=None, roms_root=self.root / "roms", folder=[], max_mib=1, apply=True,
            emugif_id=None, unverified=True, catalog=self.root / "catalog.json",
        )

    def configure(self, platform, *paths):
        data = {
            "schema_version": 1, "platform": platform,
            "games": [{"id": "game-id", "game": "游戏[简]", "file": paths[0], "roms": paths}],
        }
        self.args.json_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        folder = self.args.roms_root / platform
        folder.mkdir(parents=True)
        return folder

    def run_update(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rom_sync.update_json(self.args)
        return output.getvalue()

    def test_sfc_preview_replacement_and_repeated_update(self):
        folder = self.configure("SFC", "0001.游戏[简].zip")
        target = folder / "0001.游戏[简].zip"
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("old.sfc", b"old version")
        original = target.read_bytes()
        json_before = self.args.json_file.read_bytes()
        with zipfile.ZipFile(self.args.file, "w") as archive:
            archive.writestr("somewhere/new.smc", b"new version")
            archive.writestr("readme.txt", b"release notes")

        self.args.game = "游戏[简]"
        self.args.apply = False
        self.assertIn("[预览]", self.run_update())
        self.assertEqual(list(folder.iterdir()), [target])
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(self.args.json_file.read_bytes(), json_before)
        self.args.apply = True
        self.assertIn("[已更新]", self.run_update())
        self.assertEqual(list(folder.iterdir()), [target])
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(archive.namelist(), ["0001.游戏[简].smc"])
            self.assertEqual(archive.read("0001.游戏[简].smc"), b"new version")
        updated_json = self.args.json_file.read_bytes()
        record, = json.loads(updated_json)["games"][0]["rom_hashes"]
        self.assertEqual(record["size"], target.stat().st_size)
        self.assertEqual(record["sha256_full"], hashlib.sha256(target.read_bytes()).hexdigest())
        self.assertIn("[已是相同内容]", self.run_update())
        self.assertEqual(list(folder.iterdir()), [target])
        self.assertEqual(self.args.json_file.read_bytes(), updated_json)

    def test_cli_uses_configured_directories_and_allows_root_override(self):
        folder = self.configure("SFC", "game.zip")
        settings = self.root / "settings"
        jsondb = settings / "jsondb"
        jsondb.mkdir(parents=True)
        self.args.json_file.rename(jsondb / "sfc.json")
        config = settings / "config.json"
        config.write_text(json.dumps({"jsondb_dir": "jsondb", "roms_root": "../roms"}), encoding="utf-8")
        download = self.root / "incoming.sfc"
        download.write_bytes(b"updated SFC ROM")
        command = [sys.executable, "-B", str(rom_sync.PROJECT_ROOT / "tf_updater.py"), "--config", str(config),
                   "update-json", "sfc", self.args.game, str(download), "--unverified", "--apply"]

        subprocess.run(command, cwd=self.root, capture_output=True, check=True)
        self.assertTrue((folder / "game.zip").is_file())

        override = self.root / "other-card"
        other_folder = override / "SFC"
        other_folder.mkdir(parents=True)
        subprocess.run([*command, "--roms-root", str(override)], cwd=self.root, capture_output=True, check=True)
        self.assertTrue((other_folder / "game.zip").is_file())

    def test_sfc_replacement_preserves_the_existing_member_name_for_the_same_format(self):
        folder = self.configure("SFC", "0001.游戏.zip")
        target = folder / "0001.游戏.zip"
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("original/Game (Japan).sfc", b"old game")
        self.args.file = self.root / "translation.sfc"
        self.args.file.write_bytes(b"translated game")

        self.assertIn("[已更新]", self.run_update())
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(archive.namelist(), ["original/Game (Japan).sfc"])
            self.assertEqual(archive.read("original/Game (Japan).sfc"), b"translated game")
        self.assertIn("[已是相同内容]", self.run_update())

    def test_gba_zip_replacement_keeps_name_and_refreshes_hash(self):
        folder = self.configure("GBA", "0001.zip")
        target = folder / "0001.zip"
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("Original.gba", b"old GBA")
        self.args.file = self.root / "new.gba"
        self.args.file.write_bytes(b"new GBA")
        self.assertIn("[已更新]", self.run_update())
        self.assertEqual(list(folder.iterdir()), [target])
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(archive.read("Original.gba"), b"new GBA")
        record, = json.loads(self.args.json_file.read_bytes())["games"][0]["rom_hashes"]
        self.assertEqual(record["sha256_full"], hashlib.sha256(target.read_bytes()).hexdigest())

    def test_verified_ps1_selects_explicit_disc_and_keeps_other_disc(self):
        folder = self.configure("PS1", "双盘\\Disc A.chd", "双盘/Disc B.chd")
        discs = folder / "双盘"
        discs.mkdir()
        first, second = discs / "Disc A.chd", discs / "Disc B.chd"
        first.write_bytes(b"first disc")
        second.write_bytes(b"old second disc")
        first_record = {"rom_rel": "双盘\\Disc A.chd", "exists": True, "size": first.stat().st_size}
        old_record = {"rom_rel": "双盘\\Disc B.chd", "exists": False, "size": None}
        db = json.loads(self.args.json_file.read_bytes())
        db["games"][0]["rom_hashes"] = [first_record, old_record]
        self.args.json_file.write_text(json.dumps(db), encoding="utf-8")
        payload = b"new second disc"
        with zipfile.ZipFile(self.args.file, "w") as archive:
            archive.writestr("unknown.chd", payload)
            archive.writestr("different.chd", b"x" * len(payload))
        self.args.unverified = False
        self.args.emugif_id = "7"
        site_game = rom_sync.normalize({
            "id": "7", "title": "游戏", "consoleType": "ps",
            "roms": [{
                "extension": "chd", "romSize": len(payload), "romSHA1": hashlib.sha1(payload).hexdigest(),
            }],
        })
        self.args.catalog.write_text(json.dumps({"games": [site_game]}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "--rom-path"):
            self.run_update()
        self.args.rom_path = "双盘/Disc B.chd"
        self.assertIn("[已更新]", self.run_update())
        self.assertEqual(first.read_bytes(), b"first disc")
        self.assertEqual(second.read_bytes(), payload)
        self.assertCountEqual(discs.iterdir(), [first, second])
        updated = json.loads(self.args.json_file.read_bytes())["games"][0]["rom_hashes"]
        self.assertEqual(len(updated), 2)
        self.assertEqual(updated[0], first_record)
        self.assertTrue(updated[1]["exists"])
        self.assertEqual(updated[1]["rom_rel"], old_record["rom_rel"])
        self.assertEqual(updated[1]["sha256_full"], hashlib.sha256(payload).hexdigest())

    def test_verified_ps1_chd_uses_header_sha1_and_whole_file_crc32(self):
        folder = self.configure("PS1", "game.chd")
        target = folder / "game.chd"
        target.write_bytes(b"old CHD")
        self.args.file = self.root / "release.chd"
        header_sha1 = hashlib.sha1(b"disc data and metadata").hexdigest()
        header = bytearray(124)
        header[:16] = b"MComprHD" + (124).to_bytes(4, "big") + (5).to_bytes(4, "big")
        header[84:104] = bytes.fromhex(header_sha1)
        payload = bytes(header) + b"compressed disc"
        self.args.file.write_bytes(payload)
        self.args.unverified = False
        self.args.emugif_id = "7"
        site_game = rom_sync.normalize({
            "id": "7", "title": "游戏", "consoleType": "ps",
            "roms": [{
                "extension": "chd", "romSize": len(payload), "romSHA1": header_sha1,
                "romCRC": f"{zlib.crc32(payload):08x}",
            }],
        })
        self.args.catalog.write_text(json.dumps({"games": [site_game]}), encoding="utf-8")

        mismatched = {**site_game, "title": "另一款游戏"}
        self.args.catalog.write_text(json.dumps({"games": [mismatched]}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "目标游戏名称不一致"):
            self.run_update()
        self.assertEqual(target.read_bytes(), b"old CHD")
        self.args.catalog.write_text(json.dumps({"games": [site_game]}), encoding="utf-8")

        self.args.file.write_bytes(payload[:-1] + b"?")
        with self.assertRaisesRegex(ValueError, "找到 0 个"):
            self.run_update()
        self.assertEqual(target.read_bytes(), b"old CHD")

        self.args.file.write_bytes(payload)
        self.assertIn("[已更新]", self.run_update())
        self.assertEqual(target.read_bytes(), payload)

    def test_ps2_replace_failure_leaves_target_intact(self):
        folder = self.configure("PS2", "God of War (USA).iso")
        target = folder / "God of War (USA).iso"
        target.write_bytes(b"old iso")
        self.args.file = self.root / "new.iso"
        self.args.file.write_bytes(b"new iso")
        with patch.object(Path, "replace", side_effect=PermissionError("file in use")):
            with self.assertRaisesRegex(PermissionError, "file in use"):
                self.run_update()
        self.assertEqual(target.read_bytes(), b"old iso")
        self.assertEqual(list(folder.iterdir()), [target])

    def test_rejects_absolute_and_parent_paths(self):
        self.configure("PS2", "../outside.chd", "C:/outside.chd")
        self.args.file = self.root / "new.chd"
        self.args.file.write_bytes(b"new image")
        for path in ("../outside.chd", "C:/outside.chd"):
            with self.subTest(path=path):
                self.args.rom_path = path
                with self.assertRaisesRegex(ValueError, "路径无效"):
                    self.run_update()

    def test_rejects_cross_format_updates(self):
        folder = self.configure("PS2", "Existing.chd")
        target = folder / "Existing.chd"
        target.write_bytes(b"old chd")
        self.args.file = self.root / "new.iso"
        self.args.file.write_bytes(b"new iso")
        with self.assertRaisesRegex(ValueError, "找到 0 个"):
            self.run_update()
        self.assertEqual(list(folder.iterdir()), [target])
        self.assertEqual(target.read_bytes(), b"old chd")

    def test_rejects_replacing_roms_in_hack_directories(self):
        folder = self.configure("PS2", "Game HACK/Existing.chd")
        target = folder / "Game HACK" / "Existing.chd"
        target.parent.mkdir()
        target.write_bytes(b"old chd")
        self.args.file = self.root / "new.chd"
        self.args.file.write_bytes(b"new chd")
        with self.assertRaisesRegex(ValueError, "跳过 hack"):
            self.run_update()
        self.assertEqual(target.read_bytes(), b"old chd")


if __name__ == "__main__":
    unittest.main()
