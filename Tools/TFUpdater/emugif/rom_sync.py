import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import unicodedata
import zipfile
import zlib
from collections import defaultdict
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from urllib.parse import unquote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

from Tools.rom_scanner import HEADER_BYTES, RomHasher

from .baidu_download import download_baidu
from .baidu_share import BaiduShare, ROM_SUFFIXES, find_files


SITE = "https://dat.emugif.com/"
UPDATE_PAGE = urljoin(SITE, "html/game-update.html?consoleType=update")
API = urljoin(SITE, "api/?action=user_gameList")
PROJECT_ROOT = Path(__file__).resolve().parents[3]
CATALOG = PROJECT_ROOT / "emugif_catalog.json"
CONFIG = PROJECT_ROOT / "tf_updater.json"
PAGE_SIZE = 30
BUFFER_SIZE = 1024 * 1024
CHD_SHA1_LAYOUTS = {3: (120, 80), 4: (108, 48), 5: (124, 84)}
SGT = timezone(timedelta(hours=8))
PLATFORMS = {
    "gb": ("GB", "gb"), "gbc": ("GBC", "gbc"), "gba": ("GBA", "gba"),
    "nds": ("NDS", "nds"), "3ds": ("3ds", "3ds cci"),
    "nes": ("FC", "nes unf unif"), "fds": ("FDS", "fds"),
    "snes": ("SFC", "sfc smc"), "md": ("MD", "md gen smd bin"),
    "mdcd": ("MD-CD", "chd"), "ngpc": ("NGPC", "ngc ngp"),
    "n64": ("N64", "z64 n64 v64"), "dc": ("DC", "chd"),
    "wsc": ("WSC", "wsc ws"), "ws": ("WS", "ws"),
    "ngc": ("GC", "iso rvz gcz"), "ss": ("SS", "chd"),
    "pce": ("PCE", "pce"), "pcecd": ("PCE-CD", "chd"),
    "pcfx": ("PC-FX", "chd"), "wii": ("Wii", "iso rvz wbfs"),
    "ps": ("PS1", "chd pbp"), "ps2": ("PS2", "iso chd"),
    "psp": ("PSP", "iso cso chd"), "gg": ("GG", "gg"),
    "sms": ("SMS", "sms"), "xbox": ("Xbox", "iso"),
}
JSON_PLATFORMS = {"SFC": "snes", "PS1": "ps", "PS": "ps", "PSX": "ps", "PS2": "ps2", "GBA": "gba"}
JSONDB_LOCK = ".tf-updater-jsondb.lock"


