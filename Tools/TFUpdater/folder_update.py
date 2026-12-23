import re
import sys
import tempfile
import zipfile
import zlib
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

from . import collection
from .emugif import rom_sync
from .emugif.baidu_download import download_baidu


FILE_ERRORS = (OSError, ValueError, KeyError, RuntimeError, HTTPException, zipfile.BadZipFile, zlib.error)
HACK_TITLE = re.compile(r"\bhack\b|改版|魔改", re.IGNORECASE)


@dataclass
class UpdateResult:
    game: str
    id: str = ""
    status: str = ""
    reason: str = ""
    release: str = ""
    installed_releases: list[str] = field(default_factory=list)
    latest_release: str = ""
    missing_latest: list[dict] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    db_changed: bool = False


def release_key(release):
    return tuple(str(release.get(key, "")).strip().casefold()
                 for key in ("title", "orgTitle", "sourceRom", "language"))


def edition_specs(release, count, *, explicit):
    specs = [spec for spec in release["roms"]
             if spec["extension"] in rom_sync.allowed_extensions(release)
             and spec["size"] and (spec["sha1"] or spec["crc32"])]
    if len(specs) != count:
        return []
    if count == 1:
        return specs
    numbers = [str(spec.get("discId", "")) for spec in specs]
    if set(numbers) == {str(index) for index in range(count)}:
        return [spec for _, spec in sorted(zip(map(int, numbers), specs), key=lambda pair: pair[0])]
    # Legacy catalogs do not store disc numbers. The user can supply the exact path order.
    if explicit and not any(numbers):
        return specs
    return []


def fits(target, spec, platform):
    extension = target.suffix.lower().lstrip(".")
    return extension == spec["extension"] or (extension == "zip" and platform in {"gba", "snes"})


@contextmanager
def verified_asset(paths, spec):
    for path in paths:
        if path.is_symlink() or not path.is_file():
            continue
        with rom_sync.local_roms(path, {spec["extension"]}) as assets:
            matches = []
            for asset in assets:
                if asset.size != spec["size"]:
                    continue
                with asset.open_source() as source:
                    hashes = rom_sync.read_hashes(source, spec["size"])
                if rom_sync.verified(hashes, spec):
                    matches.append((asset, hashes))
            if len(matches) == 1:
                yield matches[0]
                return
    yield None


def installed_editions(target, specs, chdman=None):
    sizes = {(spec["extension"], spec["size"]) for spec in specs}
    checked = defaultdict(list)
    with rom_sync.local_roms(target, {extension for extension, _ in sizes}) as assets:
        for asset in assets:
            if (asset.extension, asset.size) in sizes:
                with asset.open_source() as source:
                    checked[(asset.extension, asset.size)].append(rom_sync.read_hashes(source, asset.size))
    matches = {id(spec) for spec in specs if sum(
        rom_sync.verified(hashes, spec) for hashes in checked[(spec["extension"], spec["size"])]
    ) == 1}
    if chdman and not matches and target.suffix.lower() == ".chd" and specs:
        from .chd import run_chdman

        with target.open("rb") as stream:
            digest = rom_sync.chd_header_sha1(stream.read(124))
        if digest and (possible := {id(spec) for spec in specs if spec["sha1"] == digest}):
            run_chdman(chdman, "verify", "-i", target)
            matches = possible
    return matches


