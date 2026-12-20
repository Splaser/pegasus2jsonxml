"""Check the parts of Pegasus launch and asset resolution observable on a mounted card."""

import re
import shlex
from pathlib import PureWindowsPath

from Tools.metadata_scanner import infer_default_media_base
from Tools.rom_scanner import RomHasher
from . import collection


FILE_VARIABLE = re.compile(r"\{file\.[a-z]+\}")
FILE_ARGUMENTS = {"{file.path}", "{file.uri}", "{file.documenturi}"}
MEDIA_NAMES = {
    "box_front": ("boxfront.png", "boxFront.png", "boxfront.jpg", "boxFront.jpg", "box_front.png", "box_front.jpg"),
    "logo": ("logo.png", "logo.jpg", "wheel.png", "wheel.jpg"),
}


def card_path(root, relative, *, parent=None):
    path = PureWindowsPath(relative)
    if not path.parts or path.anchor or ".." in path.parts or any(":" in part for part in path.parts):
        raise ValueError(f"路径不在机种目录内：{relative}")
    current = parent or root
    for part in path.parts:
        matches = [child for child in current.iterdir() if child.name == part]
        if not matches:
            raise ValueError(f"文件缺失或大小写不符：{relative}")
        current, = matches
        if current.is_symlink() or not current.resolve().is_relative_to(root):
            raise ValueError(f"路径指向机种目录之外：{relative}")
    if not current.is_file() or not current.stat().st_size:
        raise ValueError(f"路径不是非空文件：{relative}")
    return current


def validate_playlist(root, playlist, paths):
    files = [card_path(root, line.strip(), parent=playlist.parent)
             for line in playlist.read_text(encoding="utf-8-sig").splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    if not files or len(files) != len(set(files)) or any(p.suffix.lower() == ".m3u" for p in files):
        raise ValueError(f"M3U 为空、重复引用或包含嵌套列表：{playlist.name}")
    if paths and files != paths:
        raise ValueError(f"M3U 盘序与 Pegasus 清单不一致：{playlist.name}")
    return files


def media_paths(root, game, require_media):
    assets = dict(game.get("assets") or {})
    base = infer_default_media_base(game)
    if require_media and base:
        for key, names in MEDIA_NAMES.items():
            if key not in assets:
                for name in names:
                    relative = f"media/{base}/{name}"
                    try:
                        card_path(root, relative)
                    except ValueError:
                        continue
                    assets[key] = relative
                    break
    if require_media:
        missing = MEDIA_NAMES.keys() - assets.keys()
        if missing:
            raise ValueError(f"缺少媒体：{', '.join(sorted(missing))}")
    for path in assets.values():
        card_path(root, path)


def validate_game(root, header, game, *, require_media=False, db_row=None, fingerprints=False):
    paths = [card_path(root, relative) for relative in game.get("roms") or [game["file"]]]
    if len(paths) != len(set(paths)):
        raise ValueError("Pegasus 清单重复引用了同一个文件")
    launch = game.get("launch_block") or header.get("launch_block") or ""
    # Pegasus expands each supported placeholder in the launch arguments.
    arguments = shlex.split(launch.replace("\\\n", " "))
    if not arguments or not FILE_ARGUMENTS.intersection(FILE_VARIABLE.findall(" ".join(arguments[1:]))):
        raise ValueError("启动命令缺少 Pegasus ROM 路径或 URI 参数")
    if arguments[:2] == ["am", "start"]:
        for flag in ("-n", "--component"):
            if flag in arguments:
                index = arguments.index(flag) + 1
                if index == len(arguments) or "/" not in arguments[index]:
                    raise ValueError("Android 启动命令的 Activity 格式无效")
    playlists = [p for p in paths if p.suffix.lower() == ".m3u"]
    files = paths
    if playlists:
        if playlists != paths[:1]:
            raise ValueError("M3U 应为唯一的列表并放在第一项")
        files = [playlists[0], *validate_playlist(root, playlists[0], paths[1:])]
    media_paths(root, game, require_media)
    if db_row is not None and db_row.get("roms") != game.get("roms"):
        raise ValueError("JSONDB 与 Pegasus ROM 清单不一致")
    manifest = {}
    if db_row is not None or fingerprints:
        records = {collection.path_key(r["rom_rel"]): r for r in (db_row or {}).get("rom_hashes", [])}
        hasher = RomHasher()
        for path in files if fingerprints else paths:
            relative = path.relative_to(root).as_posix()
            record = records.get(collection.path_key(relative))
            size, digest, _ = hasher.hash_rom(path)
            if db_row is not None and (path in paths or record is not None) and (
                record is None or record.get("sha256_full") != digest or record.get("size") != size
            ):
                raise ValueError(f"JSONDB ROM 哈希与回读内容不一致：{path.name}")
            manifest[relative] = (size, digest)
    return paths[0].relative_to(root).as_posix(), manifest


def verify_collection(folder, *, names=(), require_media=False, db=None, fingerprints=False):
    root = folder.resolve()
    header, games = collection.read_collection(root)
    if not games:
        raise ValueError(f"找不到 Pegasus 游戏条目：{folder}")
    selected = [g for g in games if not names or g["game"] in names]
    titles = {g["game"] for g in selected}
    missing = set(names) - titles
    if missing:
        raise ValueError(f"Pegasus 中找不到：{', '.join(sorted(missing))}")
    if names and len(titles) != len(selected):
        raise ValueError("选择的 Pegasus 游戏标题有重复")
    owners = {}
    for game in games:
        for key in collection.rom_keys(game):
            owners[key] = owners.get(key, 0) + 1
    db_games = db["games"] if db is not None else []
    manifests = {}
    for game in selected:
        if any(owners[key] > 1 for key in collection.rom_keys(game)):
            raise ValueError(f"多个 Pegasus 条目引用同一个 ROM：{game['game']}")
        matching = [row for row in db_games if row.get("file") == game.get("file")]
        if db is not None and len(matching) != 1:
            raise ValueError(f"JSONDB 中没有唯一对应的条目：{game['game']}")
        path, manifest = validate_game(root, header, game, require_media=require_media,
                                       db_row=matching[0] if matching else None, fingerprints=fingerprints)
        print(f"[Pegasus 校验通过] {game['game']} → {path}")
        manifests[game["game"]] = manifest
    return manifests
