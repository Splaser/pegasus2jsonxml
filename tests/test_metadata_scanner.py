import json
import tempfile
import unittest
from pathlib import Path

from Tools.export_to_json import _build_game_json, export_platform_to_json
from Tools.json_to_metadata import json_to_metadata
from Tools.metadata_scanner import parse_pegasus_metadata


class DefaultAssetsTests(unittest.TestCase):
    def parse_games(self, text: str):
        with tempfile.TemporaryDirectory() as tmp:
            metadata_path = Path(tmp) / "metadata.pegasus.txt"
            metadata_path.write_text(text, encoding="utf-8")
            _, games = parse_pegasus_metadata(str(metadata_path))
            return games

    def test_single_file_assets_use_rom_stem_instead_of_display_name(self):
        games = self.parse_games(
            "collection: PS2\n"
            "\n"
            "game: 忍者神龟3 变种噩梦\n"
            "file: Teenage Mutant Ninja Turtles 3 - Mutant Nightmare (USA).chd\n"
        )

        self.assertEqual(
            games[0]["assets"],
            {
                "box_front": (
                    "media/Teenage Mutant Ninja Turtles 3 - "
                    "Mutant Nightmare (USA)/boxfront.png"
                ),
                "logo": (
                    "media/Teenage Mutant Ninja Turtles 3 - "
                    "Mutant Nightmare (USA)/logo.png"
                ),
                "video": (
                    "media/Teenage Mutant Ninja Turtles 3 - "
                    "Mutant Nightmare (USA)/video.mp4"
                ),
            },
        )

    def test_multifile_assets_use_common_parent_directory(self):
        games = self.parse_games(
            "collection: Saturn\n"
            "\n"
            "game: Lunar 2\n"
            "files:\n"
            "  009/Lunar 2.m3u\n"
            "  009/Lunar 2 (Disc 1).chd\n"
            "  009/Lunar 2 (Disc 2).chd\n"
        )

        self.assertEqual(
            games[0]["assets"]["box_front"],
            "media/009/boxfront.png",
        )
        exported = _build_game_json(games[0], {}, "Saturn")
        self.assertEqual(
            exported["assets"]["box_front"],
            "media/009/boxfront.png",
        )

    def test_explicit_assets_are_preserved(self):
        games = self.parse_games(
            "collection: Arcade\n"
            "\n"
            "game: 恐龙新世纪 无限保险版\n"
            "file: 恐龙新世纪 无限保险版/dino.zip\n"
            "assets.box_front: media/恐龙新世纪 无限保险版/cover.jpg\n"
        )

        self.assertEqual(
            games[0]["assets"],
            {"box_front": "media/恐龙新世纪 无限保险版/cover.jpg"},
        )

    def test_multifile_explicit_assets_are_preserved(self):
        games = self.parse_games(
            "collection: PS1 HACK\n"
            "\n"
            "game: 北欧女神 HACK\n"
            "files:\n"
            "  北欧女神 HACK/Valkyrie Profile a.chd\n"
            "  北欧女神 HACK/Valkyrie Profile b.chd\n"
            "sort-by: 007\n"
            "developer: 北欧女神 HACK\n"
            "assets.box_front: media/北欧女神 HACK/boxfront.png\n"
            "assets.logo: media/北欧女神 HACK/logo.png\n"
            "assets.video: media/北欧女神 HACK/video.mp4\n"
        )

        game = games[0]
        self.assertEqual(
            game["roms"],
            [
                "北欧女神 HACK/Valkyrie Profile a.chd",
                "北欧女神 HACK/Valkyrie Profile b.chd",
            ],
        )
        self.assertEqual(
            game["assets"],
            {
                "box_front": "media/北欧女神 HACK/boxfront.png",
                "logo": "media/北欧女神 HACK/logo.png",
                "video": "media/北欧女神 HACK/video.mp4",
            },
        )
        exported = _build_game_json(game, {}, "PS1 HACK")
        self.assertEqual(exported["roms"], game["roms"])
        self.assertEqual(exported["assets"], game["assets"])

    def test_bom_and_unindented_multiline_description_are_supported(self):
        games = self.parse_games(
            "\ufeffcollection: WS\n"
            "\n"
            "game: 上海\n"
            "description: First paragraph.\n"
            "Some variants are also included:\n"
            "1. Kong Kong: Compete against a computer.\n"
            "publisher: Sunsoft\n"
            "players: 1-2\n"
            "file: Shanghai.zip\n"
        )

        game = games[0]
        self.assertEqual(
            game["description"],
            "First paragraph.\n"
            "Some variants are also included:\n"
            "1. Kong Kong: Compete against a computer.",
        )
        self.assertEqual(game["publisher"], "Sunsoft")
        self.assertEqual(game["players"], "1-2")

    def test_export_resolves_media_from_card_and_preserves_valid_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            metadata = root / "metadata.pegasus.txt"
            metadata.write_text(
                "collection: PS2\n\n"
                "game: 梦幻骑士5\n"
                "file: Growlanser Heritage of War.chd\n"
                "assets.box_front: media/112/boxfront.png\n"
                "assets.logo: media/112/logo.png\n\n"
                "game: 星之海洋3\n"
                "files:\n  Star Ocean 3 Disc A.iso\n  Star Ocean 3 Disc B.iso\n\n"
                "game: 已有自定义媒体\n"
                "files:\n  disks/Game Disc A.chd\n  disks/Game Disc B.chd\n"
                "assets.box_front: media/990/cover.jpg\n",
                encoding="utf-8",
            )
            card = root / "card" / "PS2"
            for name in (
                "Growlanser Heritage of War/boxFront.png",
                "Growlanser Heritage of War/logo.png",
                "Star Ocean 3/logo.png",
                "disks/boxFront.png",
                "990/cover.jpg",
            ):
                file = card / "media" / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b"fixture")

            json_path = export_platform_to_json(
                "ps2", "PS2", str(metadata), out_root=str(root / "jsondb"), media_root=card,
            )
            games = json.loads(Path(json_path).read_text(encoding="utf-8"))["games"]
            self.assertEqual(games[0]["assets"], {
                "box_front": "media/Growlanser Heritage of War/boxFront.png",
                "logo": "media/Growlanser Heritage of War/logo.png",
            })
            self.assertEqual(games[1]["assets"], {"logo": "media/Star Ocean 3/logo.png"})
            self.assertEqual(games[2]["assets"], {"box_front": "media/990/cover.jpg"})

            generated = json_to_metadata("ps2", json_path, str(root / "export"))
            _, roundtrip = parse_pegasus_metadata(generated, infer_assets=False)
            self.assertEqual(roundtrip[1]["assets"], games[1]["assets"])
            self.assertEqual(roundtrip[2]["assets"], games[2]["assets"])


if __name__ == "__main__":
    unittest.main()
