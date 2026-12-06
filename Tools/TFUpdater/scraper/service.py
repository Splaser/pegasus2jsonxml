import os
import re
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .media_picker import pick_target_medias
from .screenscraper import ScreenScraper, ScreenScraperError


# ScreenScraper IDs from systemesListe.php. Search aliases shared with hack systems
# are unsuitable for selecting the original system.
SYSTEM_IDS = {
    "gb": 9, "gbc": 10, "gba": 12, "nds": 15, "3ds": 17, "nes": 3, "fds": 106,
    "snes": 4, "md": 1, "mdcd": 20, "ngpc": 82, "n64": 14, "dc": 23, "wsc": 46,
    "ws": 45, "ngc": 13, "ss": 22, "pce": 31, "pcecd": 114, "pcfx": 72,
    "wii": 16, "ps": 57, "ps2": 58, "psp": 61, "gg": 21, "sms": 2, "xbox": 32,
}

MEDIA_TYPES = {
    "boxfront.png": ("box_front", "boxFront", ("boxfront", "box_front", "boxart2d"), ("png", "jpg")),
    "logo.png": ("logo", "logo", ("logo", "wheel"), ("png", "jpg")),
    "screenshot.png": ("screenshot", "screenshot", ("screenshot",), ("png", "jpg")),
    "video.mp4": ("video", "video", ("video",), ("mp4", "webm", "avi")),
}


def match_key(value):
    text = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in text if character.isalnum())


def rom_search_name(rom):
    return re.sub(r"(?:\s*\([^()]+\)|\s*\[[^\[\]]+\])+$", "", Path(rom).stem).strip()


def valid_media_header(data, extension):
    if extension == "png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if extension == "jpg":
        return data.startswith(b"\xff\xd8\xff")
    if extension == "mp4":
        return data[4:8] == b"ftyp"
    if extension == "webm":
        return data.startswith(b"\x1a\x45\xdf\xa3")
    return data.startswith(b"RIFF") and data[8:12] == b"AVI "


def download_media(session, url, target):
    if urlsplit(url).scheme != "https":
        raise ScreenScraperError(f"{target.name} 的媒体链接需要 HTTPS")
    staged = None
    try:
        with session.get(url, stream=True, timeout=(15, 120)) as response:
            response.raise_for_status()
            if urlsplit(response.url).scheme != "https":
                raise ScreenScraperError(f"{target.name} 的媒体链接重定向到了非 HTTPS 地址")
            chunks = response.iter_content(chunk_size=64 * 1024)
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as output:
                staged = Path(output.name)
                for chunk in chunks:
                    output.write(chunk)
                size = output.tell()
            if not response.headers.get("Content-Encoding"):
                length = response.headers.get("Content-Length", "")
                if length.isdecimal() and size != int(length):
                    raise ScreenScraperError(f"{target.name} 的下载长度不完整")
        with staged.open("rb") as content:
            if not valid_media_header(content.read(16), target.suffix[1:]):
                raise ScreenScraperError(f"{target.name} 的响应不是预期的媒体文件")
        if target.is_symlink():
            raise ValueError(f"媒体目标是符号链接：{target}")
        # Keep an already published, nonempty file, including one from a concurrent scrape.
        if target.is_file() and target.stat().st_size:
            return
        if os.name == "nt" and not target.exists():
            try:
                staged.rename(target)
            except FileExistsError:
                return
        else:
            staged.replace(target)
    except requests.RequestException as error:
        raise ScreenScraperError(f"{target.name} 下载失败（{type(error).__name__}）") from None
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def existing_media(directory):
    files = {path.name.casefold(): path for path in sorted(directory.iterdir())
             if not path.is_symlink() and path.is_file() and path.stat().st_size} if directory.is_dir() else {}
    assets = {}
    for key, _, names, extensions in MEDIA_TYPES.values():
        for name in (f"{stem}.{ext}" for stem in names for ext in (*extensions, "jpeg")):
            if name in files:
                assets[key] = files[name]
                break
    return assets


class Scraper:
    def __init__(self, credentials, system_overrides):
        self.client = ScreenScraper(credentials)
        self.systems = {**SYSTEM_IDS, **system_overrides}

    def close(self):
        self.client.session.close()

    def scrape(self, platform, directory, *, search=None, game_id=None, protected=()):
        present = set(existing_media(directory)) | set(protected)
        if all(key in present for key, *_ in MEDIA_TYPES.values()):
            print(f"[媒体已齐全] {directory}")
            return
        system = int(self.systems[platform])
        if game_id is None:
            exact = match_key(search or "")
            if not exact:
                raise ScreenScraperError("请提供可搜索的游戏名或 ScreenScraper ID")
            games = self.client.search(search, system_id=system).get("response", {}).get("jeux", [])
            ids = {int(game["id"]) for game in games if game.get("id")
                   and str(game.get("systeme", {}).get("id")) == str(system)
                   and any(match_key(name.get("text") or "") == exact for name in game.get("noms", []))}
            if len(ids) != 1:
                raise ScreenScraperError(f"‘{search}’匹配到 {len(ids)} 个同机种同名游戏，请提供 ScreenScraper ID")
            game_id = ids.pop()
        game = self.client.game_info(int(game_id), system_id=system).get("response", {}).get("jeu", {})
        if not game or str(game.get("systeme", {}).get("id")) != str(system):
            raise ScreenScraperError(f"ScreenScraper 游戏 {game_id} 不存在或机种不一致")
        picked = pick_target_medias(game)
        directory.mkdir(parents=True, exist_ok=True)
        failures = []
        for name, (key, stem, _, extensions) in MEDIA_TYPES.items():
            if key in present:
                continue
            media = picked.get(name)
            extension = str(media.get("format") or "").casefold().lstrip(".") if media else ""
            extension = "jpg" if extension == "jpeg" else extension
            if extension not in extensions:
                print(f"[媒体缺项] {stem}")
                continue
            target = directory / f"{stem}.{extension}"
            try:
                download_media(self.client.session, media["url"], target)
                print(f"[媒体就绪] {target}")
            except (OSError, ValueError, ScreenScraperError) as error:
                failures.append(str(error))
        if failures:
            raise ScreenScraperError("；".join(failures))
