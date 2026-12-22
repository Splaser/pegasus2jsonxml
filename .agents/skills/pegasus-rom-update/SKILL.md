---
name: pegasus-rom-update
description: 在 pegasus2jsonxml 用 Python CLI 排查 EmuGIF 汉化、预览或写入 TF 卡 ROM、维护 Pegasus 和 JSONDB、补媒体并验证 NAS 备份。用于用户指定旧流程、下载完成后的导入或 MCP 不可用时。
---

# Pegasus 游戏更新

在仓库根目录运行。读取 `AGENTS.md`、存在时的 `AGENTS.local.md`，以及 `tf_updater.json` 的路径和平台映射。相对配置路径以配置文件所在目录为准。下面的命令使用 `py -3 -X utf8 tf_updater.py`，如需另选配置或清单，将 `--config`、`--catalog` 放在子命令前。完整参数见 [项目说明](../../../readme.md)。

## 先确认目标

- 对照卡上 `metadata.pegasus.txt`、实际 ROM 及 JSONDB，确认已有条目的唯一归属。平台目录名与站点代码可能不同，例如 `PS1 → ps`、`SFC → snes`、`SS → ss`。NAS 路径单独核对，沿用已有的匹配文件名。
- 源优先用用户指定的下载，其次用 EmuGIF 的发布资源。核对平台、标题、语言、版本、变体和盘号，能取得公开校验值时比对。CHD 执行 `chdman verify`，必要时从盘内启动信息确认序列号。目录名和文件名只作线索。如果可验证游戏身份但没有发布校验值，记录验证边界，避免用另一发行版的 ID 或哈希冒充。补丁缺少准确底包就跳过。
- 用对应子命令先跑预览。涉及多个游戏或盘时，先确认整批对应关系。用户仅要求排查、预览或卡未挂载时，保留候选和原因供后续使用。

## 按实际目标选择命令

| 任务 | 子命令与用法 |
| --- | --- |
| 已有单游戏原位换版 | `update-json <jsondb> <条目ID> <ROM> --emugif-id <发布ID>`。独立 ROM 确认过身份和完整性但缺发布哈希时，可用 `--unverified`。PS2 DVD ISO 转到已有 CHD 目标时可加 `--chdman <exe>`，按文件大小调整 `--max-mib`。转换要通过 CHD 完整性校验并比对原 ISO 与 CHD 的光盘数据 SHA-1。 |
| 按平台批量覆盖 | `update-folder <机种目录> --from-dir <下载目录>`。按需先刷新该机种的清单，仅应用预览中已确认的一致发布分支。 |
| 新增游戏 | `update --platform <站点代码> --id <发布ID> --from-file <ROM>`。写入时带上 `--scrape --verify --sync-resource`。用 `--details <JSON>` 按 ID 补标题、简介和刮削名。源没有可用站点记录时，可使用独立的本次导入清单，以本地来源标注并绑定已校验文件。 |
| 补媒体 | `scrape <站点代码> <ROM相对路径>`。同名歧义时用已核对的 ScreenScraper 游戏 ID。保存可取得的封面、Logo、截图和视频。 |
| 只做验证或补 NAS | `verify <站点代码> --game <Pegasus标题> --check-jsondb`；单补 NAS 用 `backup <站点代码> --game <Pegasus标题>`。新条目验媒体时加 `--require-media`。 |

写操作在预览核对后使用 `--apply`。已有多碟按 JSONDB 的准确 `--rom-path` 逐盘定位，先准备并校验整组。新增多碟用 M3U 指向全部光盘，按盘序写入 Pegasus，NAS 同步时连同 M3U 回读。使用项目现有多碟流程和库函数处理 CLI 尚未覆盖的格式。PSP 可保留 ISO。

## 完成和恢复

- 复核源和预览结果后才写入。原位换版回读卡上的 ROM、校验 JSONDB 记录。新增条目查重并回读 Pegasus、ROM、媒体路径及 Resource 中对应条目。只有需要重新导出时才从 Resource 刷新 JSONDB，避免把局部换版扩大为库重建。
- NAS 使用 `nas_root` 和 `nas_folders`，需要时可传 `--nas-folder <代码=目录>`。卡上校验成功后同步并回读备份的字节哈希。刮削或复制失败时，先检查实际写入，再补做失败的阶段。重复执行前核对现有条目及文件，避免另建条目或误覆盖其他版本。
- 两边均通过且已有清理授权时，只删除本次的准确源文件、转换副本、临时日志及因此变空的批次目录。确认清理结果。失败、未导入和仍在下载的文件留在本机。报告每个游戏对应的卡和备份路径、校验状态与设备启动测试范围。
