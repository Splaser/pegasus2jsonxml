#!/usr/bin/env python3
import os
import sys
import zipfile
import zlib
from collections import defaultdict
from contextlib import nullcontext
from copy import copy
from http.client import HTTPException
from pathlib import Path, PureWindowsPath

from Tools.TFUpdater import collection, folder_update, nas_backup, pegasus_verify
from Tools.TFUpdater.emugif import rom_sync


WORK_ERRORS = (OSError, ValueError, RuntimeError, KeyError, HTTPException, zipfile.BadZipFile, zlib.error)


def settings_for(args):
    path = args.config
    if not path.is_file() and path != rom_sync.CONFIG:
        raise ValueError(f"找不到配置文件：{path}")
    return rom_sync.read_settings(path) if path.is_file() else {}


def setting_path(args, settings, key, default):
    return rom_sync.configured_directory(settings, args.config, key) if key in settings else default


def rom_root(args, settings):
    return args.roms_root or setting_path(args, settings, "roms_root", Path(r"F:\roms"))


def open_scraper(args, settings):
    try:
        from Tools.TFUpdater.scraper.service import Scraper
        from Tools.TFUpdater.scraper.screenscraper import CREDENTIALS
    except ModuleNotFoundError as error:
        if error.name not in {"requests", "urllib3"}:
            raise
        raise ValueError("刮削需先安装 requests：py -3 -m pip install requests") from None

    config = dict(settings)
    if "screenscraper_config" in settings:
        credentials_path = rom_sync.configured_directory(settings, args.config, "screenscraper_config")
        config.update(rom_sync.read_settings(credentials_path))
    keys = {name: os.environ.get(name, config.get(name)) for name in CREDENTIALS.values()}
    systems = settings.get("screenscraper_systems", {})
    if not isinstance(systems, dict) or any(not rom_sync.positive_int(value) for value in systems.values()):
        raise ValueError("screenscraper_systems 应为平台代码与正整数 ID 的映射")
    games = settings.get("screenscraper_games", {})
    if not isinstance(games, dict) or any(
        not isinstance(game, dict) or ("id" in game and not rom_sync.positive_int(game["id"]))
        or ("search" in game and not isinstance(game["search"], str)) for game in games.values()
    ):
        raise ValueError("screenscraper_games 应为 EmuGIF 条目 ID 与刮削 ID 或搜索名的映射")
    return Scraper(keys, systems)


def media_job(scraper, platform, folder, target, game, *, search=None, game_id=None, row=None):
    directory = collection.media_location(folder, target, game)
    print(f"[媒体{'目标' if scraper else '预览'}] {directory}")
    if scraper:
        from Tools.TFUpdater.scraper.service import existing_media, rom_search_name

        stored = (row or {}).get("assets") or {}
        present = {}
        for configured in (stored, (game or {}).get("assets") or {}):
            for key, value in configured.items():
                relative = PureWindowsPath(value)
                if not relative.anchor and ".." not in relative.parts:
                    path = folder.joinpath(*relative.parts)
                    if path.resolve().is_relative_to(folder) and path.is_file() and path.stat().st_size:
                        present[key] = value
        try:
            scraper.scrape(platform, directory, search=search or rom_search_name(target.name), game_id=game_id,
                           protected=present)
        finally:
            if row is not None:
                found = {key: path.relative_to(folder).as_posix() for key, path in existing_media(directory).items()}
                if found or present:
                    row["assets"] = {**stored, **found, **present}
    return directory


def screen_selection(settings, identifier, default_search):
    lookup = settings.get("screenscraper_games", {}).get(identifier, {})
    return lookup.get("search") or default_search, lookup.get("id")


def scrape_installed(settings, scraper, folder, installs, db_path, card_games):
    db = rom_sync.read_settings(db_path)
    db_games = {key: game for game in db["games"] for key in collection.rom_keys(game)}
    changed = failed = False
    asset_updates = {}
    for entry, targets in installs:
        target = targets[0]
        key = collection.path_key(target.relative_to(folder).as_posix())
        game = card_games[key]
        title = game.get("x_scrapername") or entry.get("orgTitle") or entry["title"]
        search, game_id = screen_selection(settings, entry["id"], title)
        row = db_games.get(key)
        before = (row or {}).get("assets")
        try:
            media_job(scraper, entry["consoleType"], folder, target, game, search=search, game_id=game_id, row=row)
        except WORK_ERRORS as error:
            failed = True
            print(f"[刮削待重试] {target.name} → {error}", file=sys.stderr)
        changed |= before != (row or {}).get("assets")
        for kind, relative in (row or {}).get("assets", {}).items():
            try:
                pegasus_verify.card_path(folder, relative)
            except (OSError, ValueError):
                continue
            asset_updates.setdefault(game["game"], {})[kind] = relative
    if changed:
        rom_sync.save_catalog(db_path, db)
    path = collection.metadata_path(folder)
    original = path.read_bytes()
    collection.write_metadata_bytes(path, original, collection.update_asset_lines(original, asset_updates))
    return failed