def choose_release(releases, targets, platform, rule, *, local, chdman, folder, result):
    if rule:
        matches = [release for release in releases if release["id"] == str(rule["emugif_id"])]
        if len(matches) != 1:
            raise ValueError("配置的 EmuGIF ID 不在当前机种的清单中")
        release, = matches
        specs = edition_specs(release, len(targets), explicit=bool(rule.get("rom_paths")))
        if not specs or any(not fits(target, spec, platform) for target, spec in zip(targets, specs)):
            raise ValueError("发布条目的盘号、校验记录或格式与目标不对应")
        return release, specs

    editions = [(release, specs) for release in releases
                if (specs := edition_specs(release, len(targets), explicit=False))
                and all(fits(target, spec, platform) for target, spec in zip(targets, specs))]
    installed = [installed_editions(target, [specs[index] for _, specs in editions], chdman)
                 for index, target in enumerate(targets)]
    if not all(installed):
        raise ValueError("卡上版本无法用清单校验确认，请配置 EmuGIF ID")
    current = [(release, specs) for release, specs in editions
               if any(id(spec) in recognized for spec, recognized in zip(specs, installed))]
    result.installed_releases = sorted({release["id"] for release, _ in current})
    keys = {release_key(release) for release, _ in current}
    if len(keys) != 1:
        raise ValueError("卡上文件对应多个发布分支，请配置 EmuGIF ID")
    key, = keys
    release, specs = max(current, key=lambda item: item[0].get("publishTime", 0))
    published = release.get("publishTime", 0)
    # The catalog edit time can change independently of the release version.
    if not published or not all(key):
        if not all(id(spec) in recognized for spec, recognized in zip(specs, installed)):
            raise ValueError("卡上有不同版本的盘且清单缺少发布日期，请配置 EmuGIF ID")
        return release, specs
    same_branch = [(other, details) for other, details in editions
                   if other.get("publishTime", 0) >= published and release_key(other) == key]
    latest = max(other["publishTime"] for other, _ in same_branch)
    newest = [item for item in same_branch if item[0]["publishTime"] == latest]
    if len(newest) == 1:
        newest_release, newest_specs = newest[0]
        result.latest_release = newest_release["id"]
        if local is not None:
            result.missing_latest = [
                {"rom_path": target.relative_to(folder).as_posix(), "extension": spec["extension"], "size": spec["size"]}
                for target, spec, recognized in zip(targets, newest_specs, installed)
                if id(spec) not in recognized and not local.get(id(spec))
            ]
    if local is not None:
        same_branch = [(other, details) for other, details in same_branch
                       if all(id(spec) in recognized or local.get(id(spec))
                              for spec, recognized in zip(details, installed))]
        if not same_branch:
            return release, specs
    latest = max(other["publishTime"] for other, _ in same_branch)
    matches = [item for item in same_branch if item[0]["publishTime"] == latest]
    if len(matches) != 1:
        raise ValueError("同一发布日期有多个候选版本，请配置 EmuGIF ID")
    return matches[0]


def folder_options(settings, name):
    groups = settings.get("folder_updates", {})
    if not isinstance(groups, dict):
        raise ValueError("folder_updates 应为机种目录名到换版规则的映射")
    rules = next((value for key, value in groups.items() if key.casefold() == name.casefold()), {})
    if not isinstance(rules, dict):
        raise ValueError("机种换版规则应包含 exclude 和 releases")
    excluded = rules.get("exclude", [])
    releases = rules.get("releases", {})
    if (not isinstance(excluded, list) or any(not isinstance(item, str) or not item for item in excluded)
            or not isinstance(releases, dict)):
        raise ValueError("exclude 应为字符串列表，releases 应按 JSONDB 游戏 ID 配置")
    for rule in releases.values():
        if not isinstance(rule, dict) or not str(rule.get("emugif_id", "")).isdecimal():
            raise ValueError("每个换版规则都需要 emugif_id")
        for key in ("rom_paths", "baidu_paths"):
            if key in rule and (not isinstance(rule[key], list)
                                or any(not isinstance(item, str) or not item for item in rule[key])):
                raise ValueError(f"{key} 应按发布盘号提供路径列表")
        if any(not path.startswith("/") for path in rule.get("baidu_paths", [])):
            raise ValueError("baidu_paths 需填写「我的网盘」中以 / 开头的路径")
    return {collection.path_key(item) for item in excluded}, releases


def game_paths(game):
    paths = [game.get("file"), *(game.get("roms") or []), *(game.get("files") or [])]
    return list(dict.fromkeys(path.replace("\\", "/").removeprefix("./") for path in paths
                              if isinstance(path, str) and path
                              and PurePosixPath(path).suffix.lower() != ".m3u"))


