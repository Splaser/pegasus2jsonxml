"""Local MCP entry point for planned EmuGIF replacements."""

import argparse
import json
import traceback
from collections import Counter
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

from Tools.rom_scanner import RomHasher
from Tools.TFUpdater import chd, collection, folder_update, nas_backup, pegasus_verify
from Tools.TFUpdater.emugif import rom_sync


Platform = Literal["sfc", "gba", "ps1", "ps2"]
PLATFORMS = {"sfc": "snes", "gba": "gba", "ps1": "ps", "ps2": "ps2"}


class StalePlan(ValueError):
    pass


def file_stamp(path, *, allow_missing=False):
    if allow_missing and not path.exists() and path.resolve() == path and not path.is_symlink():
        return None
    if not path.is_file() or path.resolve(strict=True) != path:
        raise ValueError(f"文件不存在或经过链接：{path}")
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def check_stamps(stamps):
    for path, expected in stamps.items():
        try:
            unchanged = file_stamp(path, allow_missing=expected is None) == expected
        except (OSError, ValueError):
            unchanged = False
        if not unchanged:
            raise StalePlan(f"预览后文件已变更：{path}，请重新预览")


@dataclass
class Plan:
    request: tuple
    card: Path
    folder: Path
    nas: Path | None
    target: Path
    title: str
    stamps: dict
    target_hash: str
    source_hashes: dict
    applied: bool = False


@dataclass
class BatchGame:
    id: str
    title: str
    release_id: str
    replacements: list
    stamps: dict
    card_hashes: dict
    backups: dict


@dataclass
class BatchPlan:
    platform: str
    card: Path
    folder: Path
    db: Path
    nas: Path | None
    binary: Path | None
    max_mib: int
    stamps: dict
    games: list[BatchGame]
    outcome: str = ""


