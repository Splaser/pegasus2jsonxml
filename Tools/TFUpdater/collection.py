import io
import re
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
            "file": paths[0], "roms": paths, "assets": {}}
    if original := entry.get("orgTitle"):
        game["x_scrapername"] = " ".join(original.split())
    return game


def read_details(path):
    details = rom_sync.read_settings(path)
    fields = {"game", "description", "developer", "publisher", "release", "sort_by", "x_scrapername"}
    for identifier, record in details.items():
        if not isinstance(record, dict) or any(
            key not in fields or not isinstance(value, str) or not value.strip()
            or (key != "description" and value != value.splitlines()[0])
            for key, value in record.items()
        ):
            raise ValueError(f"{path} 中的 {identifier} 含有不支持的字段或值")
    return details


def new_playlist(folder, entry, paths):
    name = re.sub(r'[^\w.-]+', "_", entry.get("orgTitle") or entry["title"]).strip("._")[:80]
    playlist = folder / f'{name or "discs"} [emugif-{entry["id"]}].m3u'
    content = "".join(f"{path}\n" for path in paths).encode("utf-8")
    if playlist.is_symlink():
        raise ValueError(f"多盘列表是符号链接：{playlist}")
    if playlist.exists():
        if playlist.read_bytes() != content:
            raise ValueError(f"多盘列表已存在且盘序不同：{playlist}")
    else:
        write_metadata_bytes(playlist, b"", content)
    return playlist.name


def register_roms(folder, installs, jsondb_root, backup_root, *, details=None):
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

    playlists = []
    for entry, targets in installs:
        paths = [target.relative_to(folder).as_posix() for target in targets]
        owners = [card_index.get(path_key(path)) or db_index.get(path_key(path)) for path in paths]
        uses_playlist = len(paths) > 1 and entry["consoleType"] in {"dc", "ss"}
        if uses_playlist and any(owners) and any(owner is not owners[0] for owner in owners):
            raise ValueError(f"光盘已分散登记或仅部分登记，请先核对原 Pegasus 条目：{entry['title']}")
        new_paths = []
        for relative, game in zip(paths, owners):
            if game:
                register(relative, game)
            else:
                new_paths.append(relative)
        if new_paths:
            game = new_game(entry, new_paths)
            game.update((details or {}).get(entry["id"], {}))
            if any(record["game"] == game["game"] for record in (*games, *added, *(db or {}).get("games", []))):
                raise ValueError(f"游戏标题已存在且 ROM 路径不同：{game['game']}")
            if uses_playlist:
                playlist = new_playlist(folder, entry, new_paths)
                playlists.append(playlist)
                new_paths.insert(0, playlist)
                game["file"] = playlist
            register(new_paths[0], game)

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
            key = path_key(target.relative_to(folder).as_posix())
            row = rows[key]
            changed |= rom_sync.refresh_rom_hash(row, folder, target)
            lead = row.get("file") or ""
            if (lead.lower().endswith(".m3u") and (folder / lead).resolve().is_relative_to(folder)
                    and (folder / lead).is_file() and lead in row.get("roms", [])):
                playlists.append(lead)
    for playlist in set(playlists):
        changed |= rom_sync.refresh_rom_hash(rows[path_key(playlist)], folder, folder / playlist)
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


def update_asset_lines(raw, updates):
    """Upsert only asset properties in the selected game blocks."""
    newline = b"\r\n" if b"\r\n" in raw else b"\n"
    blocks = re.split(rb"(?im)(?=^game:[ \t])", raw)
    seen = set()
    for index, block in enumerate(blocks[1:], 1):
        title = block.splitlines()[0].partition(b":")[2].strip().decode("utf-8")
        if not (assets := updates.get(title)):
            continue
        if title in seen:
            raise ValueError(f"Pegasus 中有多个同名条目：{title}")
        seen.add(title)
        ending = block[len(block.rstrip(b"\r\n")):]
        block = block.rstrip(b"\r\n")
        for kind, path in assets.items():
            key = f"assets.{kind}:".encode()
            line = key + b" " + path.encode("utf-8")
            pattern = rb"(?im)^" + re.escape(key) + rb"[^\r\n]*"
            if re.search(pattern, block):
                block = re.sub(pattern, lambda _: line, block)
            else:
                block += newline + line
        blocks[index] = block + ending
    return b"".join(blocks)


def write_metadata_bytes(path, original, updated):
    if updated == original:
        return
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".tf-pegasus-") as temporary:
        staged = Path(temporary) / path.name
        staged.write_bytes(updated)
        if (path.read_bytes() if path.exists() else b"") != original:
            raise ValueError(f"Pegasus 清单在更新期间被其他程序修改：{path}")
        staged.replace(path)


def sync_resource(folder, source_folder, selected):
    if not source_folder.is_dir():
        source_folder.mkdir(parents=True)
    path = metadata_path(source_folder)
    original = path.read_bytes() if path.is_file() else b""
    if not original:
        write_metadata_bytes(path, original, metadata_path(folder).read_bytes())
        print(f"[Resource 已同步] {path}")
        return
    _, games = read_collection(source_folder)
    existing = {game["game"]: game for game in games}
    output = io.StringIO()
    for game in selected:
        title = game["game"]
        if title in existing:
            if existing[title]["roms"] != game["roms"]:
                raise ValueError(f"Resource 同名条目的 ROM 路径不同：{title}")
        else:
            write_pegasus_game(output, game)
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    updated = original
    if output.getvalue():
        updated += newline * 2 + output.getvalue().encode("utf-8").replace(b"\n", newline)
    updated = update_asset_lines(updated, {game["game"]: game.get("assets", {}) for game in selected})
    write_metadata_bytes(path, original, updated)
    print(f"[Resource 已同步] {path}")