def resolve_collection(args, root, db_root):
    folder = args.target if args.target.is_absolute() else root / args.target
    if (folder.is_symlink() or folder.resolve().parent != root
            or folder.resolve() != root / folder.name or not folder.is_dir()):
        raise ValueError("请选择 ROM 根目录下已存在的一个机种目录")
    platform = rom_sync.JSON_PLATFORMS.get(folder.name.upper())
    if platform is None:
        matches = {key for key, name in args.folder if name.casefold() == folder.name.casefold()
                   and key in rom_sync.JSON_PLATFORMS.values()}
        if len(matches) != 1:
            raise ValueError("按目录换版支持 SFC、GBA、PS1、PS2，自定义目录请使用 --folder")
        platform, = matches
    args.folder = [(key, name) for key, name in args.folder if key != platform] + [(platform, folder.name)]
    folder = rom_sync.destination_dir(args, {"consoleType": platform})
    db = collection.collection_db(db_root, folder, platform)
    if not db.is_file() or not collection.metadata_path(folder).is_file():
        raise ValueError(f"需要卡上的 Pegasus 配置和本地 JSONDB：{db}")
    return folder, platform, db


def target_paths(args, db, folder, game, rels):
    targets = []
    for rel in rels:
        if any(part in {"..", "."} for part in PurePosixPath(rel).parts) or PurePosixPath(rel).is_absolute():
            raise ValueError(f"JSON ROM 路径无效：{rel}")
        _, _, target = rom_sync.json_target(
            SimpleNamespace(folder=args.folder, roms_root=args.roms_root, game=game["id"], rom_path=rel), db,
        )
        if not target.is_file():
            raise ValueError(f"卡上缺 ROM：{target.relative_to(folder)}")
        if target.suffix.lower() == ".zip":
            with zipfile.ZipFile(target) as archive:
                if sum(not entry.is_dir() for entry in archive.infolist()) != 1:
                    raise ValueError(f"卡上的 ZIP 包含多个文件，请单独检查：{rel}")
        targets.append(target)
    return targets


def stage_local_disc(stack, target, spec, paths, limit):
    with verified_asset(paths, spec) as match:
        if match is None:
            return None
        asset, hashes = match
        with asset.open_source() as source:
            pending = stack.enter_context(rom_sync.stage_update(source, target, asset, hashes, limit))
        return pending, target, asset, hashes


def stage_disc(stack, target, spec, release, local, remote, args, work):
    limit = args.max_mib * rom_sync.BUFFER_SIZE
    if spec["size"] > limit:
        raise ValueError(f"{target.name} 超过 --max-mib 指定的上限")
    staged = stage_local_disc(stack, target, spec, local.get(id(spec), ()), limit) if local is not None else None
    if staged:
        return staged
    if local is not None:
        raise ValueError(f"本地缺少经过校验的来源文件：{target.name}")
    if remote:
        try:
            download_baidu(SimpleNamespace(path=remote, fs_id=None, out_dir=work, aria2=args.aria2))
            staged = stage_local_disc(stack, target, spec, sorted(work.iterdir()), limit)
            if staged:
                return staged
        except FILE_ERRORS as error:
            print(f"[网盘下载失败] {target.name}：{error}", file=sys.stderr)
    for link in rom_sync.direct_links(release, spec):
        suffix = PurePosixPath(unquote(urlsplit(link).path)).suffix.lower()
        download = work / f"source{suffix}"
        try:
            rom_sync.download(link, download, limit)
            staged = stage_local_disc(stack, target, spec, [download], limit)
            if staged:
                return staged
        except FILE_ERRORS as error:
            print(f"[直链失败] {target.name}：{error}", file=sys.stderr)
        finally:
            download.unlink(missing_ok=True)
    raise ValueError(f"缺少经过校验的来源文件：{target.name}")


