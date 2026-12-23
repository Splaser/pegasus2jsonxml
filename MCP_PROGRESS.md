# MCP 开发进度

当前优先完成已有游戏的单机种批量换版。MCP 通过本地 stdio 复用 Python 更新器。安装和配置见 [README](readme.md#本地-mcp-游戏换版)。

## 已完成

| 功能 | 当前范围 |
| --- | --- |
| 单游戏预览 | `preview_rom_update` 用 JSONDB 条目、已下载的 ROM 或 ZIP 及 EmuGIF ID 生成计划。 |
| 按机种预览 | `preview_platform_update` 支持 SFC、GBA、PS1、PS2。从配置的下载目录识别本地文件，沿用 `update-folder` 的排除项、指定版本和同发布分支匹配规则。可限定下载子目录。 |
| 按计划执行 | `apply_rom_update` 接受单游戏或单机种计划。加锁后复核源、目标和配置，保留原 ROM 路径及 Pegasus 条目，更新并回读 JSONDB 校验记录。 |
| 多盘与备份 | 先校验并暂存同一游戏待替换的盘。配置了 NAS 时，TF 卡回读通过后同步 ROM 和已有 M3U，并回读备份。替换、回读或备份失败时暂停后续游戏并报告完成数量。 |
| 补做备份 | `backup_roms` 按平台和 Pegasus 标题重新校验卡和 JSONDB，预览或单独同步到 NAS。CLI 批量换版遇到备份失败也会停批。 |
| 缺少新版文件 | 本地批量预览会列出同分支最新版的缺失来源，保留已备齐版本的可执行计划。 |
| 输出 | 工具返回一条 JSON 摘要。逐条匹配结果、跳过原因和错误详情保存在本机日志。计划在当前 MCP 会话有效。 |

## 验证

- 61 项自动测试通过。使用 MCP Python SDK 通过 stdio 跑通单游戏和 GBA 批量预览、执行及单独补备份。
- 临时目录覆盖了同发布分支选版、预览后文件变化、缺盘跳过、M3U 和盘文件同步，以及 NAS 失败后停止后续游戏。
- 使用实际 `chdman` 和临时 PS2 双盘镜像验证，损坏 CHD 在该组写卡前被拦截，正常镜像及 M3U 在模拟 TF 卡和 NAS 目录回读通过。
- 实体 TF 卡、真实 NAS 和掌机启动尚待验证。

## 下一步

1. 用实卡跑一轮单机种批量更新，确认 Pegasus 启动和实际 NAS 回读。
2. 补齐卡上部分写入后从 MCP 恢复的入口。当前可重新预览剩余 ROM，已完成写卡的游戏可单独补做 NAS 备份。
3. 增加 EmuGIF 发布查询、候选版本比较和独立刷新入口。新增条目、刮削、Pegasus 字段编辑及 ISO 转 CHD 后续接入 MCP，现阶段用 [Python CLI 兜底流程](.agents/skills/pegasus-rom-update/SKILL.md)。