def positive_int(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def hex_digest(value, length):
    value = str(value or "").lower().strip()
    return value if re.fullmatch(rf"[0-9a-f]{{{length}}}", value) else ""


def web_link(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value.startswith(("https://", "http://", "/")):
        return ""
    value = urljoin(SITE, value)
    try:
        parsed = urlsplit(value)
        if parsed.scheme in {"http", "https"} and parsed.hostname and parsed.username is None:
            return value
    except ValueError:
        pass
    return ""


def normalize(row):
    fields = ("id", "consoleType", "title", "orgTitle", "version", "fixVersion", "language", "sourceRom")
    game = {key: str(row.get(key) or "").strip() for key in fields}
    if not game["id"].isascii() or not game["id"].isdecimal() or not game["title"] or not game["consoleType"]:
        raise ValueError("更新日志中出现缺少 ID、游戏名或平台的条目")
    game["updateTime"] = positive_int(row.get("updateTime"))
    game["publishTime"] = positive_int(row.get("publishTime"))
    game["links"] = list(dict.fromkeys(
        link for index in range(1, 5) if (link := web_link(row.get(f"link{index}")))
    ))
    game["roms"] = [
        {
            "extension": str(rom.get("extension") or "").lower().strip().lstrip("."),
            "size": positive_int(rom.get("romSize")),
            "sha1": hex_digest(rom.get("romSHA1"), 40),
            "crc32": hex_digest(rom.get("romCRC"), 8),
            "discId": str(rom["discId"]) if rom.get("discId") is not None else "",
        }
        for rom in row.get("roms") or []
    ]
    return game


def fetch_page(start, console_type="update"):
    form = urlencode({
        "consoleType": console_type, "limit": PAGE_SIZE, "start": start,
        "match": "", "sortid": 0, "norom": "false", "orderby": 0,
    }).encode("ascii")
    request = Request(API, data=form, headers={
        "Referer": UPDATE_PAGE, "User-Agent": "emugif-rom-sync/1.0",
    })
    with urlopen(request, timeout=30) as response:
        payload = json.load(response)
    data = payload.get("data")
    if str(payload.get("code")) != "200" or not isinstance(data, dict):
        raise ValueError("EmuGIF 更新日志接口返回错误")
    items = data.get("items")
    total = positive_int(data.get("total"))
    if not isinstance(items, list) or (start < total and not items):
        raise ValueError("EmuGIF 更新日志分页格式异常")
    return items, total


def save_catalog(path, catalog):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
    ) as output:
        pending = Path(output.name)
        try:
            json.dump(catalog, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def scan(args, *, console_type="update"):
    games = {}
    page = 0
    while args.pages is None or page < args.pages:
        if page:
            time.sleep(0.5)
        offset = page * PAGE_SIZE
        rows, total = fetch_page(offset, console_type)
        for row in rows:
            game = normalize(row)
            games.setdefault(game["id"], game)
        page += 1
        if offset + len(rows) >= total:
            break
    with update_lock(args.catalog.parent, f".{args.catalog.name}.lock"):
        if args.catalog.is_file():
            for game in load_catalog(args.catalog):
                games.setdefault(game["id"], game)
        catalog = {
            "source": UPDATE_PAGE if console_type == "update" else SITE,
            "scanned_at": datetime.now(SGT).isoformat(timespec="seconds"),
            "games": list(games.values()),
        }
        save_catalog(args.catalog, catalog)
    print(f"已抓取 {page} 页，清单累计 {len(games)} 条：{args.catalog}")


def allowed_extensions(game):
    return PLATFORMS.get(game["consoleType"], ("", ""))[1].split()


def supported_roms(game):
    extensions = allowed_extensions(game)
    return [rom for rom in game["roms"] if rom["extension"] in extensions]


def expected_rom(game):
    roms = supported_roms(game)
    if len(roms) == 1:
        rom = roms[0]
        if rom["size"] and (rom["sha1"] or rom["crc32"]):
            return rom
    return None


def directory_roms(game):
    roms = supported_roms(game)
    if game["consoleType"] in {"dc", "ss"} and len(roms) > 1:
        by_disc = {str(rom["discId"]): rom for rom in roms}
        order = [str(index) for index in range(len(roms))]
        if set(order) == by_disc.keys() and all(rom["size"] and (rom["sha1"] or rom["crc32"]) for rom in roms):
            return [by_disc[disc] for disc in order]
        return []
    if game["consoleType"] in {"ps", "ps2"} and len(roms) > 1:
        if all(rom["size"] and (rom["sha1"] or rom["crc32"]) for rom in roms):
            return roms
    return [rom] if (rom := expected_rom(game)) else []


def direct_links(game, rom):
    for link in game["links"]:
        parsed = urlsplit(link)
        suffix = PurePosixPath(unquote(parsed.path)).suffix.lower()
        if parsed.scheme == "https" and suffix in {".zip", "." + rom["extension"]}:
            yield link


def is_hack_directory(name):
    name = name.casefold()
    return name == "hack" or name.endswith(" hack")


def reject_hack_rom_path(folder, target, resolved):
    directories = (*target.relative_to(folder).parts[:-1], *resolved.relative_to(folder).parts[:-1])
    if any(is_hack_directory(part) for part in directories):
        raise ValueError(f"跳过 hack 目录：{target.parent}")


def destination_dir(args, game):
    platform = game["consoleType"]
    default = PLATFORMS[platform][0]
    name = dict(args.folder).get(platform, default)
    if name in {"", ".", ".."} or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name.endswith((" ", ".")):
        raise ValueError(f"平台目录名无效：{name}")
    if is_hack_directory(name):
        raise ValueError(f"跳过 hack 目录：{name}")
    if not args.roms_root.is_dir():
        raise ValueError(f"找不到 ROM 根目录：{args.roms_root}")
    root = args.roms_root.resolve(strict=True)
    target = root / name
    if not target.is_dir() or target.is_symlink() or target.resolve(strict=True) != target:
        raise ValueError(f"找不到 TF 卡机种子目录：{target}")
    return target


def chd_header_sha1(block):
    if len(block) < 16 or not block.startswith(b"MComprHD"):
        return ""
    header_size = int.from_bytes(block[8:12], "big")
    version = int.from_bytes(block[12:16], "big")
    expected_size, offset = CHD_SHA1_LAYOUTS.get(version, (0, 0))
    if header_size != expected_size or not offset or len(block) < header_size:
        return ""
    digest = block[offset:offset + 20]
    return digest.hex() if any(digest) else ""


def read_hashes(source, max_bytes, output=None):
    size = crc = 0
    sha1 = hashlib.sha1()
    chd_sha1 = ""
    while chunk := source.read(BUFFER_SIZE):
        if size == 0:
            chd_sha1 = chd_header_sha1(chunk)
        size += len(chunk)
        if size > max_bytes:
            raise ValueError("文件超过预期大小或 --max-mib 指定的上限")
        sha1.update(chunk)
        crc = zlib.crc32(chunk, crc)
        if output is not None:
            output.write(chunk)
    hashes = {"size": size, "sha1": sha1.hexdigest(), "crc32": f"{crc:08x}"}
    if chd_sha1:
        hashes["chd_sha1"] = chd_sha1
    return hashes


def verified(hashes, rom):
    if hashes["size"] != rom["size"]:
        return False
    if not rom["sha1"]:
        return hashes["crc32"] == rom["crc32"]
    if hashes["sha1"] == rom["sha1"]:
        return True
    # EmuGIF can publish the CHD header SHA-1 alongside a whole-file CRC32.
    return (rom["extension"] == "chd"
            and hashes.get("chd_sha1") == rom["sha1"]
            and hashes["crc32"] == rom["crc32"])


def zip_members(archive, rom):
    return [
        entry for entry in archive.infolist()
        if not entry.is_dir() and entry.file_size == rom["size"]
        and PurePosixPath(entry.filename).suffix.lower() == "." + rom["extension"]
        and (not rom["crc32"] or rom["sha1"] or f"{entry.CRC:08x}" == rom["crc32"])
    ]


def installed_paths(folder, recursive):
    if not recursive:
        yield from folder.iterdir()
        return
    for parent, dirs, files in os.walk(folder.resolve()):
        directory = Path(parent)
        dirs[:] = [name for name in dirs if name.casefold() != "media" and not name.startswith(".")
                   and not is_hack_directory(name)
                   and (directory / name).resolve() == directory / name]
        yield from (directory / name for name in files)


def matches_installed(folder, rom, *, recursive=False, allow_zip=True):
    for path in installed_paths(folder, recursive):
        suffix = path.suffix.lower()
        if suffix not in {".zip", "." + rom["extension"]} or path.is_symlink() or not path.is_file():
            continue
        if suffix == ".zip":
            if not allow_zip:
                continue
            try:
                with zipfile.ZipFile(path) as archive:
                    for member in zip_members(archive, rom):
                        with archive.open(member) as source:
                            if verified(read_hashes(source, rom["size"]), rom):
                                return path
            except (RuntimeError, ValueError, zipfile.BadZipFile, zlib.error):
                continue
        elif path.stat().st_size == rom["size"]:
            with path.open("rb") as source:
                if verified(read_hashes(source, rom["size"]), rom):
                    return path
    return None


def release_label(game):
    name = " ".join(filter(None, (game["title"], game["version"], game["fixVersion"])))
    return name + (f' [{game["language"]}]' if game["language"] else "")


def publish(source, folder, game, extension, max_bytes, rom):
    with tempfile.NamedTemporaryFile(dir=folder, suffix=".part", delete=False) as output:
        pending = Path(output.name)
        try:
            hashes = read_hashes(source, min(max_bytes, rom["size"]) if rom else max_bytes, output)
            if not hashes["size"] or (rom and not verified(hashes, rom)):
                raise ValueError("ROM 大小或校验值与 EmuGIF 记录不符")
            label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", release_label(game))
            label = label[:100].strip(" .") or "ROM"
            target = folder / f'{label} [emugif-{game["id"]}-{hashes["sha1"][:12]}].{extension}'
            output.flush()
            os.fsync(output.fileno())
            output.close()
            try:
                if os.name == "nt":
                    pending.rename(target)
                else:
                    os.link(pending, target)
            except FileExistsError:
                with target.open("rb") as existing:
                    if read_hashes(existing, hashes["size"]) != hashes:
                        raise ValueError(f"目标文件已存在，内容不同：{target}") from None
                return target, False
            return target, True
        finally:
            output.close()
            pending.unlink(missing_ok=True)


def install(path, folder, game, rom, max_bytes):
    suffix = path.suffix.lower().lstrip(".")
    if suffix == "zip" or zipfile.is_zipfile(path):
        if rom is None:
            raise ValueError("ZIP 导入需要站点提供单文件 ROM 校验值，请先解压后指定 ROM")
        with zipfile.ZipFile(path) as archive:
            members = zip_members(archive, rom)
            if not members:
                raise ValueError("ZIP 内没有与 EmuGIF 记录匹配的 ROM")
            for member in members:
                try:
                    with archive.open(member) as source:
                        return publish(source, folder, game, rom["extension"], max_bytes, rom)
                except ValueError:
                    if member is members[-1]:
                        raise
    if suffix not in allowed_extensions(game) or (rom and suffix != rom["extension"]):
        raise ValueError(f"此平台或条目不支持 .{suffix} 文件")
    with path.open("rb") as source:
        return publish(source, folder, game, suffix, max_bytes, rom)


def download(link, path, max_bytes):
    request = Request(link, headers={"User-Agent": "emugif-rom-sync/1.0"})
    with urlopen(request, timeout=30) as response:
        content_type = response.headers.get_content_type()
        if not response.geturl().startswith("https://") or content_type.startswith("text/") or content_type in {
            "application/json", "application/xhtml+xml", "application/xml",
        }:
            raise ValueError("链接返回了网页、文本或不安全的跳转")
        length = positive_int(response.headers.get("Content-Length"))
        if length > max_bytes:
            raise ValueError("下载文件超过 --max-mib 指定的上限")
        size = 0
        with path.open("wb") as output:
            while chunk := response.read(BUFFER_SIZE):
                size += len(chunk)
                if size > max_bytes:
                    raise ValueError("下载文件超过 --max-mib 指定的上限")
                output.write(chunk)
        if not size or (length and size != length):
            raise ValueError("下载内容为空或长度与服务器声明不符")


def describe(game):
    moment = game["updateTime"]
    date = datetime.fromtimestamp(moment, SGT).strftime("%Y-%m-%d %H:%M") if moment else "日期未知"
    return f'{game["id"]} [{game["consoleType"]}] {release_label(game)} ({date})'


def show_links(game):
    for link in game["links"]:
        print(f"  {link}")


def sync(args, games, *, on_installed=None):
    failures = 0
    if args.apply and not args.roms_root.is_dir():
        raise ValueError(f"找不到 ROM 根目录：{args.roms_root}")
    for game in games:
        rom = expected_rom(game)
        links = list(direct_links(game, rom)) if rom else []
        if not args.apply or (not links and (not rom or on_installed is None)):
            status = "可自动下载" if links else "需手动处理"
            print(f"[{status}] {describe(game)}")
            show_links(game)
            continue
        try:
            try:
                folder = destination_dir(args, game)
            except ValueError:
                if links:
                    raise
                print(f"[需手动处理] {describe(game)}")
                show_links(game)
                continue
            existing = matches_installed(folder, rom, recursive=on_installed is not None)
            if existing:
                print(f"[已存在] {describe(game)} → {existing}")
                if on_installed is not None:
                    on_installed(game, folder, (existing,))
                continue
            if not links:
                print(f"[需手动处理] {describe(game)}")
                show_links(game)
                continue
            with tempfile.TemporaryDirectory(prefix="emugif-") as temporary:
                for link in links:
                    suffix = PurePosixPath(unquote(urlsplit(link).path)).suffix
                    path = Path(temporary) / f"download{suffix}"
                    try:
                        download(link, path, args.max_mib * BUFFER_SIZE)
                        target, created = install(path, folder, game, rom, args.max_mib * BUFFER_SIZE)
                        print(f"[{'已写入' if created else '已存在'}] {describe(game)} → {target}")
                        if on_installed is not None:
                            on_installed(game, folder, (target,))
                        break
                    except (OSError, ValueError, RuntimeError, HTTPException, zipfile.BadZipFile, zlib.error) as error:
                        print(f"[链接失败] {link} → {error}", file=sys.stderr)
                else:
                    print(f"[需手动处理] {describe(game)}")
                    show_links(game)
                    failures += 1
        except (OSError, ValueError) as error:
            print(f"[失败] {describe(game)} → {error}", file=sys.stderr)
            failures += 1
    return int(bool(failures))


def import_rom(args, game, *, on_installed=None):
    if not allowed_extensions(game):
        raise ValueError(f'暂未配置平台 {game["consoleType"]} 的可导入 ROM 格式')
    rom = None if args.unverified else expected_rom(game)
    if rom is None and not args.unverified:
        raise ValueError("此条目没有单文件 ROM 校验数据。确认是可运行的独立 ROM 后可用 --unverified 导入")
    folder = destination_dir(args, game)
    if on_installed is not None and not args.apply:
        if args.unverified and (args.file.suffix.lower() == ".zip" or zipfile.is_zipfile(args.file)):
            raise ValueError("未校验的 ZIP 请先解压并指定裸 ROM")
        with local_roms(args.file, set(allowed_extensions(game))) as assets:
            eligible = [asset for asset in assets if 0 < asset.size <= args.max_mib * BUFFER_SIZE
                        and (rom is None or (asset.extension == rom["extension"] and asset.size == rom["size"]))]
            for asset in eligible:
                with asset.open_source() as source:
                    hashes = read_hashes(source, asset.size)
                if rom is None or verified(hashes, rom):
                    print(f"[可导入] {asset.label} → {folder} / {describe(game)}")
                    return
        raise ValueError("来源文件没有符合格式、大小及校验要求的 ROM")
    if rom and (existing := matches_installed(folder, rom, recursive=on_installed is not None)):
        print(f"[已存在] {existing}")
        if on_installed is not None:
            on_installed(game, folder, (existing,))
        return
    target, created = install(args.file, folder, game, rom, args.max_mib * BUFFER_SIZE)
    print(f"[{'已写入' if created else '已存在'}] {target}")
    if on_installed is not None:
        on_installed(game, folder, (target,))


@dataclass(frozen=True)
class LocalRom:
    label: str
    extension: str
    size: int
    open_source: Callable[[], BinaryIO]
    archived: bool = False


@contextmanager
def local_roms(path, extensions):
    extension = path.suffix.lower().lstrip(".")
    if extension == "zip" or (extension in extensions and zipfile.is_zipfile(path)):
        with zipfile.ZipFile(path) as archive:
            yield [
                LocalRom(f"{path.name} / {member.filename}", suffix, member.file_size,
                         lambda member=member: archive.open(member), archived=True)
                for member in archive.infolist()
                if not member.is_dir()
                and (suffix := PurePosixPath(member.filename).suffix.lower().lstrip(".")) in extensions
            ]
    elif extension in extensions:
        yield [LocalRom(path.name, extension, path.stat().st_size, lambda: path.open("rb"))]
    else:
        yield []


def import_local_rom(args, asset, candidates, *, recursive=False):
    if not candidates:
        print(f"[需手动处理] {asset.label} → 清单中没有扩展名及大小匹配的记录")
        return
    max_bytes = args.max_mib * BUFFER_SIZE
    if asset.size > max_bytes:
        print(f"[需手动处理] {asset.label} → 超过 --max-mib 指定的上限")
        return
    with asset.open_source() as source:
        hashes = read_hashes(source, asset.size)
    matches = [(game, rom) for game, rom in candidates if verified(hashes, rom)]
    if not matches:
        print(f"[需手动处理] {asset.label} → 校验值不匹配")
        return
    if len({game["consoleType"] for game, _ in matches}) > 1:
        ids = ", ".join(game["id"] for game, _ in matches)
        print(f"[需手动处理] {asset.label} → 匹配多个平台，条目 ID：{ids}")
        return
    game, rom = max(matches, key=lambda match: match[0]["updateTime"])
    if not args.apply:
        print(f"[可导入] {asset.label} → {describe(game)}")
        return
    folder = destination_dir(args, game)
    if existing := matches_installed(folder, rom, recursive=recursive, allow_zip=len(supported_roms(game)) == 1):
        print(f"[已存在] {asset.label} → {existing}")
        return game, folder, existing
    with asset.open_source() as source:
        target, created = publish(source, folder, game, rom["extension"], max_bytes, rom)
    print(f"[{'已写入' if created else '已存在'}] {asset.label} → {target}")
    return game, folder, target


def import_directory(args, games, *, on_installed=None):
    if not args.directory.is_dir():
        raise ValueError(f"找不到下载目录：{args.directory}")
    if args.apply and not args.roms_root.is_dir():
        raise ValueError(f"找不到 ROM 根目录：{args.roms_root}")
    index = defaultdict(list)
    for game in games:
        for rom in directory_roms(game):
            index[(rom["extension"], rom["size"])].append((game, rom))
    extensions = {extension for platform in PLATFORMS.values() for extension in platform[1].split()}
    checked = failures = 0
    multidisc = {}
    file_errors = (OSError, ValueError, RuntimeError, zipfile.BadZipFile, zlib.error)
    paths = installed_paths(args.directory, recursive=getattr(args, "recursive", False))
    for path in sorted(paths):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            with local_roms(path, extensions) as assets:
                for asset in assets:
                    checked += 1
                    try:
                        result = import_local_rom(args, asset, index.get((asset.extension, asset.size), ()),
                                                  recursive=on_installed is not None)
                        if result:
                            game, folder, target = result
                            if len(supported_roms(game)) > 1:
                                multidisc[(game["consoleType"], game["id"])] = (game, folder)
                            elif on_installed is not None:
                                on_installed(game, folder, (target,))
                    except file_errors as error:
                        print(f"[失败] {asset.label} → {error}", file=sys.stderr)
                        failures += 1
        except file_errors as error:
            print(f"[失败] {path.name} → {error}", file=sys.stderr)
            failures += 1
    for game, folder in multidisc.values():
        try:
            targets = tuple(matches_installed(folder, rom, recursive=on_installed is not None, allow_zip=False)
                            for rom in directory_roms(game))
            if None in targets or len(set(targets)) != len(targets):
                raise ValueError("光盘未收齐或无法区分，补齐各盘后重试")
            if on_installed is not None:
                on_installed(game, folder, targets)
        except file_errors as error:
            print(f"[失败] {describe(game)} → {error}", file=sys.stderr)
            failures += 1
    print(f"已检查 {checked} 个 ROM，{failures} 个读取或写入错误。")
    return int(bool(failures))


def json_target(args, data=None):
    if data is None:
        data = read_settings(args.json_file)
    name = str(data.get("platform", "")).upper()
    platform = JSON_PLATFORMS.get(name)
    if not platform:
        mapped = [key for key, folder in args.folder if key in JSON_PLATFORMS.values() and folder.upper() == name]
        if len(mapped) == 1:
            platform = mapped[0]
    if not platform:
        raise ValueError("update-json 支持 jsondb 的 SFC、PS1、PS2 和 GBA")
    selector = args.game.strip().casefold()
    matches = [
        game for game in data["games"]
        if selector and any(str(game.get(key) or "").strip().casefold() == selector
                            for key in ("id", "game", "canonical_name"))
    ]
    if len(matches) != 1:
        raise ValueError(f"JSON 中匹配到 {len(matches)} 个游戏，请使用条目 ID：{args.game}")
    game = matches[0]
    paths = list(dict.fromkeys(
        path.replace("\\", "/") for path in [game.get("file"), *game.get("roms", [])]
        if path
    ))
    if args.rom_path is not None:
        selection = args.rom_path.replace("\\", "/")
        if selection not in paths:
            raise ValueError(f"--rom-path 必须与此游戏在 JSON 中的路径一致：{', '.join(paths)}")
    elif len(paths) == 1:
        selection = paths[0]
    else:
        raise ValueError(f"请用 --rom-path 指定此游戏的一个 ROM 路径：{', '.join(paths)}")
    parts = selection.split("/")
    if any(
        part in {"", ".", ".."} or re.search(r'[<>:"|?*\x00-\x1f]', part)
        or part.endswith((" ", ".")) or re.match(
            r"^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])(?:\.|$)", part, re.IGNORECASE,
        )
        for part in parts
    ):
        raise ValueError(f"JSON ROM 路径无效：{selection}")
    folder = destination_dir(args, {"consoleType": platform})
    target = folder.joinpath(*parts)
    resolved = target.resolve()
    if target.is_symlink() or not resolved.is_relative_to(folder):
        raise ValueError(f"JSON ROM 路径指向机种目录之外或使用了符号链接：{target}")
    reject_hack_rom_path(folder, target, resolved)
    if target.exists() and not target.is_file():
        raise ValueError(f"目标路径不是普通文件：{target}")
    return platform, game, target


def title_key(value):
    value = unicodedata.normalize("NFKC", str(value or "")).casefold()
    value = re.sub(r"\[(?:简|繁|简繁|简&繁|汉化|chs|cht)\]|\s+汉化版\s*$", "", value)
    return "".join(character for character in value if character.isalnum())


def same_game(game, release):
    names = {title_key(game.get(field)) for field in ("game", "canonical_name", "x_scrapername")} - {""}
    return bool(names.intersection(title_key(release.get(field)) for field in ("title", "orgTitle")))


def update_specs(args, platform, game):
    if args.unverified:
        return None
    if not args.catalog.is_file():
        raise ValueError(f"清单不存在，请先运行 scan：{args.catalog}")
    games = json.loads(args.catalog.read_text(encoding="utf-8"))["games"]
    entry = next((game for game in games if game["id"] == args.emugif_id), None)
    if entry is None or entry["consoleType"] != platform:
        raise ValueError(f"清单中没有此机种的 EmuGIF 条目：{args.emugif_id}")
    if not same_game(game, entry) and str(game.get("emugif_id", "")) != entry["id"]:
        raise ValueError(f"EmuGIF 条目与目标游戏名称不一致：{entry.get('title', entry['id'])}")
    specs = [rom for rom in entry["roms"] if rom["size"] and (rom["sha1"] or rom["crc32"])]
    if not specs:
        raise ValueError("该 EmuGIF 条目没有可用的校验数据")
    if platform in {"ps", "ps2"}:
        discs = {str(rom.get("discId", "")) for rom in specs} - {""}
        if len(discs) > 1:
            paths = list(dict.fromkeys(
                path.replace("\\", "/") for path in [game.get("file"), *game.get("roms", [])]
                if path and PurePosixPath(path).suffix.lower().lstrip(".") in allowed_extensions(entry)
            ))
            selection = (args.rom_path or "").replace("\\", "/")
            if selection not in paths or discs != {str(index) for index in range(len(paths))}:
                raise ValueError("EmuGIF 盘号与 JSONDB 中的 ROM 路径不一致")
            disc = str(paths.index(selection))
            specs = [rom for rom in specs if str(rom.get("discId", "")) == disc]
    return specs


def same_rom(target, extension, hashes):
    try:
        with local_roms(target, {extension}) as assets:
            if len(assets) == 1 and assets[0].size == hashes["size"]:
                with assets[0].open_source() as source:
                    return read_hashes(source, hashes["size"]) == hashes
    except (RuntimeError, zipfile.BadZipFile, zlib.error):
        return False
    return False


def replacement_zip_name(target, extension):
    if target.is_file() and not target.is_symlink():
        try:
            with zipfile.ZipFile(target) as archive:
                entries = archive.infolist()
                if len(entries) == 1 and not entries[0].is_dir():
                    name = entries[0].filename
                    member = PurePosixPath(name)
                    if (member.suffix.lower() == f".{extension}" and not member.is_absolute()
                            and ".." not in member.parts and not re.search(r'[:\\\x00-\x1f]', name)):
                        return name
        except zipfile.BadZipFile:
            pass
    return f"{target.stem}.{extension}"


@contextmanager
def stage_update(source, target, asset, hashes, max_bytes):
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            if target.suffix.lower() == ".zip":
                with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    name = replacement_zip_name(target, asset.extension)
                    with archive.open(name, "w", force_zip64=asset.size >= zipfile.ZIP64_LIMIT) as output:
                        written = read_hashes(source, min(max_bytes, asset.size), output)
            else:
                written = read_hashes(source, min(max_bytes, asset.size), temporary)
            if written != hashes:
                raise ValueError("来源文件在读取期间发生变化")
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary.close()
            yield staged
        finally:
            temporary.close()
            staged.unlink(missing_ok=True)


def commit_update(staged, target, asset, hashes, *, existing_only=False, before_commit=None):
    key = hashlib.sha256(target.name.casefold().encode()).hexdigest()[:16]
    with update_lock(target.parent, f".emugif-{key}.lock"):
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"目标路径在写入前发生变化：{target}")
        if existing_only and not target.is_file():
            raise ValueError(f"卡上的目标 ROM 已不存在：{target}")
        unchanged = target.is_file() and same_rom(target, asset.extension, hashes)
        if before_commit is not None:
            before_commit(staged)
        if unchanged:
            print(f"[已是相同内容] {target}")
            return False
        staged.replace(target)
        print(f"[已更新] {target}")
        return True


def save_update(source, target, asset, hashes, max_bytes, *, before_commit=None):
    with stage_update(source, target, asset, hashes, max_bytes) as staged:
        commit_update(staged, target, asset, hashes, existing_only=before_commit is not None,
                      before_commit=before_commit)


@contextmanager
def matched_json_replacement(args, platform, game, target):
    if not args.file.is_file():
        raise ValueError(f"找不到来源文件：{args.file}")
    extensions = set(allowed_extensions({"consoleType": platform}))
    suffix = target.suffix.lower().lstrip(".")
    if suffix != "zip":
        extensions.intersection_update({suffix})
    if not extensions or (suffix == "zip" and platform not in {"snes", "gba"}):
        raise ValueError(f"此机种不支持该 JSON 目标格式：{target.name}")
    specs = update_specs(args, platform, game)
    max_bytes = args.max_mib * BUFFER_SIZE
    with local_roms(args.file, extensions) as assets:
        matches = []
        for asset in assets:
            if not 0 < asset.size <= max_bytes:
                continue
            comparable = [
                rom for rom in specs if rom["extension"] == asset.extension and rom["size"] == asset.size
            ] if specs is not None else None
            if comparable == []:
                continue
            with asset.open_source() as source:
                hashes = read_hashes(source, asset.size)
            if hashes["size"] == asset.size and (
                comparable is None or any(verified(hashes, rom) for rom in comparable)
            ):
                matches.append((asset, hashes))
        if len(matches) != 1:
            raise ValueError(f"找到 {len(matches)} 个符合目标格式、大小和校验要求的 ROM，请确认来源文件")
        asset, hashes = matches[0]
        yield asset, hashes, max_bytes


def update_json(args):
    platform, game, target = json_target(args)
    with matched_json_replacement(args, platform, game, target) as replacement:
        asset, _, _ = replacement
        print(f"[{'准备写入' if args.apply else '预览'}] {game['game']}：{asset.label} → {target}")
        if args.apply:
            apply_rom_update(args, target, replacement=replacement)


@contextmanager
def update_lock(root, filename=".tf-updater.lock"):
    lock = root / filename
    try:
        handle = lock.open("xb")
    except FileExistsError:
        raise ValueError(f"此目录有更新锁：{lock}。确认没有更新器运行后可移除残留锁。") from None
    try:
        with handle:
            yield
    finally:
        lock.unlink(missing_ok=True)


def apply_rom_update(args, target, *, replacement=None, before_commit=None):
    db_path = args.json_file.resolve()
    with update_lock(db_path.parent, JSONDB_LOCK):
        data = read_settings(db_path)
        platform, game, current_target = json_target(args, data)
        if current_target != target:
            raise ValueError("JSON ROM 路径在更新期间发生变化")
        if replacement is not None:
            asset, hashes, maximum = replacement
            if before_commit is None:
                target.parent.mkdir(parents=True, exist_ok=True)
            with asset.open_source() as source:
                save_update(source, target, asset, hashes, maximum, before_commit=before_commit)

        folder = destination_dir(args, {"consoleType": platform})
        if refresh_rom_hash(game, folder, target):
            save_catalog(db_path, data)


def refresh_rom_hash(game, folder, target):
    relative = target.relative_to(folder).as_posix()
    size, digest, header = RomHasher().hash_rom(target)
    update = {"exists": True, "size": size, "sha256_full": digest,
              "md5_header": header, "header_bytes": HEADER_BYTES}
    records = game.get("rom_hashes") or []
    for record in records:
        path = (record.get("rom_rel") or "").replace("\\", "/").removeprefix("./")
        if os.path.normcase(path) == os.path.normcase(relative):
            if all(record.get(key) == value for key, value in update.items()):
                return False
            record.update(update)
            break
    else:
        records.append({"rom_rel": relative, **update})
    game["rom_hashes"] = records
    return True


def platform_folder(value):
    platform, separator, folder = value.partition("=")
    if not separator or platform not in PLATFORMS or not folder:
        raise argparse.ArgumentTypeError("请使用已支持的站点平台代码=子目录名，如 nes=NES")
    return platform, folder


def above_zero(value):
    number = positive_int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("请输入正整数")
    return number


def configured_directory(settings, config_path, key):
    value = settings.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"配置文件 {config_path} 需要设置 {key}")
    return config_path.resolve().parent / value