def update_game(args, db, folder, platform, releases, local, rule, game, rels, result, *, on_candidate=None):
    if rule and len(rels) > 1 and not rule.get("rom_paths"):
        raise ValueError("指定多盘版本时，请用 rom_paths 明确各盘对应的 JSONDB 路径")
    if rule.get("rom_paths"):
        selected = rule["rom_paths"]
        if len(selected) != len(rels) or {collection.path_key(p) for p in selected} != {
            collection.path_key(p) for p in rels
        }:
            raise ValueError("rom_paths 需按发布盘号列出这个条目的全部 ROM 相对路径")
        paths = {collection.path_key(path): path for path in rels}
        rels = [paths[collection.path_key(path)] for path in selected]
    targets = target_paths(args, db, folder, game, rels)
    if not rule:
        releases = [release for release in releases if rom_sync.same_game(game, release)]
    release, specs = choose_release(releases, targets, platform, rule, local=local, chdman=args.chdman,
                                    folder=folder, result=result)
    result.release = release["id"]
    remote = rule.get("baidu_paths", [None] * len(targets))
    if len(remote) != len(targets):
        raise ValueError("baidu_paths 数量应与 ROM 数量相同")
    pending = [(target, spec, path) for target, spec, path in zip(targets, specs, remote)
               if not installed_editions(target, [spec], args.chdman)]
    if not pending:
        result.status = "新版缺少来源" if result.missing_latest else "已匹配"
        if args.apply:
            for target in targets:
                result.db_changed |= rom_sync.refresh_rom_hash(game, folder, target)
        return
    if not args.apply:
        result.status = "可更新"
        sources = []
        for target, spec, remote_path in pending:
            if local is not None:
                note = "本地已校验" if local.get(id(spec)) else "缺少来源"
            else:
                note = "待下载" if remote_path or any(rom_sync.direct_links(release, spec)) else "缺少来源"
            if note == "缺少来源":
                result.status = "缺少来源"
            sources.append(f"{target.relative_to(folder).as_posix()}（{note}）")
        result.reason = "，".join(sources)
        if on_candidate and local is not None and result.status == "可更新":
            on_candidate(game, release, targets, [(target, spec, local[id(spec)]) for target, spec, _ in pending])
        return
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="emugif-folder-")))
        staged = [stage_disc(stack, target, spec, release, local, remote_path, args, work)
                  for target, spec, remote_path in pending]
        for source, target, asset, hashes in staged:
            if rom_sync.commit_update(source, target, asset, hashes, existing_only=True):
                result.updated.append(target.relative_to(folder).as_posix())
            if not rom_sync.same_rom(target, asset.extension, hashes):
                raise ValueError(f"写卡后读回的 ROM 校验不符：{target.name}")
            result.db_changed |= rom_sync.refresh_rom_hash(game, folder, target)
    result.status = "已更新"


def index_local(directory, releases, maximum):
    specs = defaultdict(list)
    for release in releases:
        for spec in release["roms"]:
            if (spec["extension"] in rom_sync.allowed_extensions(release)
                    and 0 < spec["size"] <= maximum and (spec["sha1"] or spec["crc32"])):
                specs[spec["extension"], spec["size"]].append(spec)
    extensions = {extension for extension, _ in specs}
    found = defaultdict(list)
    for path in sorted(rom_sync.installed_paths(directory, recursive=True)):
        if path.is_symlink() or not path.is_file() or path.suffix.lower().lstrip(".") not in extensions | {"zip"}:
            continue
        try:
            counts = Counter()
            with rom_sync.local_roms(path, extensions) as assets:
                for asset in assets:
                    candidates = specs.get((asset.extension, asset.size))
                    if not candidates:
                        continue
                    with asset.open_source() as source:
                        hashes = rom_sync.read_hashes(source, asset.size)
                    counts.update(id(spec) for spec in candidates if rom_sync.verified(hashes, spec))
            for key, count in counts.items():
                if count == 1:
                    found[key].append(path)
        except FILE_ERRORS as error:
            print(f"[跳过来源] {path.name}：{error}", file=sys.stderr)
    print(f"本地下载目录匹配 {len({path for paths in found.values() for path in paths})} 个文件。")
    return found


def folder_catalog(path, platform, *, refresh=False):
    if path == rom_sync.CATALOG:
        platform_catalog = path.with_stem(f"{path.stem}_{platform}")
        if refresh or platform_catalog.is_file():
            return platform_catalog
    return path


