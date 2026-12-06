import io
import tempfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from Tools.export_to_json import build_game_json, export_platform_to_json
from Tools.metadata_scanner import parse_pegasus_metadata
from Tools.metadata_writer import dump_pegasus_metadata, write_pegasus_game
from Utils.helpers import slugify

from .emugif import rom_sync


def rom_keys(game):
    paths = [game.get("file"), *(game.get("roms") or []), *(game.get("files") or [])]
    return {path_key(path) for path in paths if isinstance(path, str) and path}


def path_key(path):
    return path.replace("\\", "/").removeprefix("./").casefold()


def metadata_path(folder):
    path = folder / "metadata.pegasus.txt"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Pegasus 清单路径不是普通文件：{path}")
    return path


def read_collection(folder):
    path = metadata_path(folder)
    return parse_pegasus_metadata(str(path), infer_assets=False) if path.is_file() else ({}, [])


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


def collection_db(root, folder, platform):
    actual = root / f"{slugify(folder.name)}.json"
    default = root / f"{slugify(rom_sync.PLATFORMS[platform][0])}.json"
    return default if not actual.exists() and default.is_file() else actual


def new_game(entry, relative_path):
    game = {"game": " ".join(rom_sync.release_label(entry).split()),
            "file": relative_path, "roms": [relative_path]}
    if original := entry.get("orgTitle"):
        game["x_scrapername"] = " ".join(original.split())
    return game


def register_roms(folder, installs, jsondb_root, backup_root):
    """Append new filenames to Pegasus while leaving existing game blocks byte-for-byte intact."""
    path = metadata_path(folder)
    db_path = collection_db(jsondb_root, folder, installs[0][0]["consoleType"])
    if db_path.is_symlink() or (db_path.exists() and not db_path.is_file()):
        raise ValueError(f"JSONDB 路径不是普通文件：{db_path}")
    db = rom_sync.read_settings(db_path) if db_path.is_file() else None
    raw = path.read_bytes() if path.is_file() else b""
    header, games = read_collection(folder)
    card_index = {key: game for game in games for key in rom_keys(game)}
    db_index = {key: game for game in (db or {}).get("games", []) for key in rom_keys(game)}
    added = []
    to_save = []
    for entry, target in installs:
        relative = target.relative_to(folder).as_posix()
        key = path_key(relative)
        game = card_index.get(key) or db_index.get(key) or new_game(entry, relative)
        if key not in card_index:
            # Older JSONDBs can use file/files instead of roms.
            if not game.get("roms"):
                game = {**game, "roms": game.get("files") or [relative]}
            added.append(game)
            card_index.update(dict.fromkeys(rom_keys(game), game))
        if key not in db_index:
            to_save.append(game)
            db_index.update(dict.fromkeys(rom_keys(game), game))

    if added:
        with tempfile.TemporaryDirectory(dir=folder, prefix=".tf-pegasus-") as temporary:
            staged = Path(temporary) / path.name
            if raw.removeprefix(b"\xef\xbb\xbf").strip():
                backup_dir = backup_root / folder.name
                backup_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                backup = backup_dir / f"metadata.pegasus.{stamp}_{uuid4().hex[:8]}.bak.txt"
                backup.write_bytes(raw)
                output = io.StringIO()
                for game in added:
                    write_pegasus_game(output, game)
                newline = b"\r\n" if b"\r\n" in raw else b"\n"
                block = output.getvalue().encode("utf-8").replace(b"\n", newline)
                staged.write_bytes(raw + newline * 2 + block)
            else:
                template = db or {}
                header = {**template, "collection": template.get("collection") or folder.name}
                dump_pegasus_metadata(str(staged), header, added)
                if not header.get("launch_block"):
                    print(f"[请检查启动配置] {folder.name} 没有现成的 Pegasus launch 命令")
            if (path.read_bytes() if path.is_file() else b"") != raw:
                raise ValueError(f"Pegasus 清单在更新期间被其他程序修改：{path}")
            staged.replace(path)
        print(f"[Pegasus 新增 {len(added)} 项] {path}")

    if db is None:
        jsondb_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=jsondb_root) as temporary:
            staged = export_platform_to_json(db_path.stem, folder.name, str(path), out_root=temporary)
            Path(staged).replace(db_path)
        print(f"[已建立 JSONDB] {db_path}")
    elif to_save:
        for game in to_save:
            row = build_game_json(game, header, db.get("platform") or folder.name, media_dirs={})
            row.pop("rom_hashes", None)
            db.setdefault("games", []).append(row)
        rom_sync.save_catalog(db_path, db)
        print(f"[JSONDB 新增 {len(to_save)} 项] {db_path}")
    return db_path, card_index


def media_location(folder, rom, game):
    primary = (game.get("file") or next(iter(game.get("roms") or []), None)) if game else None
    stem = Path((primary or rom.relative_to(folder).as_posix()).replace("\\", "/")).stem
    if not stem or stem in {".", ".."} or ":" in stem:
        raise ValueError(f"无效的媒体目录名：{stem}")
    directory = folder / "media" / stem
    if not directory.resolve().is_relative_to(folder.resolve()):
        raise ValueError(f"媒体目录指向机种目录之外：{directory}")
    return directory