class Updater:
    def __init__(self, config, catalog):
        self.config = config.resolve(strict=True)
        self.catalog = catalog.resolve(strict=catalog != rom_sync.CATALOG)
        settings = rom_sync.read_settings(self.config)
        self.logs = self.path(settings, "mcp_log_dir") if "mcp_log_dir" in settings else self.config.parent / ".tf-mcp"
        self.check_log_location(settings)
        self.logs.mkdir(parents=True, exist_ok=True)
        self.plans = {}

    def path(self, settings, key):
        return rom_sync.configured_directory(settings, self.config, key).resolve()

    def check_log_location(self, settings):
        for key in ("roms_root", "nas_root"):
            if key in settings and self.logs.is_relative_to(self.path(settings, key)):
                raise ValueError("MCP 日志目录必须位于 TF 卡 ROM 根目录和 NAS 备份根目录之外")

    def download_path(self, settings, source):
        relative = Path(source)
        if relative.anchor or ".." in relative.parts or any(":" in part for part in relative.parts):
            raise ValueError("来源必须是 download_dir 下的相对文件路径")
        return self.path(settings, "download_dir") / relative

    def update_args(self, settings):
        folders = settings.get("folders", {})
        if not isinstance(folders, dict) or any(not isinstance(name, str) for name in folders.values()):
            raise ValueError("folders 应为平台代码和 TF 卡目录名的映射")
        return SimpleNamespace(config=self.config, catalog=self.catalog,
                               roms_root=self.path(settings, "roms_root"), folder=list(folders.items()),
                               max_mib=rom_sync.above_zero(str(settings.get("max_mib", 2048))),
                               nas_root=None, nas_folder=[], no_nas=False)

    def inspect(self, platform, game, source, emugif_id):
        stamps = {self.config: file_stamp(self.config), self.catalog: file_stamp(self.catalog)}
        settings = rom_sync.read_settings(self.config)
        self.check_log_location(settings)
        source_path = self.download_path(settings, source)
        stamps[source_path] = file_stamp(source_path)

        code = PLATFORMS[platform]
        args = self.update_args(settings)
        args.file, args.game, args.emugif_id = source_path, game, emugif_id
        args.rom_path, args.unverified = None, False
        folder = rom_sync.destination_dir(args, {"consoleType": code})
        args.json_file = collection.collection_db(self.path(settings, "jsondb_dir"), folder, code)
        metadata = collection.metadata_path(folder)
        for path in (args.json_file, metadata):
            stamps[path] = file_stamp(path)
        db = rom_sync.read_settings(args.json_file)
        platform_code, row, target = rom_sync.json_target(args, db)
        if platform_code != code:
            raise ValueError("JSONDB 的机种与请求不一致")
        stamps[target] = file_stamp(target)
        relative_target = target.relative_to(folder).as_posix()
        key = collection.path_key(relative_target)
        owners = [entry for entry in db["games"] if key in collection.rom_keys(entry)]
        header, games = collection.read_collection(folder)
        matching = [entry for entry in games if key in collection.rom_keys(entry)]
        if (owners != [row] or collection.rom_keys(row) != {key} or len(matching) != 1
                or collection.rom_keys(matching[0]) != {key} or target.suffix.lower() == ".m3u"
                or row.get("file") != matching[0].get("file") or row.get("roms") != matching[0].get("roms")
                or sum(entry["game"] == matching[0]["game"] for entry in games) != 1):
            raise ValueError("需要 Pegasus 和 JSONDB 唯一对应的单 ROM 条目")
        pegasus_verify.validate_game(folder, header, matching[0])

        nas = nas_backup.destination(args, settings, folder, code)
        if nas is not None:
            backup_target = nas_backup.target_path(nas, relative_target)
            stamps[backup_target] = file_stamp(backup_target, allow_missing=True)
        binary = None
        if target.suffix.lower() == ".chd":
            if "chdman" not in settings:
                raise ValueError("CHD 换版需要在配置里设置 chdman 可执行文件路径")
            binary = self.path(settings, "chdman")
            stamps[binary] = file_stamp(binary)
        return args, row, target, folder, matching[0]["game"], nas, binary, stamps

    def preview(self, platform, game, source, emugif_id):
        identifier = uuid4().hex
        request = platform, game, source, emugif_id
        with (self.logs / f"{identifier}.log").open("x", encoding="utf-8") as log:
            with redirect_stdout(log), redirect_stderr(log):
                print(datetime.now(timezone.utc).isoformat(), "preview", request)
                try:
                    args, row, target, folder, title, nas, _, stamps = self.inspect(*request)
                    with rom_sync.matched_json_replacement(args, PLATFORMS[platform], row, target) as replacement:
                        asset, hashes, _ = replacement
                        target_hash = RomHasher(header_bytes=0).hash_rom(target)[1]
                        check_stamps(stamps)
                        print(f"Matched {asset.label} → {target}\nSource: {hashes}\nTarget SHA-256: {target_hash}\nNAS: {nas}")
                        self.plans[identifier] = Plan(request, args.roms_root, folder, nas, target, title, stamps,
                                                      target_hash, hashes)
                except Exception as error:
                    return self.failure(identifier, "preview", error)
        return self.result(identifier, "ready", game=title, platform=platform, emugif_id=emugif_id,
                           source=Path(source).name, target=f"{folder.name}/{target.relative_to(folder).as_posix()}",
                           nas=nas is not None)

    def preview_platform(self, platform, download_subdir="."):
        identifier = uuid4().hex
        with (self.logs / f"{identifier}.log").open("x", encoding="utf-8") as log:
            with redirect_stdout(log), redirect_stderr(log):
                print(datetime.now(timezone.utc).isoformat(), "preview platform", platform, download_subdir)
                try:
                    plan, results = self.inspect_platform(platform, download_subdir)
                    if plan.games:
                        self.plans[identifier] = plan
                except Exception as error:
                    return self.failure(identifier, "preview", error)
        counts = Counter(result.status for result in results)
        sample = [{"game": game.title[:100], "emugif_id": game.release_id, "roms": len(game.replacements)}
                  for game in plan.games[:5]]
        missing_latest = [result for result in results if result.missing_latest]
        summary = {"platform": platform, "counts": dict(counts), "games": len(plan.games),
                   "roms": sum(len(game.replacements) for game in plan.games),
                   "nas": plan.nas is not None, "sample": sample,
                   "games_missing_latest": len(missing_latest),
                   "missing_latest_sample": [
                       {"game": result.game, "installed_emugif_ids": result.installed_releases,
                        "latest_emugif_id": result.latest_release, "missing": result.missing_latest}
                       for result in missing_latest[:5]
                   ]}
        if not plan.games:
            return {"status": "no_updates", "log": f"{identifier}.log", **summary}
        return self.result(identifier, "ready", **summary)

    def inspect_platform(self, platform, download_subdir):
        stamps = {self.config: file_stamp(self.config)}
        settings = rom_sync.read_settings(self.config)
        self.check_log_location(settings)
        args = self.update_args(settings)
        args.directory = self.download_path(settings, download_subdir)
        if not args.directory.is_dir() or args.directory.resolve(strict=True) != args.directory:
            raise ValueError("下载子目录不存在或经过链接")
        code = PLATFORMS[platform]
        args.apply = args.refresh = False
        args.chdman = self.path(settings, "chdman") if "chdman" in settings else None
        args.catalog = folder_update.folder_catalog(args.catalog, code)
        args.target = rom_sync.destination_dir(args, {"consoleType": code})
        db_root = self.path(settings, "jsondb_dir")
        folder, actual_code, db_path = folder_update.resolve_collection(args, args.roms_root, db_root)
        if actual_code != code:
            raise ValueError("配置的机种目录与请求不一致")
        for path in (args.catalog, db_path, collection.metadata_path(folder)):
            stamps[path] = file_stamp(path)
        if args.chdman is not None:
            stamps[args.chdman] = file_stamp(args.chdman)
        nas = nas_backup.destination(args, settings, folder, code)
        for library in (args.roms_root, nas):
            if library is not None and (args.directory.is_relative_to(library) or library.is_relative_to(args.directory)):
                raise ValueError("下载目录必须与 ROM 库分开")
        plan = BatchPlan(platform, args.roms_root, folder, db_path, nas, args.chdman, args.max_mib, stamps, [])
        header, cards = collection.read_collection(folder)
        by_title = Counter(game["game"] for game in cards)
        owners = Counter(key for game in cards for key in collection.rom_keys(game))
        rows = rom_sync.read_settings(db_path)["games"]
        db_owners = Counter(key for row in rows for key in collection.rom_keys(row))
        ids = Counter(row["id"] for row in rows)

        def collect(row, release, targets, pending):
            card_games = [game for game in cards if game.get("file") == row.get("file")
                          and game.get("roms") == row.get("roms")]
            if len(card_games) != 1 or ids[row["id"]] != 1:
                raise ValueError("需要 Pegasus 与 JSONDB 唯一对应的条目和 ROM 顺序")
            game, = card_games
            keys = collection.rom_keys(game)
            if by_title[game["game"]] != 1 or any(owners[key] != 1 or db_owners[key] != 1 for key in keys):
                raise ValueError("Pegasus 或 JSONDB 共用了此游戏的路径")
            pegasus_verify.validate_game(folder, header, game)
            paths = [pegasus_verify.card_path(folder, relative) for relative in game["roms"]]
            if set(targets) != {path for path in paths if path.suffix.lower() != ".m3u"}:
                raise ValueError("换版目标与 Pegasus ROM 清单不一致")
            if any(target.suffix.lower() == ".chd" for target, _, _ in pending) and args.chdman is None:
                raise ValueError("CHD 换版需要配置 chdman")
            game_stamps = {path: file_stamp(path) for path in paths}
            hashes = {path: RomHasher(header_bytes=0).hash_rom(path)[1] for path in paths}
            replacements = []
            for target, spec, candidates in pending:
                for source in candidates:
                    stamp = file_stamp(source)
                    with folder_update.verified_asset((source,), spec) as match:
                        if match:
                            _, payload = match
                            game_stamps[source] = stamp
                            replacements.append((target, spec, source, payload))
                            print(f"[计划来源] {target} ← {source} {payload}")
                            break
                else:
                    raise ValueError(f"来源在预览期间发生变化：{target.name}")
            backups = {}
            if nas is not None:
                for path in paths:
                    backup = nas_backup.target_path(nas, path.relative_to(folder))
                    backups[backup] = file_stamp(backup, allow_missing=True)
            check_stamps(game_stamps)
            plan.games.append(BatchGame(row["id"], game["game"], release["id"], replacements, game_stamps, hashes,
                                        backups))

        results = folder_update.collect_updates(args, settings, args.roms_root, db_root, on_candidate=collect,
                                                use_platform_catalog=False)
        check_stamps(stamps)
        return plan, results

    def apply(self, identifier):
        plan = self.plans.get(identifier)
        if plan is None:
            return {"status": "unknown_plan", "message": "当前 MCP 会话找不到此计划，请重新预览"}
        if isinstance(plan, BatchPlan):
            return self.apply_platform(identifier, plan)
        if plan.applied:
            return self.result(identifier, "already_applied", game=plan.title)
        stage = "revalidate"
        with (self.logs / f"{identifier}.log").open("a", encoding="utf-8") as log:
            with redirect_stdout(log), redirect_stderr(log):
                print(datetime.now(timezone.utc).isoformat(), "apply", identifier)
                try:
                    check_stamps(plan.stamps)
                    with rom_sync.update_lock(plan.card):
                        args, row, target, folder, _, nas, binary, stamps = self.inspect(*plan.request)
                        if (stamps != plan.stamps or (folder, nas, target) != (plan.folder, plan.nas, plan.target)
                                or RomHasher(header_bytes=0).hash_rom(target)[1] != plan.target_hash):
                            raise StalePlan("预览后的文件或目标路径已变更，请重新预览")
                        with rom_sync.matched_json_replacement(args, PLATFORMS[plan.request[0]], row, target) as replacement:
                            asset, hashes, _ = replacement
                            if hashes != plan.source_hashes:
                                raise StalePlan("预览后的来源内容已变更，请重新预览")

                            def before_commit(staged):
                                nonlocal stage
                                if binary is not None:
                                    chd.run_chdman(binary, "verify", "-i", staged, log_output=True)
                                check_stamps(plan.stamps)
                                stage = "write"

                            stage = "prepare"
                            rom_sync.apply_rom_update(args, target, replacement=replacement, before_commit=before_commit)
                            stage = "verify"
                            if not rom_sync.same_rom(target, asset.extension, hashes):
                                raise ValueError("TF 卡 ROM 回读与计划来源不一致")
                        db = rom_sync.read_settings(args.json_file)
                        manifests = pegasus_verify.verify_collection(folder, names=(plan.title,), db=db, fingerprints=True)
                        if nas is not None:
                            stage = "nas"
                            backup_target = nas / target.relative_to(folder)
                            nas_backup.sync(folder, nas, manifests,
                                            before_sync=lambda: check_stamps({backup_target: plan.stamps[backup_target]}))
                        plan.applied = True
                except Exception as error:
                    result = self.failure(identifier, stage, error)
                    if stage == "nas":
                        return {**result, "status": "partial", "game": plan.title, "roms_verified": 1,
                                "nas_verified": False, "backup_pending": plan.title}
                    return result
        return self.result(identifier, "applied", game=plan.title, roms_verified=1, nas_verified=nas is not None)

    def apply_platform(self, identifier, plan):
        if plan.outcome:
            status = "already_applied" if plan.outcome == "applied" else "already_processed"
            return self.result(identifier, status, platform=plan.platform)
        counts = {"games_planned": len(plan.games), "games_verified": 0, "roms_written": 0, "nas_verified": 0}
        stage, current = "revalidate", None
        with (self.logs / f"{identifier}.log").open("a", encoding="utf-8") as log:
            with redirect_stdout(log), redirect_stderr(log):
                print(datetime.now(timezone.utc).isoformat(), "apply platform", plan.platform)
                try:
                    with rom_sync.update_lock(plan.card), rom_sync.update_lock(plan.db.parent, rom_sync.JSONDB_LOCK):
                        check_stamps(plan.stamps)
                        if plan.nas is not None and (not plan.nas.is_dir() or plan.nas.resolve() != plan.nas):
                            raise StalePlan("预览后的 NAS 机种目录不可用，请重新预览")
                        for game in plan.games:
                            check_stamps(game.stamps)
                            check_stamps(game.backups)
                        db = rom_sync.read_settings(plan.db)
                        rows = {row["id"]: row for row in db["games"]}
                        header, cards = collection.read_collection(plan.folder)
                        by_title = {game["game"]: game for game in cards}
                        for game in plan.games:
                            pegasus_verify.validate_game(plan.folder, header, by_title[game.title])
                        stamps = plan.stamps.copy()
                        limit = plan.max_mib * rom_sync.BUFFER_SIZE
                        for current in plan.games:
                            stage = "prepare"
                            if any(RomHasher(header_bytes=0).hash_rom(path)[1] != digest
                                   for path, digest in current.card_hashes.items()):
                                raise StalePlan("预览后的卡上内容已变更，请重新预览")
                            row = rows[current.id]
                            with ExitStack() as stack:
                                staged = []
                                for target, spec, source, expected in current.replacements:
                                    part = folder_update.stage_local_disc(stack, target, spec, (source,), limit)
                                    if part is None or part[3] != expected:
                                        raise StalePlan("来源内容已变更，请重新预览")
                                    if target.suffix.lower() == ".chd":
                                        chd.run_chdman(plan.binary, "verify", "-i", part[0], log_output=True)
                                    staged.append(part)
                                check_stamps(stamps)
                                check_stamps(current.stamps)
                                check_stamps(current.backups)
                                stage = "write"
                                written = []
                                try:
                                    for part, target, asset, hashes in staged:
                                        if rom_sync.commit_update(part, target, asset, hashes, existing_only=True):
                                            counts["roms_written"] += 1
                                        written.append(target)
                                        if not rom_sync.same_rom(target, asset.extension, hashes):
                                            raise ValueError(f"写卡后的 ROM 校验不符：{target.name}")
                                finally:
                                    if written:
                                        # Record completed writes even if a subsequent disc fails.
                                        for path in (current.card_hashes if len(written) == len(staged) else written):
                                            rom_sync.refresh_rom_hash(row, plan.folder, path)
                                        rom_sync.save_catalog(plan.db, db)
                                        stamps[plan.db] = file_stamp(plan.db)
                            stage = "verify"
                            check_stamps(stamps)
                            persisted = rom_sync.read_settings(plan.db)
                            manifests = pegasus_verify.verify_collection(plan.folder, names=(current.title,),
                                                                         db=persisted, fingerprints=True)
                            counts["games_verified"] += 1
                            if plan.nas is not None:
                                stage = "nas"
                                nas_backup.sync(plan.folder, plan.nas, manifests,
                                                before_sync=lambda: check_stamps(current.backups))
                                counts["nas_verified"] += 1
                    plan.outcome = "applied"
                except Exception as error:
                    result = self.failure(identifier, stage, error)
                    if counts["roms_written"] or counts["games_verified"]:
                        plan.outcome = "partial"
                        result["status"] = "partial"
                    if stage == "nas":
                        result["backup_pending"] = current.title
                    return {**result, **counts, "game": current.title[:100] if current else None}
        return self.result(identifier, "applied", platform=plan.platform, **counts)

    def backup(self, platform, game, *, apply=False):
        identifier = uuid4().hex
        filename = f"{identifier}.log"
        with (self.logs / filename).open("x", encoding="utf-8") as log:
            with redirect_stdout(log), redirect_stderr(log):
                print(datetime.now(timezone.utc).isoformat(), "backup", platform, game, apply)
                try:
                    if not game.strip():
                        raise ValueError("请提供完整的 Pegasus 游戏标题")
                    settings = rom_sync.read_settings(self.config)
                    self.check_log_location(settings)
                    args = self.update_args(settings)
                    code = PLATFORMS[platform]
                    folder = rom_sync.destination_dir(args, {"consoleType": code})
                    nas = nas_backup.destination(args, settings, folder, code)
                    if nas is None:
                        raise ValueError("请设置 nas_root 后再补备份")
                    db_path = collection.collection_db(self.path(settings, "jsondb_dir"), folder, code)
                    manifests = nas_backup.sync_collection(args.roms_root, folder, nas, db_path, (game,), apply=apply)
                except Exception as error:
                    return self.failure(identifier, "backup", error)
        return {"status": "backed_up" if apply else "ready", "platform": platform, "game": game,
                "files": len(manifests[game]), "nas_verified": apply, "log": filename}

    @staticmethod
    def result(identifier, status, **fields):
        return {"status": status, "plan_id": identifier, "log": f"{identifier}.log", **fields}

    def failure(self, identifier, stage, error):
        traceback.print_exc()
        message = (str(error).splitlines() or [type(error).__name__])[0][:200]
        status = "stale" if isinstance(error, StalePlan) else "failed"
        if stage == "backup":
            return {"status": status, "stage": stage, "message": message, "log": f"{identifier}.log"}
        if stage == "nas":
            message += "。TF 卡已回读通过，可用 backup_roms 单独补备份"
        elif stage == "verify" or (status == "failed" and stage == "write"):
            message += "。可能已写入部分目标，修复后请重新预览"
        return self.result(identifier, status, stage=stage, message=message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, default=rom_sync.CATALOG)
    args = parser.parse_args()

    from mcp.server.fastmcp import FastMCP

    updater = Updater(args.config, args.catalog)
    server = FastMCP("Pegasus TF Updater", log_level="WARNING")

    @server.tool(structured_output=False)
    async def preview_rom_update(platform: Platform, game: str, source: str, emugif_id: str) -> str:
        """Preview one existing game replacement. Use an exact JSONDB name/ID and a path relative to download_dir."""
        return json.dumps(updater.preview(platform, game, source, emugif_id), ensure_ascii=False, separators=(",", ":"))

    @server.tool(structured_output=False)
    async def preview_platform_update(platform: Platform, download_subdir: str = ".") -> str:
        """Preview existing games for one platform using local files under download_dir. Returns a batch plan ID."""
        return json.dumps(updater.preview_platform(platform, download_subdir), ensure_ascii=False,
                          separators=(",", ":"))

    @server.tool(structured_output=False)
    async def apply_rom_update(plan_id: str) -> str:
        """Apply a single-game or platform plan from this session after the user approves its preview."""
        return json.dumps(updater.apply(plan_id), ensure_ascii=False, separators=(",", ":"))

    @server.tool(structured_output=False)
    async def backup_roms(platform: Platform, game: str, apply: bool = False) -> str:
        """Preview a NAS backup for an exact Pegasus title, or sync after approval with apply=true."""
        return json.dumps(updater.backup(platform, game, apply=apply), ensure_ascii=False, separators=(",", ":"))

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
