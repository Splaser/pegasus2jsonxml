import io
import tempfile
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from Tools.export_to_json import build_game_json, export_platform_to_json
from Tools.metadata_scanner import infer_default_media_base, parse_pegasus_metadata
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


def collection_db(root, folder, platform):
    actual = root / f"{slugify(folder.name)}.json"
    default = root / f"{slugify(rom_sync.PLATFORMS[platform][0])}.json"
    return default if not actual.exists() and default.is_file() else actual


def new_game(entry, paths):
    game = {"game": " ".join(rom_sync.release_label(entry).split()),
            "file": paths[0], "roms": paths}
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
    def register(relative, game):
        key = path_key(relative)
        if key not in card_index:
            # Older JSONDBs can use file/files instead of roms.
            if not game.get("roms"):
                game = {**game, "roms": game.get("files") or [relative]}
            added.append(game)
            card_index.update(dict.fromkeys(rom_keys(game), game))
        if key not in db_index:
            to_save.append(game)
            db_index.update(dict.fromkeys(rom_keys(game), game))

    for entry, targets in installs:
        new_paths = []
        for target in targets:
            relative = target.relative_to(folder).as_posix()
            key = path_key(relative)
            game = card_index.get(key) or db_index.get(key)
            if game:
                register(relative, game)
            else:
                new_paths.append(relative)
        if new_paths:
            register(new_paths[0], new_game(entry, new_paths))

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
        with tempfile.TemporaryDirectory(dir=jsondb_root) as temporary:
            staged = export_platform_to_json(db_path.stem, folder.name, str(path), out_root=temporary)
            db = rom_sync.read_settings(Path(staged))
        created = True
    else:
        created = False
        for game in to_save:
            row = build_game_json(game, header, db.get("platform") or folder.name, media_dirs={})
            db.setdefault("games", []).append(row)

    rows = {key: game for game in db["games"] for key in rom_keys(game)}
    changed = created or bool(to_save)
    for _, targets in installs:
        for target in targets:
            row = rows[path_key(target.relative_to(folder).as_posix())]
            changed |= rom_sync.refresh_rom_hash(row, folder, target)
    if changed:
        rom_sync.save_catalog(db_path, db)
    if created:
        print(f"[已建立 JSONDB] {db_path}")
    elif to_save:
        print(f"[JSONDB 新增 {len(to_save)} 项] {db_path}")
    return db_path, card_index


def media_location(folder, rom, game):
    name = infer_default_media_base(game or {}) or rom.stem
    if not name or name in {".", ".."} or ":" in name:
        raise ValueError(f"无效的媒体目录名：{name}")
    directory = folder / "media" / name
    if not directory.resolve().is_relative_to(folder.resolve()):
        raise ValueError(f"媒体目录指向机种目录之外：{directory}")
    return directory
