"""Local MCP entry point for planned, single-ROM EmuGIF replacements."""

import argparse
import json
import traceback
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

from Tools.rom_scanner import RomHasher
from Tools.TFUpdater import chd, collection, nas_backup, pegasus_verify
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


class Updater:
    def __init__(self, config, catalog):
        self.config = config.resolve(strict=True)
        self.catalog = catalog.resolve(strict=True)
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

    def inspect(self, platform, game, source, emugif_id):
        stamps = {self.config: file_stamp(self.config), self.catalog: file_stamp(self.catalog)}
        settings = rom_sync.read_settings(self.config)
        self.check_log_location(settings)
        download = self.path(settings, "download_dir")
        relative = Path(source)
        if relative.anchor or ".." in relative.parts or any(":" in part for part in relative.parts):
            raise ValueError("来源必须是 download_dir 下的相对文件路径")
        source_path = download / relative
        stamps[source_path] = file_stamp(source_path)

        code = PLATFORMS[platform]
        folders = settings.get("folders", {})
        if not isinstance(folders, dict):
            raise ValueError("folders 应为平台代码和 TF 卡目录名的映射")
        args = SimpleNamespace(config=self.config, catalog=self.catalog, file=source_path,
                               roms_root=self.path(settings, "roms_root"), folder=list(folders.items()),
                               game=game, emugif_id=emugif_id, rom_path=None, unverified=False,
                               max_mib=rom_sync.above_zero(str(settings.get("max_mib", 2048))),
                               nas_root=None, nas_folder=[], no_nas=False)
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

    def apply(self, identifier):
        plan = self.plans.get(identifier)
        if plan is None:
            return {"status": "unknown_plan", "message": "当前 MCP 会话找不到此计划，请重新预览"}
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
                    return self.failure(identifier, stage, error)
        return self.result(identifier, "applied", game=plan.title, roms_verified=1, nas_verified=nas is not None)

    @staticmethod
    def result(identifier, status, **fields):
        return {"status": status, "plan_id": identifier, "log": f"{identifier}.log", **fields}

    def failure(self, identifier, stage, error):
        traceback.print_exc()
        message = (str(error).splitlines() or [type(error).__name__])[0][:200]
        status = "stale" if isinstance(error, StalePlan) else "failed"
        if stage in {"verify", "nas"} or (status == "failed" and stage == "write"):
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
    async def apply_rom_update(plan_id: str) -> str:
        """Apply a plan from this session after the user approves its preview."""
        return json.dumps(updater.apply(plan_id), ensure_ascii=False, separators=(",", ":"))

    server.run(transport="stdio")


if __name__ == "__main__":
    main()