def collect_updates(args, settings, root, db_root, *, on_updated=None, on_candidate=None, use_platform_catalog=True):
    args.roms_root = root.resolve()
    folder, platform, db_path = resolve_collection(args, args.roms_root, db_root)
    excluded, rules = folder_options(settings, folder.name)
    if args.directory is not None and not args.directory.is_dir():
        raise ValueError(f"找不到下载目录：{args.directory}")
    extensions = {"." + ext for ext in rom_sync.PLATFORMS[platform][1].split()} | {".zip"}
    if use_platform_catalog:
        args.catalog = folder_catalog(args.catalog, platform, refresh=args.refresh)
    if args.refresh:
        rom_sync.scan(args, console_type=platform)
    releases = [game for game in rom_sync.load_catalog(args.catalog)
                if game["consoleType"] == platform and not HACK_TITLE.search(game["title"])]
    local = index_local(args.directory, releases, args.max_mib * rom_sync.BUFFER_SIZE) if args.directory else None
    results = []
    stopped_after = None
    with ExitStack() as locks:
        locks.enter_context(rom_sync.update_lock(args.roms_root) if args.apply else nullcontext())
        locks.enter_context(rom_sync.update_lock(db_path.parent, rom_sync.JSONDB_LOCK) if args.apply else nullcontext())
        db = rom_sync.read_settings(db_path)
        _, cards = collection.read_collection(folder)
        groups = defaultdict(list)
        for card_game in cards:
            keys = frozenset(map(collection.path_key, game_paths(card_game)))
            groups[keys].append(card_game["game"])
        owners = defaultdict(int)
        for game in db["games"]:
            for key in set(map(collection.path_key, game_paths(game))):
                owners[key] += 1
        for game in db["games"]:
            rels = game_paths(game)
            keys = frozenset(map(collection.path_key, rels))
            result = UpdateResult(game["game"], game["id"])
            results.append(result)
            if (excluded.intersection((*keys, collection.path_key(result.game), collection.path_key(result.id)))
                    or HACK_TITLE.search(result.game)
                    or any(rom_sync.is_hack_directory(part) for path in rels for part in path.split("/")[:-1])):
                result.status = "已排除"
                continue
            if not keys or len(groups.get(keys, ())) != 1 or any(owners[key] != 1 for key in keys):
                result.status, result.reason = "跳过", "Pegasus / JSONDB 路径缺失、重复或不一致"
                continue
            if stopped_after is not None:
                result.status, result.reason = "未执行", f"批次已暂停，待补备份：{stopped_after}"
                continue
            try:
                update_game(args, db, folder, platform, releases, local, rules.get(result.id, {}), game, rels, result,
                            on_candidate=on_candidate)
            except FILE_ERRORS as error:
                result.status = "失败" if args.apply and (result.release or result.updated) else "跳过"
                result.reason = str(error)
            if result.db_changed:
                rom_sync.save_catalog(db_path, db)
            if on_updated and result.status == "已更新":
                title, = groups[keys]
                try:
                    on_updated(folder, platform, title, db)
                except FILE_ERRORS as error:
                    result.status, result.reason = "待补备份", f"NAS 备份待重试（Pegasus 标题：{title}）：{error}"
                    stopped_after = title
        for paths in groups:
            unknown = sorted(path for path in paths if path not in owners)
            if unknown:
                results.append(UpdateResult(", ".join(unknown), status="未收录", reason="Pegasus 有条目，JSONDB 无对应路径"))
        known = set(owners).union(*(paths for paths in groups))
        for path in rom_sync.installed_paths(folder, recursive=True):
            if (path.suffix.lower() in extensions and path.is_file() and not path.is_symlink()
                    and collection.path_key(path.relative_to(folder).as_posix()) not in known):
                results.append(UpdateResult(path.relative_to(folder).as_posix(), status="未收录", reason="卡上文件无条目"))
    for result in results:
        release = f" [EmuGIF {result.release}]" if result.release else ""
        reason = f"：{result.reason}" if result.reason else ""
        if result.status in {"失败", "待补备份"} and result.updated:
            reason += "。已写入：" + ", ".join(result.updated)
        if result.missing_latest:
            missing = "，".join(f"{item['rom_path']}（{item['extension']}，{item['size']} 字节）"
                               for item in result.missing_latest)
            reason += (f"。卡上匹配 EmuGIF {', '.join(result.installed_releases)}，"
                       f"同分支最新 EmuGIF {result.latest_release} 缺少来源：{missing}")
        print(f"[{result.status}] {result.game}{release}{reason}")
    counts = Counter(result.status for result in results)
    print("汇总：" + "，".join(f"{status} {count}" for status, count in counts.items()))
    return results


def update_folder(args, settings, root, db_root, *, on_updated=None):
    results = collect_updates(args, settings, root, db_root, on_updated=on_updated)
    return int(any(result.status in {"失败", "待补备份"} for result in results))
