import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .emugif import rom_sync


def run_chdman(binary, command, *arguments, log_output=False):
    try:
        result = subprocess.run([str(binary), command, *map(str, arguments)], capture_output=True,
                                text=True, errors="replace", check=False)
    except OSError as error:
        raise ValueError(f"无法运行 chdman：{binary}（{error}）") from error
    if log_output:
        print(f"[chdman {command}] 退出码 {result.returncode}")
        for output in (result.stdout, result.stderr):
            if output:
                print(output, end="" if output.endswith("\n") else "\n")
    # chdman exits with status 1 after printing help, including for valid commands.
    if result.returncode and not (command == "help" and result.returncode == 1):
        message = (result.stderr or result.stdout).strip().splitlines()
        detail = message[-1] if message else f"退出码 {result.returncode}"
        raise ValueError(f"chdman {command} 失败：{detail}")
    return result.stdout


def dvd_data_sha1(binary, path):
    info = run_chdman(binary, "info", "-i", path)
    digest = re.search(r"^Data SHA1:\s*([0-9a-f]{40})\s*$", info, re.MULTILINE | re.IGNORECASE)
    if "Tag='DVD '" not in info or not digest:
        raise ValueError(f"chdman 未识别出带 DVD 元数据和数据 SHA-1 的 CHD：{path}")
    return digest[1].lower()


def installed_disc_matches(binary, target, source_sha1, chd_specs, maximum):
    if not target.is_file():
        return False
    try:
        if dvd_data_sha1(binary, target) != source_sha1:
            return False
        if chd_specs is not None:
            with target.open("rb") as installed:
                hashes = rom_sync.read_hashes(installed, maximum)
            if not any(spec["extension"] == "chd" and rom_sync.verified(hashes, spec) for spec in chd_specs):
                return False
        run_chdman(binary, "verify", "-i", target)
    except (OSError, ValueError):
        return False
    return True


@contextmanager
def prepare_dvd_update(args, platform, target):
    source = args.file
    if platform != "ps2" or source.suffix.lower() not in {".iso", ".zip"} or target.suffix.lower() != ".chd":
        raise ValueError("--chdman 适用于将 PS2 DVD ISO 或含 ISO 的 ZIP 更新到 JSONDB 的 .chd 路径")
    if not re.search(r"\bcreatedvd\s+\[options\]", run_chdman(args.chdman, "help", "createdvd")):
        raise ValueError(f"此版本的 chdman 不支持 createdvd，请指定支持该命令的版本：{args.chdman}")
    maximum = args.max_mib * rom_sync.BUFFER_SIZE
    _, game, _ = rom_sync.json_target(args)
    specs = rom_sync.update_specs(args, platform, game)
    with rom_sync.local_roms(source, {"iso"}) as assets:
        verified = []
        candidates = []
        for asset in assets:
            if not 17 * 2048 <= asset.size <= maximum or asset.size % 2048:
                continue
            with asset.open_source() as image:
                image.seek(16 * 2048)
                if image.read(7)[1:] != b"CD001\x01":
                    continue
                image.seek(0)
                hashes = rom_sync.read_hashes(image, asset.size)
            if hashes["size"] != asset.size:
                raise ValueError(f"ISO 在读取期间发生变化：{asset.label}")
            if specs and any(spec["extension"] == "iso" and rom_sync.verified(hashes, spec) for spec in specs):
                verified.append((asset, hashes))
            elif specs is None or any(spec["extension"] == "chd" for spec in specs):
                candidates.append((asset, hashes))
        matches = verified or candidates
        if len(matches) != 1:
            raise ValueError(f"找到 {len(matches)} 个符合大小、ISO 9660 和校验要求的 DVD ISO，请确认来源")
        asset, source_hashes = matches[0]
        verified_iso = bool(verified)
        print(f"[{'转换目标' if args.apply else '预览'}] PS2 DVD：{asset.label} → {target}")
        if not args.apply:
            yield None, verified_iso
            return

        if installed_disc_matches(args.chdman, target, source_hashes["sha1"],
                                  None if verified_iso else specs, maximum):
            print(f"[已是相同光盘内容] {target}")
            yield None, verified_iso
            return

        with tempfile.TemporaryDirectory(prefix="tf-updater-ps2-") as temporary:
            iso = source
            if asset.archived:
                iso = Path(temporary) / "source.iso"
                with asset.open_source() as image, iso.open("xb") as extracted:
                    if rom_sync.read_hashes(image, asset.size, extracted) != source_hashes:
                        raise ValueError("ZIP 中的 ISO 在解压期间发生变化")
            output = Path(temporary) / "disc.chd"
            run_chdman(args.chdman, "createdvd", "-i", iso, "-o", output)
            run_chdman(args.chdman, "verify", "-i", output)
            if dvd_data_sha1(args.chdman, output) != source_hashes["sha1"]:
                raise ValueError("转换后的 CHD 数据 SHA-1 与来源 ISO 不一致")
            print(f"[CHD 已校验] Data SHA-1 {source_hashes['sha1']}")
            yield output, verified_iso