def read_settings(path):
    settings = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(settings, dict):
        raise ValueError(f"配置文件应为 JSON 对象：{path}")
    return settings


def load_catalog(path):
    if not path.is_file():
        raise ValueError(f"清单不存在，请先运行 scan：{path}")
    return json.loads(path.read_text(encoding="utf-8-sig"))["games"]


def configure_paths(args):
    json_name = None
    if args.command == "update-json":
        path = args.json_file
        if path.parent == Path(".") and not path.is_file():
            json_name = path if path.suffix else path.with_suffix(".json")
    if args.roms_root is not None and json_name is None:
        return

    settings = {"roms_root": r"F:\roms", "jsondb_dir": str(PROJECT_ROOT / "jsondb")}
    if args.config.is_file():
        settings.update(read_settings(args.config))
    if args.roms_root is None:
        args.roms_root = configured_directory(settings, args.config, "roms_root")
    if json_name is not None:
        args.json_file = configured_directory(settings, args.config, "jsondb_dir") / json_name


def probe_baidu(args):
    if bool(args.url) == bool(args.id) or (args.password is not None and not args.url):
        raise ValueError("请传入一个分享链接或指定 --id；--password 仅用于分享链接")
    if args.url:
        jobs = [(None, "", args.url)]
    else:
        games = {game["id"]: game for game in json.loads(args.catalog.read_bytes())["games"]}
        jobs = []
        for identifier in dict.fromkeys(args.id):
            game = games.get(identifier)
            if game is None:
                raise ValueError(f"清单中没有 EmuGIF 条目 {identifier}")
            jobs.extend(
                (identifier, game["title"], link) for link in game["links"]
                if link.startswith("https://pan.baidu.com/s/")
            )
            if not any(job[0] == identifier for job in jobs):
                print(f"[没有百度网盘分享] {identifier} {game['title']}", file=sys.stderr)
    suffixes = frozenset("." + ext.lower().lstrip(".") for ext in args.ext) if args.ext else ROM_SUFFIXES
    cache = {}
    results = []
    failed = False
    for identifier, title, link in jobs:
        try:
            if link not in cache:
                share = BaiduShare(link, password=args.password)
                files = find_files(share, suffixes=suffixes, match=args.match, max_requests=args.max_requests)
                cache[link] = share.url, files
            url, files = cache[link]
            results.append({"id": identifier, "title": title, "url": url, "files": [asdict(item) for item in files]})
            if not args.json:
                heading = f"{identifier} {title}" if identifier else url
                print(f"[匹配 {len(files)} 个候选] {heading}")
                for item in files:
                    print(f"  {item.path}  ({item.size:,} 字节)")
        except (OSError, ValueError, KeyError, HTTPException) as error:
            failed = True
            print(f"[探针失败] {identifier or '分享链接'} {title} {error}", file=sys.stderr)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    return int(failed)


