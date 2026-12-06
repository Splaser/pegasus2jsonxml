"""Download a file in the user's authorized Baidu Netdisk through aria2."""

import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
import zipfile
import zlib
from pathlib import PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from uuid import uuid4


API = "https://pan.baidu.com/rest/2.0/xpan/"
BAIDU_AGENT = "pan.baidu.com"
CHUNK_SIZE = 1024 * 1024


def netdisk_json(endpoint, token, **query):
    url = API + endpoint + "?" + urlencode(dict(query, access_token=token))
    try:
        with urlopen(Request(url, headers={"User-Agent": BAIDU_AGENT}), timeout=30) as response:
            result = json.load(response)
    except HTTPError as error:
        raise ValueError(f"百度网盘开放 API 返回 HTTP {error.code}") from None
    except (URLError, OSError, ValueError):
        raise ValueError("百度网盘开放 API 请求失败或响应格式有误") from None
    if not isinstance(result, dict) or "errno" not in result:
        raise ValueError("无法识别百度网盘开放 API 的响应")
    if str(result["errno"]) != "0":
        code = str(result["errno"])
        if code in {"-6", "111"}:
            raise ValueError("百度网盘授权失效或缺少网盘权限，请在本机更新 BAIDU_ACCESS_TOKEN")
        if not re.fullmatch(r"-?\d+", code):
            code = "未知"
        raise ValueError(f"百度网盘开放 API 返回错误码 {code}")
    return result


def file_id(cloud_path, token):
    path = PurePosixPath(cloud_path)
    if not path.is_absolute() or path.anchor != "/" or not path.name or ".." in path.parts:
        raise ValueError("请提供「我的网盘」中以 / 开头的准确文件路径")
    limit = 100
    start = 0
    seen = set()
    while True:
        result = netdisk_json("file", token, method="list", dir=str(path.parent), start=start, limit=limit)
        entries = result.get("list", [])
        for entry in entries:
            if entry.get("path") == str(path) and str(entry.get("isdir")) == "0":
                return int(entry["fs_id"])
        start += len(entries)
        if len(entries) < limit:
            raise ValueError(f"授权网盘中找不到文件：{path}")
        paths = {entry.get("path") for entry in entries}
        if paths <= seen:
            raise ValueError("百度网盘重复返回上一页，无法继续查找文件")
        seen.update(paths)


def authorized_dlink(value, token):
    parts = urlsplit(value)
    host = parts.hostname or ""
    if not (
        parts.scheme == "https" and not parts.username and not parts.password
        and (host == "pan.baidu.com" or host.endswith((".baidu.com", ".baidupcs.com")))
    ) or any(char.isspace() for char in value):
        raise ValueError("百度网盘返回的下载域名或链接格式不符合预期")
    # Preserve the original query spelling, since the URL may already be signed.
    query = parts.query
    if not any(name == "access_token" for name, _ in parse_qsl(query)):
        credential = urlencode({"access_token": token})
        query = f"{query}&{credential}" if query else credential
    return urlunsplit(parts._replace(query=query, fragment=""))


def verify_file(path, size, md5, *, check_zip=False):
    if not path.is_file() or path.stat().st_size != size:
        return False
    if not md5:
        if not check_zip:
            return True
        try:
            with zipfile.ZipFile(path) as archive:
                return bool(archive.infolist()) and archive.testzip() is None
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error):
            return False
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as stream:
        while block := stream.read(CHUNK_SIZE):
            digest.update(block)
    return digest.hexdigest() == md5


def download_via_aria2(binary, url, target, *, size, md5="", identity):
    check_zip = not md5 and target.suffix.casefold() == ".zip"
    if target.exists():
        if verify_file(target, size, md5, check_zip=check_zip):
            return False
        raise FileExistsError(f"本地已有同名文件，大小或校验值不同：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    pending = target.with_name(f".baidu-{identity}.part")
    lock = pending.with_suffix(".lock")
    handle = lock.open("xb")
    try:
        control = pending.with_name(f"{pending.name}.aria2")
        if ((md5 or check_zip) and not control.exists() and pending.is_file()
                and pending.stat().st_size == size and not verify_file(pending, size, md5, check_zip=check_zip)):
            bad_attempt = pending.with_name(f"{pending.name}.{uuid4().hex[:8]}.invalid")
            pending.replace(bad_attempt)
        work = f"{url}\n  out={pending.name}\n"
        result = subprocess.run(
            [binary, "--no-conf=true", "--input-file=-", f"--dir={target.parent}",
             f"--user-agent={BAIDU_AGENT}", "--continue=true", "--auto-file-renaming=false",
             "--follow-torrent=false", "--follow-metalink=false", "--summary-interval=0",
             "--connect-timeout=20", "--timeout=60", "--max-tries=3"],
            input=work.encode("utf-8"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(f"aria2 下载失败（退出码 {result.returncode}），可重试继续下载")
        if not verify_file(pending, size, md5, check_zip=check_zip):
            raise ValueError("aria2 下载文件未通过大小、MD5 或 ZIP 完整性校验")
        if os.name == "nt":
            pending.rename(target)
        else:
            os.link(pending, target)
            pending.unlink()
        control.unlink(missing_ok=True)
        control.with_name(f"{control.name}__temp").unlink(missing_ok=True)
    finally:
        handle.close()
        lock.unlink(missing_ok=True)
    return True


def download_baidu(args):
    token = os.environ.get("BAIDU_ACCESS_TOKEN", "").strip()
    if not token and sys.stdin.isatty():
        token = getpass.getpass("百度网盘 OAuth access token（不回显）：").strip()
    if not token:
        raise ValueError("请在本机设置 BAIDU_ACCESS_TOKEN，或在交互式终端中输入")
    identifier = args.fs_id if args.fs_id else file_id(args.path, token)
    result = netdisk_json("multimedia", token, method="filemetas", fsids=json.dumps([identifier]), dlink=1)
    item = next((row for row in result.get("list", []) if str(row.get("fs_id")) == str(identifier)), None)
    if not item or str(item.get("isdir", 0)) != "0" or not item.get("dlink"):
        raise ValueError("百度网盘未给这个文件返回授权下载地址")
    name = PurePosixPath(item.get("path") or "").name or item.get("server_filename") or item.get("filename")
    if (not name or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name.endswith((" ", "."))
            or re.match(r"^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])(?:\.|$)", name, re.I)):
        raise ValueError("百度网盘返回的文件名无法安全保存到本地")
    size = int(item.get("size", 0))
    if size <= 0:
        raise ValueError("网盘文件大小无效")
    md5 = str(item.get("md5") or "").lower()
    if md5 and not re.fullmatch(r"[0-9a-f]{32}", md5):
        md5 = ""
        verification = "大小和 ZIP 完整性" if name.lower().endswith(".zip") else "大小"
        print(f"[校验] 百度网盘返回的 MD5 字段格式不标准，将校验{verification}", flush=True)
    target = args.out_dir.resolve() / name
    print(f"[aria2 下载] {name} ({size:,} 字节)", flush=True)
    created = download_via_aria2(
        args.aria2, authorized_dlink(item["dlink"], token), target, size=size, md5=md5, identity=identifier,
    )
    print(f"[{'已下载并校验' if created else '已存在'}] {target}")
