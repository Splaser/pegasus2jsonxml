#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
把某个平台的 Pegasus metadata 导出为 jsondb/{key}.json
"""

from __future__ import annotations
import hashlib
import os
import json
import re
from pathlib import Path, PurePosixPath

from typing import Dict, List, Optional

from pegasus_alias_rewrite import rewrite_json_obj

from .metadata_scanner import default_game_assets, parse_pegasus_metadata, extract_libretro_core, normalize_launch_block
from .rom_scanner import HEADER_BYTES, RomHasher

GAME_PASSTHROUGH_FIELDS = (
    "publisher",
    "release",
    "players",
    "genre",
    "genres",
    "x_scrapername",
)


MEDIA_FILENAMES = {
    "box_front": ("boxfront.png", "boxfront.jpg", "box_front.png", "box_front.jpg", "boxart2d.png", "boxart2d.jpg"),
    "logo": ("logo.png", "logo.jpg", "wheel.png", "wheel.jpg"),
    "video": ("video.mp4", "video.webm", "video.avi"),
}
DISC_SUFFIX = re.compile(r"\s*(?:\(disc\s+[a-z0-9]+\)|disc\s+[a-z0-9]+)$", re.IGNORECASE)


def _media_candidates(game: Dict) -> List[str]:
    roms = game.get("roms") or [game.get("file")]
    paths = [PurePosixPath(rom.replace("\\", "/")) for rom in roms if rom]
    names = [path.stem for path in paths]
    if len(paths) > 1:
        group_names = {DISC_SUFFIX.sub("", path.stem).strip() for path in paths}
        if len(group_names) == 1 and group_names != {paths[0].stem}:
            names.extend(group_names)
        parents = {path.parts[0] if len(path.parts) > 1 else "" for path in paths}
        if len(parents) == 1:
            names.extend(parents)
    names.append(game.get("game"))
    return list(dict.fromkeys(name for name in names if name))


def _resolve_game_assets(game: Dict, media_dirs: Dict[str, Path] | None) -> Dict:
    configured = game.get("assets") or {}
    if media_dirs is None:
        return configured or default_game_assets(game)

    found: Dict = {}
    for name in _media_candidates(game):
        folder = media_dirs.get(name.casefold())
        if not folder:
            continue
        files = {entry.name.casefold(): entry.name for entry in sorted(folder.iterdir()) if entry.is_file()}
        for key, filenames in MEDIA_FILENAMES.items():
            for filename in filenames:
                if filename in files:
                    found.setdefault(key, f"media/{folder.name}/{files[filename]}")
                    break

    for key, value in configured.items():
        parts = PurePosixPath(value.replace("\\", "/")).parts
        if len(parts) < 3 or parts[0].casefold() != "media" or ".." in parts:
            found[key] = value
            continue
        folder = media_dirs.get(parts[1].casefold())
        if folder and folder.joinpath(*parts[2:]).is_file():
            # Keep the configured location; the directory listing supplies its actual spelling.
            parent = folder.joinpath(*parts[2:-1])
            filename = next((item.name for item in parent.iterdir()
                             if item.is_file() and item.name.casefold() == parts[-1].casefold()), parts[-1])
            found[key] = PurePosixPath("media", folder.name, *parts[2:-1], filename).as_posix()
        elif key not in found:
            found[key] = value
    return found


def _build_game_json(
    game: Dict,
    header: Dict,
    platform: str,
    rom_root: Optional[str] = None,
    hasher: Optional[RomHasher] = None,
    media_dirs: Dict[str, Path] | None = None,
) -> Dict:
    """把解析出的 game dict 转成最终 JSON schema."""

    title = game.get("game")
    file_name = game.get("file")

    data = {
        "game": title,
        "file": file_name,
        "roms": game.get("roms", []),
    }

    # ---- sort_by / developer / description / assets ----
    if game.get("sort_by") is not None:
        data["sort_by"] = game["sort_by"]

    if game.get("developer"):
        data["developer"] = game["developer"]

    if game.get("description"):
        data["description"] = game["description"]

    for field in GAME_PASSTHROUGH_FIELDS:
        if game.get(field) is not None:
            data[field] = game[field]

    assets = _resolve_game_assets(game, media_dirs)
    if assets or media_dirs is not None:
        data["assets"] = assets

    # =====================================================
    # 🔥 新增: canonical_name（短期先等于 game）
    # =====================================================
    data["canonical_name"] = title or ""

    # =====================================================
    # 🔥 新增: 游戏唯一 ID（platform + file 的 sha256 截断）
    # =====================================================
    sig_source = f"{platform}:{file_name}".encode("utf-8")
    digest = hashlib.sha256(sig_source).hexdigest()
    # 截为 16 字符，更优雅；你要 full hash 也可以另外输出
    data["id"] = f"{platform}_{digest[:16]}"

    # =====================================================
    # 🔥 per-game launch override（保持你原有逻辑）
    # =====================================================
    game_launch = game.get("launch_block")
    default_launch = header.get("launch_block")
    game_launch_str = (game_launch or "").strip()

    # 情况 A：游戏有 override → 写 launch_override + launch_info
    if game_launch_str and game_launch_str != default_launch:
        data["launch_override"] = game_launch

        info = normalize_launch_block(game_launch_str)
        data["launch_info"] = info

        core = info.get("core")
        if core:
            data["core_override"] = core


    rom_hashes = []
    for rom_path in game.get("roms", []):
        full_path = Path(rom_root) / rom_path if rom_root else None
        if full_path is not None and full_path.is_file() and hasher is not None:
            size, sha256_full, md5_header = hasher.hash_rom(full_path)
            rom_hashes.append({
                "rom_rel": rom_path,
                "exists": True,
                "size": size,
                "sha256_full": sha256_full,
                "md5_header": md5_header,
                "header_bytes": HEADER_BYTES,
            })
        else:
            rom_hashes.append({
                "rom_rel": rom_path,
                "exists": False,
                "size": None,
                "sha256_full": None,
                "md5_header": None,
                "header_bytes": HEADER_BYTES,
            })

    if rom_hashes:
        data["rom_hashes"] = rom_hashes
            
    return data

def export_platform_to_json(
    key: str,
    platform_name: str,
    meta_path: str,
    out_root: str = "jsondb",
    rom_root: str | None = None,
    rewrite_aliases: bool = True,
    media_root: str | Path | None = None,
) -> str:
    """
    读取 `meta_path`，生成 jsondb/{key}.json，返回输出文件路径。
    """
    header, games = parse_pegasus_metadata(meta_path, infer_assets=False)
    media_dir = (Path(media_root) if media_root is not None else Path(meta_path).parent) / "media"
    media_dirs = (
        {entry.name.casefold(): entry for entry in sorted(media_dir.iterdir()) if entry.is_dir()}
        if media_dir.is_dir() else None
    )


    hasher = RomHasher(header_bytes=HEADER_BYTES) if rom_root else None
    if not os.path.exists(out_root):
        os.makedirs(out_root, exist_ok=True)

    out_path = os.path.join(out_root, f"{key}.json")

    # export_to_json.py 里：
    ignore_files = header.get("ignore_files")
    if ignore_files is None:
        # 兼容老写法 ignore_file: xxx
        single = header.get("ignore_file")
        if isinstance(single, str) and single.strip():
            ignore_files = [single.strip()]
        else:
            ignore_files = []

    payload = {
        "schema_version": 1,
        "platform": platform_name,
        "collection": header.get("collection") or platform_name,
        "shortname": header.get("shortname"),
        "assets_base": "media",  # 新增：约定所有媒体路径都在 media/ 下
        "default_sort_by": header.get("default_sort_by"),
        "launch_block": header.get("launch_block"),
        "ignore_files": ignore_files,
        "extensions": header.get("extensions", []),
        # 可以按需暴露更多 header 字段
        "games": [
            _build_game_json(
                g,
                header,
                platform_name,
                rom_root=rom_root,
                hasher=hasher,
                media_dirs=media_dirs,
            )
            for g in games
        ],
        
    }

    default_launch = (
        header.get("launch")
        or header.get("launch_block")
        or header.get("default_launch")
    )
    
    default_launch_info = normalize_launch_block(default_launch) if default_launch else {}

    payload["default_launch_info"] = default_launch_info
    payload["default_core"] = default_launch_info.get("core")

    # 从原始 launch 文本里再试一次提取 core（兼容老写法）
    default_core = extract_libretro_core(default_launch) if default_launch else None
    if default_core:
        payload["default_core"] = default_core

    # ------- 新增：平台元信息 platform_key / platform_type -------
    payload["platform_key"] = key

    plat_key_lower = (key or "").lower()
    collection_lower = str(header.get("collection") or "").lower()

    # 推断一个简洁的 platform_type，后续 exporter 可以直接 switch
    if plat_key_lower in ("ps2", "playstation2") or "ps2" in collection_lower:
        kind = default_launch_info.get("kind")
        emulator = default_launch_info.get("emulator")
        if kind == "android_am" and emulator in ("aethersx2_android", "nethersx2_android"):
            platform_type = "ps2_android_aethersx2"
        else:
            platform_type = "ps2"
    else:
        # 其他平台先简单兜底
        platform_type = plat_key_lower or (collection_lower or "unknown")

    payload["platform_type"] = platform_type

    # Pegasus -> JSONDB 默认即完成 RetroArch Android core alias 清洗，
    # 避免导入后还必须额外运行 pegasus_alias_rewrite.py 才得到规范数据。
    if rewrite_aliases:
        rewrite_json_obj(payload)

    # ------- 写盘 -------
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    return out_path