def build_parser():
    parser = argparse.ArgumentParser(description="TF 卡游戏更新器：EmuGIF ROM、Pegasus 游戏列表与 ScreenScraper 媒体")
    parser.add_argument("--catalog", type=Path, default=CATALOG, help="清单路径")
    parser.add_argument("--config", type=Path, default=CONFIG, help="本地配置文件（默认 tf_updater.json）")
    commands = parser.add_subparsers(dest="command", required=True)
    scanner = commands.add_parser("scan", help="抓取最新更新日志并保存清单")
    scanner.add_argument("--pages", type=above_zero, default=3, help="抓取页数，每页 30 条")
    probe = commands.add_parser("probe-baidu", help="递归查找百度网盘分享里的 ROM 和压缩包")
    probe.add_argument("url", nargs="?", help="百度网盘分享链接，可以带 pwd")
    probe.add_argument("--id", action="append", help="从 EmuGIF 清单按条目 ID 找百度网盘分享，可重复")
    probe.add_argument("--password", help="分享提取码，覆盖链接中的 pwd")
    probe.add_argument("--match", action="append", default=[], help="路径须包含关键词，可重复")
    probe.add_argument("--ext", action="append", help="筛选扩展名，可重复")
    probe.add_argument("--max-requests", type=above_zero, default=100, help="每个分享的目录请求上限")
    probe.add_argument("--json", action="store_true", help="输出 JSON 格式的候选文件")
    baidu = commands.add_parser("download-baidu", help="用 aria2 下载「我的网盘」中已授权的文件")
    file = baidu.add_mutually_exclusive_group(required=True)
    file.add_argument("--path", help="「我的网盘」中以 / 开头的准确文件路径")
    file.add_argument("--fs-id", type=above_zero, help="百度网盘开放 API 返回的文件 ID")
    baidu.add_argument("--out-dir", type=Path, required=True, help="本地下载目录")
    baidu.add_argument("--aria2", default="aria2c", help="aria2c 可执行文件路径，默认从 PATH 查找")
    syncer = commands.add_parser("sync", help="查看同步清单或下载直链 ROM")
    syncer.add_argument("--apply", action="store_true", help="下载并写入 TF 卡")
    syncer.add_argument("--platform", action="append", help="按站点平台代码筛选，可重复")
    syncer.add_argument("--id", action="append", help="按条目 ID 筛选，可重复")
    importer = commands.add_parser("import", help="把已下载的 ROM 或 ZIP 导入 TF 卡")
    importer.add_argument("id", help="站点条目 ID")
    importer.add_argument("file", type=Path)
    importer.add_argument("--unverified", action="store_true", help="手动确认并导入未校验的裸 ROM")
    directory_importer = commands.add_parser("import-dir", help="按校验值批量识别下载目录中的 ROM")
    directory_importer.add_argument("directory", type=Path, help="已下载 ROM 或 ZIP 所在目录")
    directory_importer.add_argument("--apply", action="store_true", help="写入匹配的 ROM 到 TF 卡")
    directory_importer.add_argument("--platform", action="append", help="按站点平台代码筛选，可重复")
    updater = commands.add_parser("update-json", help="按 jsondb 的游戏名和路径更新单个 ROM")
    updater.add_argument("json_file", type=Path, help="sfc、ps1、ps2 或具体的 JSON 文件路径")
    updater.add_argument("game", help="JSON 里准确的游戏名或条目 ID")
    updater.add_argument("file", type=Path, help="已下载的裸 ROM 或 ZIP")
    updater.add_argument("--rom-path", help="多盘游戏时选择 JSON 中的一个相对路径")
    updater.add_argument("--apply", action="store_true", help="直接写入 JSON 指定的 ROM 路径")
    verification = updater.add_mutually_exclusive_group(required=True)
    verification.add_argument("--emugif-id", help="按 EmuGIF 清单中的条目校验 ROM")
    verification.add_argument("--unverified", action="store_true", help="确认该来源文件无需比对站点校验值")
    for command in (syncer, importer, directory_importer, updater):
        add_rom_options(command)
    return parser, commands


