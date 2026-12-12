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
from Tools.TFUpdater import chd


class Ps2ChdUpdateTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.target = root / "roms" / "PS2" / "Existing.chd"
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"previous CHD")
        self.source = root / "incoming.iso"
        self.iso = b"\0" * (16 * 2048) + b"\x01CD001\x01" + b"\0" * (2048 - 7)
        self.source.write_bytes(self.iso)
        config = root / "settings.json"
        config.write_text(json.dumps({"roms_root": "roms"}), encoding="utf-8")
        self.db = root / "ps2.json"
        self.db.write_text(json.dumps({"platform": "PS2", "games": [
            {"id": "ps2_test", "game": "Game", "file": self.target.name, "roms": [self.target.name]},
        ]}), encoding="utf-8")
        catalog = root / "catalog.json"
        catalog.write_text(json.dumps({"games": [{"id": "42", "consoleType": "ps2", "title": "Game", "roms": [{
            "extension": "iso", "size": len(self.iso), "sha1": hashlib.sha1(self.iso).hexdigest(), "crc32": "",
        }]}]}), encoding="utf-8")
        self.command = ["--config", str(config), "--catalog", str(catalog), "update-json", str(self.db),
                        "ps2_test", str(self.source), "--chdman", "chdman.exe", "--emugif-id", "42"]

    def run_update(self, *flags):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = tf_updater.main([*self.command, *flags])
        return result, output.getvalue()

    def test_preview_is_read_only_and_apply_accepts_verified_iso_record(self):
        expected_sha1 = hashlib.sha1(self.iso).hexdigest()

        def invoke(_, command, *arguments):
            if command == "help":
                return "chdman.exe createdvd [options]"
            if command == "createdvd":
                arguments[-1].write_bytes(b"validated CHD test payload")
            if command == "info":
                if arguments[-1].read_bytes() == b"previous CHD":
                    return f"Data SHA1: {'0' * 40}\nMetadata: Tag='DVD '\n"
                return f"Data SHA1: {expected_sha1}\nMetadata: Tag='DVD '\n"
            return ""

        original_db = self.db.read_bytes()
        with patch.object(chd, "run_chdman", side_effect=invoke) as tool:
            result, output = self.run_update()
            self.assertEqual(result, 0, output)
            tool.assert_called_once_with(Path("chdman.exe"), "help", "createdvd")
            self.assertEqual(self.target.read_bytes(), b"previous CHD")
            self.assertEqual(self.db.read_bytes(), original_db)
            tool.reset_mock()
            result, output = self.run_update("--apply")
            self.assertEqual(result, 0, output)
            self.assertEqual([call.args[1] for call in tool.call_args_list],
                             ["help", "info", "createdvd", "verify", "info"])
            updated_db = self.db.read_bytes()
            record, = json.loads(updated_db)["games"][0]["rom_hashes"]
            self.assertEqual(record["sha256_full"], hashlib.sha256(self.target.read_bytes()).hexdigest())
            self.db.write_bytes(original_db)
            tool.reset_mock()
            result, output = self.run_update("--apply")
            self.assertEqual(result, 0, output)
            self.assertEqual([call.args[1] for call in tool.call_args_list], ["help", "info", "verify"])
        self.assertEqual(self.target.read_bytes(), b"validated CHD test payload")
        self.assertEqual(self.db.read_bytes(), updated_db)

    def test_chd_with_different_disc_data_leaves_card_file_intact(self):
        def invoke(_, command, *arguments):
            if command == "help":
                return "chdman.exe createdvd [options]"
            if command == "createdvd":
                arguments[-1].write_bytes(b"wrong CHD test payload")
            return f"Data SHA1: {'0' * 40}\nMetadata: Tag='DVD '\n" if command == "info" else ""

        with patch.object(chd, "run_chdman", side_effect=invoke):
            result, output = self.run_update("--apply")
        self.assertEqual(result, 1, output)
        self.assertEqual(self.target.read_bytes(), b"previous CHD")

    def test_old_chdman_is_rejected_in_preview_before_any_write(self):
        original_db = self.db.read_bytes()
        with patch.object(chd, "run_chdman", return_value="chdman.exe createcd [options]") as tool:
            result, output = self.run_update()
        self.assertEqual(result, 1, output)
        self.assertIn("不支持 createdvd", output)
        tool.assert_called_once_with(Path("chdman.exe"), "help", "createdvd")
        self.assertEqual(self.target.read_bytes(), b"previous CHD")
        self.assertEqual(self.db.read_bytes(), original_db)

    def test_zip_selects_verified_iso_and_rejects_ambiguous_unverified_zip(self):
        package = self.source.with_suffix(".zip")
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("../disc.iso", self.iso)
            archive.writestr("another.iso", self.iso[:-1] + b"\x01")
        self.command[self.command.index(str(self.source))] = str(package)
        expected_sha1 = hashlib.sha1(self.iso).hexdigest()

        def invoke(_, command, *arguments):
            if command == "help":
                return "chdman.exe createdvd [options]"
            if command == "createdvd":
                self.assertEqual(arguments[1].name, "source.iso")
                self.assertEqual(arguments[1].read_bytes(), self.iso)
                arguments[-1].write_bytes(b"verified CHD")
            if command == "info":
                digest = expected_sha1 if arguments[-1].read_bytes() == b"verified CHD" else "0" * 40
                return f"Data SHA1: {digest}\nMetadata: Tag='DVD '\n"
            return ""

        with patch.object(chd, "run_chdman", side_effect=invoke):
            result, output = self.run_update("--apply")
            self.assertEqual(result, 0, output)
            self.command[-2:] = ["--unverified"]
            result, output = self.run_update()
            self.assertEqual(result, 1, output)
            self.assertIn("找到 2 个", output)
        self.assertEqual(self.target.read_bytes(), b"verified CHD")
