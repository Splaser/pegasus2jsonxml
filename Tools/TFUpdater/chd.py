import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .emugif import rom_sync


def run_chdman(binary, command, *arguments):
    try:
        result = subprocess.run([str(binary), command, *map(str, arguments)], capture_output=True,
                                text=True, errors="replace", check=False)
    except OSError as error:
        raise ValueError(f"无法运行 chdman：{binary}（{error}）") from error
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
    if platform != "ps2" or source.suffix.lower() != ".iso" or target.suffix.lower() != ".chd":
        raise ValueError("--chdman 适用于将 PS2 DVD 的 .iso 更新到现有 JSONDB 的 .chd 路径")
    if not re.search(r"\bcreatedvd\s+\[options\]", run_chdman(args.chdman, "help", "createdvd")):
        raise ValueError(f"此版本的 chdman 不支持 createdvd，请指定支持该命令的版本：{args.chdman}")
    maximum = args.max_mib * rom_sync.BUFFER_SIZE
    size = source.stat().st_size
    if not 17 * 2048 <= size <= maximum or size % 2048:
        raise ValueError(f"ISO 大小异常或超过 --max-mib：{source}")
    with source.open("rb") as image:
        image.seek(16 * 2048)
        if image.read(7)[1:] != b"CD001\x01":
            raise ValueError(f"来源缺少 ISO 9660 卷描述符：{source}")
        image.seek(0)
        source_hashes = rom_sync.read_hashes(image, maximum)
    if source_hashes["size"] != size:
        raise ValueError(f"ISO 在读取期间发生变化：{source}")

    specs = rom_sync.update_specs(args, platform)
    verified_iso = bool(specs and any(spec["extension"] == "iso" and rom_sync.verified(source_hashes, spec)
                                       for spec in specs))
    if specs is not None and not verified_iso and not any(spec["extension"] == "chd" for spec in specs):
        raise ValueError("ISO 与 EmuGIF 校验记录不符")
    print(f"[{'转换目标' if args.apply else '预览'}] PS2 DVD：{source} → {target}")
    if not args.apply:
        yield None, verified_iso
        return

    if installed_disc_matches(args.chdman, target, source_hashes["sha1"],
                              None if verified_iso else specs, maximum):
        print(f"[已是相同光盘内容] {target}")
        yield None, verified_iso
        return

    with tempfile.TemporaryDirectory(prefix="tf-updater-ps2-") as temporary:
        output = Path(temporary) / "disc.chd"
        run_chdman(args.chdman, "createdvd", "-i", source, "-o", output)
        run_chdman(args.chdman, "verify", "-i", output)
        if dvd_data_sha1(args.chdman, output) != source_hashes["sha1"]:
            raise ValueError("转换后的 CHD 数据 SHA-1 与来源 ISO 不一致")
        print(f"[CHD 已校验] Data SHA-1 {source_hashes['sha1']}")
        yield output, verified_iso