def update_card(args, settings, scraper):
    if args.refresh:
        rom_sync.scan(args)
    games = [game for game in rom_sync.load_catalog(args.catalog)
             if (not args.id or game["id"] in args.id)
             and (not args.platform or game["consoleType"] in args.platform)]
    if args.file is not None and (len(games) != 1 or len(args.id or []) != 1):
        raise ValueError("--from-file 需要指定一个能在清单中找到的 --id")
    if not games:
        print("清单中没有符合筛选条件的游戏")
        return int(bool(args.id))

    args.roms_root = rom_root(args, settings)
    if args.apply and not args.roms_root.is_dir():
        raise ValueError(f"找不到 ROM 根目录：{args.roms_root}")
    jsondb = setting_path(args, settings, "jsondb_dir", rom_sync.PROJECT_ROOT / "jsondb")
    backup = setting_path(args, settings, "backup_dir", rom_sync.PROJECT_ROOT / "TF_Metadata_Backup")
    resource = setting_path(args, settings, "resource_dir", rom_sync.PROJECT_ROOT / "Resource")
    details = collection.read_details(args.details) if args.details else {}
    installed = defaultdict(dict)

    def remember(entry, folder, targets):
        installed[folder].setdefault(targets, entry)

    with card_lock_if_apply(args):
        if args.file is not None:
            rom_sync.import_rom(args, games[0], on_installed=remember)
            result = 0
        elif args.directory is not None:
            result = rom_sync.import_directory(args, games, on_installed=remember)
        else:
            result = rom_sync.sync(args, games, on_installed=remember)
        if args.apply and args.id:
            completed = {entry["id"] for matches in installed.values() for entry in matches.values()}
            if missing := set(args.id) - completed:
                print(f"[尚未导入] EmuGIF 条目：{', '.join(sorted(missing))}", file=sys.stderr)
                result = 1
        if installed:
            jsondb.mkdir(parents=True, exist_ok=True)
            with rom_sync.update_lock(jsondb, rom_sync.JSONDB_LOCK):
                for folder, matches in installed.items():
                    installs = [(entry, targets) for targets, entry in matches.items()]
                    try:
                        db_path, card_games = collection.register_roms(folder, installs, jsondb, backup, details=details)
                        media_failed = scraper and scrape_installed(settings, scraper, folder, installs, db_path, card_games)
                        if media_failed:
                            result = 1
                        selected = {card_games[collection.path_key(target.relative_to(folder).as_posix())]["game"]
                                    for _, targets in installs for target in targets}
                        platform = installs[0][0]["consoleType"]
                        backup_enabled = nas_backup.configured(args, settings)
                        if args.verify or backup_enabled:
                            manifests = pegasus_verify.verify_collection(folder, names=selected, require_media=args.scrape,
                                                                         db=rom_sync.read_settings(db_path),
                                                                         fingerprints=backup_enabled)
                        if args.sync_resource:
                            _, records = collection.read_collection(folder)
                            collection.sync_resource(folder, resource / folder.name,
                                                     [game for game in records if game["game"] in selected])
                        if backup_enabled and not media_failed:
                            nas = nas_backup.destination(args, settings, folder, platform)
                            nas_backup.sync(folder, nas, manifests)
                    except WORK_ERRORS as error:
                        print(f"[更新待重试] {folder} → {error}", file=sys.stderr)
                        result = 1
    return result


def verify_card(args, settings):
    args.roms_root = rom_root(args, settings)
    folder = rom_sync.destination_dir(args, {"consoleType": args.platform})
    db = None
    if args.check_jsondb:
        jsondb = setting_path(args, settings, "jsondb_dir", rom_sync.PROJECT_ROOT / "jsondb")
        db = rom_sync.read_settings(collection.collection_db(jsondb, folder, args.platform))
    pegasus_verify.verify_collection(folder, names=args.game, require_media=args.require_media, db=db)
    return 0


