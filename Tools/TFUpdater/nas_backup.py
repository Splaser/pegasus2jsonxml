import shutil
import tempfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from Tools.rom_scanner import RomHasher
from . import pegasus_verify
from .emugif import rom_sync


def configured(args, settings):
    return not args.no_nas and (args.nas_root is not None or "nas_root" in settings)


def destination(args, settings, folder, platform):
    if not configured(args, settings):
        return None
    root = args.nas_root or (rom_sync.configured_directory(settings, args.config, "nas_root")
                            if "nas_root" in settings else None)
    mapping = settings.get("nas_folders", {})
    if not isinstance(mapping, dict) or any(not isinstance(value, str) for value in mapping.values()):
        raise ValueError("nas_folders 应为机种代码和 NAS 目录名的映射")
    name = dict(args.nas_folder).get(platform, mapping.get(platform, folder.name))
    # Both volumes must already be mounted and the platform folder must exist.
    target = rom_sync.destination_dir(SimpleNamespace(roms_root=root, folder=[(platform, name)]),
                                      {"consoleType": platform})
    card_root = args.roms_root.resolve()
    if target.is_relative_to(card_root) or card_root.is_relative_to(target):
        raise ValueError(f"NAS 目录与 TF 卡 ROM 根目录重叠：{target}")
    return target


def target_path(root, relative):
    target = root / relative
    if target.resolve() != target or target.is_symlink() or not target.is_relative_to(root):
        raise ValueError(f"NAS 路径无效或指向机种目录之外：{target}")
    if target.exists() and not target.is_file():
        raise ValueError(f"NAS 路径不是文件：{target}")
    return target


def sync_game(card, nas, title, manifest, *, apply):
    hasher = RomHasher(header_bytes=0)
    # Publish disc files first so a new playlist only appears after all discs.
    relatives = sorted(manifest, key=lambda relative: Path(relative).suffix.lower() == ".m3u")
    targets = {relative: target_path(nas, relative) for relative in relatives}
    changed = [relative for relative, target in targets.items()
               if not target.is_file() or hasher.hash_rom(target)[:2] != manifest[relative]]
    if not apply:
        print(f"[NAS 预览] {title} → {nas}，待同步 {len(changed)}/{len(targets)} 个文件")
        return
    if changed:
        with tempfile.TemporaryDirectory(dir=nas, prefix=".tf-nas-") as temporary:
            staged = {}
            for index, relative in enumerate(changed):
                pending = Path(temporary) / str(index)
                shutil.copyfile(pegasus_verify.card_path(card, relative), pending)
                if hasher.hash_rom(pending)[:2] != manifest[relative]:
                    raise ValueError(f"NAS 暂存校验失败：{relative}")
                staged[relative] = pending
            for relative, pending in staged.items():
                target = target_path(nas, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                pending.replace(target)
            for relative in relatives:
                target = pegasus_verify.card_path(nas, relative)
                if hasher.hash_rom(target)[:2] != manifest[relative]:
                    raise ValueError(f"NAS 回读校验失败：{target}")
    for relative in relatives:
        target = pegasus_verify.card_path(nas, relative)
        if Path(relative).suffix.lower() == ".m3u":
            members = pegasus_verify.validate_playlist(nas, target, [])
            if any(path.relative_to(nas).as_posix() not in manifest for path in members):
                raise ValueError(f"NAS M3U 引用不在同步清单中：{target}")
    print(f"[NAS 回读通过] {title} → {nas}，写入 {len(changed)}，校验 {len(targets)} 个文件")


def sync(card, nas, manifests, *, apply=True, before_sync=None):
    with rom_sync.update_lock(nas, ".tf-nas-backup.lock") if apply else nullcontext():
        if before_sync is not None:
            before_sync()
        for title, manifest in manifests.items():
            sync_game(card.resolve(), nas, title, manifest, apply=apply)


def sync_collection(card_root, folder, nas, db_path, names, *, apply):
    with rom_sync.update_lock(card_root) if apply else nullcontext():
        manifests = pegasus_verify.verify_collection(folder, names=names, db=rom_sync.read_settings(db_path),
                                                     fingerprints=True)
        sync(folder, nas, manifests, apply=apply)
    return manifests