def add_rom_options(command):
    command.add_argument("--roms-root", type=Path, help="覆盖配置文件中的 TF 卡 ROM 根目录")
    command.add_argument("--folder", type=platform_folder, action="append", default=[], help="机种目录映射")
    command.add_argument("--max-mib", type=above_zero, default=2048, help="单次下载或导入的大小上限 MiB")


def run(args):
    try:
        if args.command == "scan":
            scan(args)
            return 0
        if args.command == "probe-baidu":
            return probe_baidu(args)
        if args.command == "download-baidu":
            download_baidu(args)
            return 0
        configure_paths(args)
        if args.command == "update-json":
            update_json(args)
            return 0
        games = load_catalog(args.catalog)
        if args.command == "import":
            game = next((game for game in games if game["id"] == args.id), None)
            if game is None:
                raise ValueError(f"清单中找不到条目 {args.id}")
            import_rom(args, game)
            return 0
        if args.command == "import-dir":
            eligible = [game for game in games if not args.platform or game["consoleType"] in args.platform]
            return import_directory(args, eligible)
        selected = [
            game for game in games
            if (not args.id or game["id"] in args.id)
            and (not args.platform or game["consoleType"] in args.platform)
        ]
        if not selected:
            print("清单中没有符合筛选条件的游戏")
        return sync(args, selected)
    except (OSError, ValueError, RuntimeError, KeyError, HTTPException, zipfile.BadZipFile, zlib.error) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 1


def main():
    parser, _ = build_parser()
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