def backup_card(args, settings):
    args.roms_root = rom_root(args, settings)
    folder = rom_sync.destination_dir(args, {"consoleType": args.platform})
    nas = nas_backup.destination(args, settings, folder, args.platform)
    if nas is None:
        raise ValueError("请设置 nas_root 或传入 --nas-root")
    jsondb = setting_path(args, settings, "jsondb_dir", rom_sync.PROJECT_ROOT / "jsondb")
    db_path = collection.collection_db(jsondb, folder, args.platform)
    with card_lock_if_apply(args):
        manifests = pegasus_verify.verify_collection(folder, names=args.game, db=rom_sync.read_settings(db_path),
                                                     fingerprints=True)
        nas_backup.sync(folder, nas, manifests, apply=args.apply)
    return 0


def backup_updated_game(args, settings, folder, platform, title, db):
    if nas := nas_backup.destination(args, settings, folder, platform):
        manifests = pegasus_verify.verify_collection(folder, names=[title], db=db, fingerprints=True)
        nas_backup.sync(folder, nas, manifests)


def card_lock_if_apply(args):
    if not args.apply:
        return nullcontext()
    if not args.roms_root.is_dir():
        raise ValueError(f"找不到 ROM 根目录：{args.roms_root}")
    return rom_sync.update_lock(args.roms_root)


def scrape_to_jsondb(scraper, platform, folder, target, game, db_path, *, search=None, game_id=None):
    if scraper is None or not db_path.is_file():
        media_job(scraper, platform, folder, target, game, search=search, game_id=game_id)
        return
    db_path = db_path.resolve()
    with rom_sync.update_lock(db_path.parent, rom_sync.JSONDB_LOCK):
        db = rom_sync.read_settings(db_path)
        key = collection.path_key(target.relative_to(folder).as_posix())
        row = next((item for item in db["games"] if key in collection.rom_keys(item)), None)
        before = (row or {}).get("assets")
        try:
            lookup = game or row or {}
            media_job(scraper, platform, folder, target, lookup, row=row,
                      search=search or lookup.get("x_scrapername"), game_id=game_id)
        finally:
            if before != (row or {}).get("assets"):
                rom_sync.save_catalog(db_path, db)


def scrape_rom(args, settings, scraper):
    platform = args.platform
    folder = rom_sync.destination_dir(args, {"consoleType": platform})
    relative = PureWindowsPath(args.rom_path)
    if relative.anchor or not relative.parts or ".." in relative.parts:
        raise ValueError("ROM 路径应相对于机种目录")
    target = folder.joinpath(*relative.parts)
    resolved = target.resolve()
    if not target.is_file() or not resolved.is_relative_to(folder):
        raise ValueError(f"找不到机种目录中的 ROM：{target}")
    rom_sync.reject_hack_rom_path(folder, target, resolved)
    key = collection.path_key(target.relative_to(folder).as_posix())
    _, games = collection.read_collection(folder)
    game = next((game for game in games if key in collection.rom_keys(game)), {})
    jsondb = setting_path(args, settings, "jsondb_dir", rom_sync.PROJECT_ROOT / "jsondb")
    db_path = collection.collection_db(jsondb, folder, platform)
    scrape_to_jsondb(scraper, platform, folder, target, game, db_path,
                     search=args.search or game.get("x_scrapername"), game_id=args.screen_id)
    return 0


