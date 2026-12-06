import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from Tools.TFUpdater.emugif import baidu_download


class BaiduDownloadTest(unittest.TestCase):
    def test_signed_url_is_preserved_and_account_token_is_added(self):
        url = baidu_download.authorized_dlink(
            "https://d.pcs.baidu.com/file/example?signature=abc%20d", "test+token",
        )
        self.assertEqual(
            url, "https://d.pcs.baidu.com/file/example?signature=abc%20d&access_token=test%2Btoken",
        )
        with self.assertRaises(ValueError):
            baidu_download.authorized_dlink("https://pan.baidu.com.example.org/file", "test+token")
        with self.assertRaises(ValueError):
            baidu_download.authorized_dlink("https://d.pcs.baidu.com/file\n  out=other", "test+token")

    def test_zip_integrity_is_verified_when_cloud_md5_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rom.zip"
            payload = b"known ROM bytes"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("game.iso", payload)
            data = path.read_bytes()
            self.assertTrue(baidu_download.verify_file(path, len(data), "", check_zip=True))
            path.write_bytes(data.replace(payload, b"!" * len(payload)))
            self.assertFalse(baidu_download.verify_file(path, len(data), "", check_zip=True))

    @patch.dict(baidu_download.os.environ, {"BAIDU_ACCESS_TOKEN": "credential"})
    @patch.object(baidu_download, "download_via_aria2", return_value=True)
    @patch.object(baidu_download, "netdisk_json")
    def test_resolves_saved_file_and_hands_verified_metadata_to_aria2(self, api, aria2):
        api.side_effect = [
            {"list": [{"path": "/EmuGIF/test.zip", "isdir": 0, "fs_id": "389"}]},
            {"list": [{"path": "/EmuGIF/test.zip", "isdir": 0, "fs_id": 389, "size": "3200",
                       "md5": "ab" * 16, "dlink": "https://d.pcs.baidu.com/file/example"}]},
        ]
        args = SimpleNamespace(path="/EmuGIF/test.zip", fs_id=None, out_dir=Path("downloads"), aria2="aria2c")
        baidu_download.download_baidu(args)
        self.assertEqual(api.call_args_list[0].kwargs["dir"], "/EmuGIF")
        self.assertEqual(api.call_args_list[1].kwargs["fsids"], "[389]")
        aria2.assert_called_once_with(
            "aria2c", "https://d.pcs.baidu.com/file/example?access_token=credential",
            Path("downloads").resolve() / "test.zip", size=3200, md5="ab" * 16, identity=389,
        )


if __name__ == "__main__":
    unittest.main()
