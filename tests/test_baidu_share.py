import unittest
from unittest.mock import Mock, patch

from Tools.TFUpdater.emugif import baidu_share


class BaiduShareTest(unittest.TestCase):
    def test_share_url_extracts_code(self):
        self.assertEqual(
            baidu_share.parse_share("https://pan.baidu.com/s/1example?pwd=abcd#list/path=/test"),
            ("example", "abcd"),
        )
        with self.assertRaises(ValueError):
            baidu_share.parse_share("https://pan.baidu.com.evil.test/s/1example?pwd=abcd")

    @patch.object(baidu_share.time, "sleep")
    @patch.object(baidu_share, "PAGE_SIZE", 2)
    def test_traverses_root_pages_and_nested_paths(self, sleep):
        share = Mock()
        share.list_page.side_effect = [
            [{"path": "/Publisher", "isdir": "1", "size": "0"},
             {"path": "/game.zip", "isdir": 0, "size": "32"}],
            [{"path": "/notes.txt", "isdir": 0, "size": "10"}],
            [{"path": "/Publisher/汉化", "isdir": 1, "size": 0}],
            [{"path": "/Publisher/汉化/Game.CHd", "isdir": 0, "size": 120}],
        ]
        self.assertEqual(
            baidu_share.find_files(share, suffixes={".chd"}, match=["汉化", "game"]),
            [baidu_share.ShareFile("/Publisher/汉化/Game.CHd", 120)],
        )
        self.assertEqual([call.args for call in share.list_page.call_args_list], [
            (None, 1), (None, 2), ("/Publisher", 1), ("/Publisher/汉化", 1),
        ])

    @patch.object(baidu_share.time, "sleep")
    @patch.object(baidu_share, "PAGE_SIZE", 1)
    def test_repeated_full_page_reports_incomplete_traversal(self, sleep):
        share = Mock()
        share.list_page.return_value = [{"path": "/game.iso", "isdir": 0, "size": 10}]
        with self.assertRaisesRegex(ValueError, "重复返回"):
            baidu_share.find_files(share)


if __name__ == "__main__":
    unittest.main()