def replace_and_scrape(args, settings, scraper):
    rom_sync.configure_paths(args)
    platform, game, target = rom_sync.json_target(args)
    folder = rom_sync.destination_dir(args, {"consoleType": platform})
    with card_lock_if_apply(args):
        conversion = nullcontext((args.file, False))
        if args.chdman is not None:
            from Tools.TFUpdater.chd import prepare_dvd_update

            conversion = prepare_dvd_update(args, platform, target)
        with conversion as (replacement, verified_iso):
            if replacement is not None:
                prepared = copy(args)
                prepared.file = replacement
                # ISO-only catalog hashes have already been checked against the source disc.
                prepared.unverified = args.unverified or verified_iso
                rom_sync.update_json(prepared)
            elif args.apply:
                rom_sync.apply_rom_update(args, target)
        if args.apply and nas_backup.configured(args, settings):
            backup_updated_game(args, settings, folder, platform, game["game"], rom_sync.read_settings(args.json_file))
        if not args.scrape:
            return 0
        key = collection.path_key(target.relative_to(folder).as_posix())
        _, games = collection.read_collection(folder)
        card_game = next((item for item in games if key in collection.rom_keys(item)), {})
        media_game = {**game, "assets": card_game.get("assets")}
        search, game_id = args.search, args.screen_id
        if scraper and not (search or game_id):
            entries = rom_sync.load_catalog(args.catalog) if args.emugif_id else ()
            entry = next((item for item in entries if item["id"] == args.emugif_id), {})
            title = card_game.get("x_scrapername") or game.get("x_scrapername") or entry.get("orgTitle")
            search, game_id = screen_selection(settings, args.emugif_id, title)
        scrape_to_jsondb(scraper, platform, folder, target, media_game, args.json_file,
                         search=search, game_id=game_id)
    return 0


def add_media_selection(command):
    selection = command.add_mutually_exclusive_group()
    selection.add_argument("--search", help="ScreenScraper 对应的准确游戏名")
    selection.add_argument("--screen-id", type=rom_sync.above_zero, help="ScreenScraper 游戏 ID")


def add_nas_options(command, *, optional=True):
    root = command.add_mutually_exclusive_group()
    root.add_argument("--nas-root", type=Path, help="覆盖配置中的 NAS ROM 根目录")
    if optional:
        root.add_argument("--no-nas", action="store_true", help="此批次仅更新 TF 卡")
    else:
        command.set_defaults(no_nas=False)
    command.add_argument("--nas-folder", type=rom_sync.platform_folder, action="append", default=[],
                         help="NAS 机种目录映射，例如 ss=saturn")


