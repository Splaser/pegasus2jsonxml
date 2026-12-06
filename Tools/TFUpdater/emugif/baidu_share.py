"""List files in a public Baidu Netdisk share using its extraction code."""

import json
import re
import time
from collections import deque
from dataclasses import dataclass
from http.cookiejar import CookieJar
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener


ORIGIN = "https://pan.baidu.com"
PAGE_SIZE = 100
COMMON_QUERY = {"channel": "chunlei", "web": 1, "app_id": 250528}
ROM_SUFFIXES = frozenset("""
    .zip .7z .rar .iso .chd .cue .bin .pbp .cdi .gdi .img .cso .rvz .wbfs
    .sfc .smc .nes .unf .unif .fds .gb .gbc .gba .nds .3ds .cci .pce .md .gen .smd
    .ngc .ngp .z64 .n64 .v64 .ws .wsc .sms .gg
""".split())


@dataclass(frozen=True)
class ShareFile:
    path: str
    size: int


def parse_share(url):
    parsed = urlsplit(url)
    match = re.fullmatch(r"/s/1([A-Za-z0-9_-]+)/?", parsed.path)
    if parsed.scheme != "https" or parsed.netloc.lower() != "pan.baidu.com" or not match:
        raise ValueError("请输入 https://pan.baidu.com/s/… 形式的百度网盘分享链接")
    pwd = parse_qs(parsed.query).get("pwd", [""])[0]
    return match[1], pwd


class BaiduShare:
    def __init__(self, url, *, password=None):
        self.short_url, embedded_password = parse_share(url)
        self.url = f"{ORIGIN}/s/1{self.short_url}"
        self.opener = build_opener(HTTPCookieProcessor(CookieJar()))
        self.headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
            "Referer": self.url,
            "X-Requested-With": "XMLHttpRequest",
        }
        password = password if password is not None else embedded_password
        if password:
            # Visiting the share initializes the anonymous session for extraction-code verification.
            with self.opener.open(Request(self.url, headers=self.headers), timeout=20):
                pass
            self.request(
                "/share/verify", {"surl": self.short_url},
                {"pwd": password, "vcode": "", "vcode_str": ""},
            )

    def request(self, endpoint, query, form=None):
        url = f"{ORIGIN}{endpoint}?{urlencode(COMMON_QUERY | query)}"
        payload = urlencode(form).encode("ascii") if form is not None else None
        with self.opener.open(Request(url, data=payload, headers=self.headers), timeout=20) as response:
            result = json.load(response)
        if not isinstance(result, dict) or "errno" not in result:
            raise ValueError("百度网盘返回了无法识别的响应")
        if str(result["errno"]) != "0":
            operation = "提取码验证" if form is not None else "列目录"
            raise ValueError(f"百度网盘{operation}失败，错误码 {result['errno']}")
        return result

    def list_page(self, directory, page):
        scope = {"root": 1} if directory is None else {"dir": directory}
        response = self.request("/share/list", {
            "shorturl": self.short_url, "page": page, "num": PAGE_SIZE,
            "order": "name", "desc": 0, **scope,
        })
        entries = response.get("list")
        if not isinstance(entries, list):
            raise ValueError("百度网盘没有返回目录列表")
        return entries


def find_files(share, *, suffixes=ROM_SUFFIXES, match=(), max_requests=100):
    directories = deque([None])
    visited = {None}
    terms = tuple(term.casefold() for term in match)
    files = {}
    requests = 0
    while directories:
        directory = directories.popleft()
        seen = set()
        page = 1
        while True:
            if requests >= max_requests:
                raise ValueError(f"已达到每个分享的 {max_requests} 次目录请求上限，可用 --max-requests 调整")
            if requests:
                time.sleep(0.25)
            entries = share.list_page(directory, page)
            requests += 1
            fresh = False
            for entry in entries:
                path = entry.get("path") if isinstance(entry, dict) else None
                if not isinstance(path, str) or not path.startswith("/"):
                    raise ValueError("百度网盘返回了无效的文件路径")
                if path in seen:
                    continue
                seen.add(path)
                fresh = True
                if str(entry.get("isdir")) == "1":
                    if path not in visited:
                        directories.append(path)
                        visited.add(path)
                    continue
                suffix = PurePosixPath(path).suffix.casefold()
                if suffix in suffixes and all(term in path.casefold() for term in terms):
                    try:
                        size = int(entry["size"])
                    except (KeyError, TypeError, ValueError):
                        raise ValueError(f"百度网盘返回的文件大小无效：{path}") from None
                    if size < 0:
                        raise ValueError(f"百度网盘返回的文件大小无效：{path}")
                    files[path] = ShareFile(path, size)
            if len(entries) < PAGE_SIZE:
                break
            if not fresh:
                raise ValueError("百度网盘重复返回了上一页，无法继续遍历")
            page += 1
    return sorted(files.values(), key=lambda item: item.path.casefold())