def main(argv=None):
    parser, commands = rom_sync.build_parser()
    updater = commands.add_parser("update", help="下载或导入 ROM，登记 Pegasus 和 JSONDB，并可补齐媒体")
    updater.add_argument("--apply", action="store_true", help="执行更新，默认预览")
    updater.add_argument("--refresh", action="store_true", help="先刷新本地 EmuGIF 清单")
    updater.add_argument("--pages", type=rom_sync.above_zero, default=3, help="清单刷新页数")
    source = updater.add_mutually_exclusive_group()
    source.add_argument("--from-dir", dest="directory", type=Path, help="从本地下载目录识别 ROM 或 ZIP")
    source.add_argument("--from-file", dest="file", type=Path, help="按单个 --id 导入指定 ROM 或 ZIP")
    updater.add_argument("--unverified", action="store_true", help="手动确认 --from-file 指定的裸 ROM")
    updater.add_argument("--platform", action="append", choices=rom_sync.PLATFORMS, help="机种代码，可重复")
    updater.add_argument("--id", action="append", help="EmuGIF 条目 ID，可重复")
    updater.add_argument("--scrape", action="store_true", help="通过 ScreenScraper 补齐媒体")
    updater.add_argument("--recursive", action="store_true", help="递归扫描 --from-dir 下的下载文件")
    updater.add_argument("--details", type=Path, help="给新条目补充说明的 JSON，按 EmuGIF ID 索引")
    updater.add_argument("--verify", action="store_true", help="写入后校验 Pegasus、ROM 和 JSONDB")
    updater.add_argument("--sync-resource", action="store_true", help="同步已处理条目到本地 Resource 平台清单")
    rom_sync.add_rom_options(updater)
    add_nas_options(updater)

    verifier = commands.add_parser("verify", help="只读校验卡上的 Pegasus ROM、启动参数和媒体")
    verifier.add_argument("platform", choices=rom_sync.PLATFORMS, help="EmuGIF 机种代码")
    verifier.add_argument("--game", action="append", default=[], help="Pegasus 中的完整标题，可重复")
    verifier.add_argument("--roms-root", type=Path, help="覆盖配置文件中的 TF 卡 ROM 根目录")
    verifier.add_argument("--folder", type=rom_sync.platform_folder, action="append", default=[], help="机种目录映射")
    verifier.add_argument("--require-media", action="store_true", help="要求封面和 Logo 存在")
    verifier.add_argument("--check-jsondb", action="store_true", help="核对 JSONDB 并计算文件的 SHA-256")

    backup = commands.add_parser("backup", help="校验卡上现有游戏并同步到 NAS")
    backup.add_argument("platform", choices=rom_sync.PLATFORMS, help="EmuGIF 机种代码")
    backup.add_argument("--game", action="append", required=True, help="Pegasus 中的完整标题，可重复")
    backup.add_argument("--roms-root", type=Path, help="覆盖配置中的 TF 卡 ROM 根目录")
    backup.add_argument("--folder", type=rom_sync.platform_folder, action="append", default=[], help="TF 卡机种目录映射")
    backup.add_argument("--apply", action="store_true", help="写入 NAS，默认预览")
    add_nas_options(backup, optional=False)

    folder = commands.add_parser("update-folder", help="预览或批量替换指定 TF 卡机种目录中已有的 ROM")
    folder.add_argument("target", type=Path, help="ROM 根目录下的机种目录名或绝对路径")
    folder.add_argument("--from-dir", dest="directory", type=Path, help="只使用该本地目录中的 ROM 或 ZIP")
    folder.add_argument("--apply", action="store_true", help="实际覆盖，默认预览")
    folder.add_argument("--refresh", action="store_true", help="先刷新该机种的 EmuGIF 清单")
    folder.add_argument("--pages", type=rom_sync.above_zero, help="限制清单刷新页数，默认读取整个机种")
    folder.add_argument("--aria2", default="aria2c", help="下载已授权百度网盘文件时使用的 aria2c")
    folder.add_argument("--chdman", type=Path, metavar="EXE", help="验证卡上重新压缩过的 CHD 以识别当前版本")
    rom_sync.add_rom_options(folder)
    add_nas_options(folder)

    scraper = commands.add_parser("scrape", help="为卡上指定 ROM 补媒体")
    scraper.add_argument("platform", choices=rom_sync.PLATFORMS, help="EmuGIF 机种代码")
    scraper.add_argument("rom_path", help="ROM 在机种目录中的相对路径")
    scraper.add_argument("--apply", action="store_true", help="实际下载媒体，默认预览")
    scraper.add_argument("--roms-root", type=Path, help="覆盖配置文件中的 TF 卡 ROM 根目录")
    scraper.add_argument("--folder", type=rom_sync.platform_folder, action="append", default=[], help="机种目录映射")
    add_media_selection(scraper)

    replacement = commands.choices["update-json"]
    replacement.add_argument("--scrape", action="store_true", help="换版后通过 ScreenScraper 补媒体")
    replacement.add_argument("--chdman", type=Path, metavar="EXE", help="将 PS2 DVD ISO 转成 CHD 再换版")
    add_media_selection(replacement)
    add_nas_options(replacement)

    args = parser.parse_args(argv)
    if args.command == "update" and args.unverified and args.file is None:
        parser.error("--unverified 只能与 --from-file 一起使用")
    if args.command == "update" and args.recursive and args.directory is None:
        parser.error("--recursive 只能与 --from-dir 一起使用")
    if args.command == "update-json" and (args.search or args.screen_id) and not args.scrape:
        parser.error("--search 和 --screen-id 需搭配 --scrape 使用")
    client = None
    try:
        settings = settings_for(args)
        if args.command == "scrape" or getattr(args, "scrape", False):
            if args.apply:
                client = open_scraper(args, settings)
        if args.command == "update":
            return update_card(args, settings, client)
        if args.command == "verify":
            return verify_card(args, settings)
        if args.command == "backup":
            return backup_card(args, settings)
        if args.command == "update-folder":
            db_root = setting_path(args, settings, "jsondb_dir", rom_sync.PROJECT_ROOT / "jsondb")
            callback = None
            if args.apply and nas_backup.configured(args, settings):
                def callback(folder, platform, game, db):
                    backup_updated_game(args, settings, folder, platform, game["game"], db)
            return folder_update.update_folder(args, settings, rom_root(args, settings), db_root, on_updated=callback)
        if args.command == "scrape":
            args.roms_root = rom_root(args, settings)
            with card_lock_if_apply(args):
                return scrape_rom(args, settings, client)
        if args.command == "update-json":
            return replace_and_scrape(args, settings, client)
        return rom_sync.run(args)
    except WORK_ERRORS as error:
        print(f"错误：{error}", file=sys.stderr)
        return 1
    finally:
        if client is not None:
            client.close()


if __name__ == "__main__":
    sys.exit(main())
