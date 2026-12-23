# Pegasus2JSONXML

Pegasus2JSONXML 用于维护复古掌机和 Android 前端的 ROM 库。项目以本地 `jsondb` 为中心，支持在 Pegasus、TF 卡和其他前端之间转换游戏列表、启动配置和媒体，也能导入新 ROM 或替换卡上的指定版本。

## 功能一览

| 任务 | 入口 | 当前支持 |
| --- | --- | --- |
| 把卡上的 Pegasus 列表导入 JSONDB | `get_meta_from_tf.ps1`、`main.py` | 从 TF 卡同步到 `Resource`，生成 JSON、规范化 RetroArch core alias，并按实际媒体修正资源路径 |
| 导出或写回前端配置 | `main.py`、`write_metadata_to_tf.py` | Pegasus 配置、Daijisho XML 和封面、ES-DE 列表和媒体、RetroArch 单游戏 override |
| 导入新游戏和补媒体 | `tf_updater.py update`、`scrape` | 按 EmuGIF 清单下载 HTTPS 直链或识别已下载的 ROM，登记 Pegasus 和 JSONDB，可通过 ScreenScraper 补媒体 |
| 校验 TF 卡上的 Pegasus 游戏 | `tf_updater.py verify` | 只读检查启动参数、ROM 和 M3U 路径、媒体引用，也可回读并与 JSONDB 核对 |
| 备份卡上的 ROM 到 NAS | `tf_updater.py backup` | 校验选定游戏后保留平台内相对路径，同步 ROM 和 M3U，并回读校验 |
| 替换现有条目的 ROM | `tf_updater.py update-json` | SFC、GBA、PS1、PS2。按 JSONDB 的游戏条目和原路径写回 |
| 批量换版一个机种目录 | `tf_updater.py update-folder` | SFC、GBA、PS1、PS2。校验卡上版本并按发布分支匹配，也支持用 JSONDB ID 指定版本 |
| 检查和维护本地库 | `scan_ignore_files.py`、`scan_missing_media.py`、`set_core_override.py`、`Tools/PS2Rename/` | 检查误入忽略列表的游戏和缺失媒体，修改 core，辅助 PS2 ROM 和媒体重命名 |

## TF 卡游戏更新器

`tf_updater.py` 把 [emugif-rom-sync](https://github.com/Splaser/emugif-rom-sync) 的 ROM 更新和 [scraper-lite](https://github.com/Splaser/scraper-lite) 的 ScreenScraper 媒体下载接到现有的 Pegasus 和 JSONDB。需要 Python 3.10 或更新版本。ROM 和列表操作使用标准库，刮削另需 `py -3 -m pip install requests`。

### TF 卡检查和修复

在 PowerShell 中指定实际盘符。默认执行只读检查。修复前请关闭正在使用该盘的程序，再从管理员 PowerShell 执行带 `-Repair` 的命令。脚本会打印文件系统检查结果和盘的脏位状态。 [Windows CHKDSK 文档](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/chkdsk)

```powershell
.\check_tf_card.ps1 -DriveLetter F
.\check_tf_card.ps1 -DriveLetter F -Repair
```

### 配置

将 `tf_updater.example.json` 复制为 `tf_updater.json`，把 `roms_root` 改为卡上 `roms` 的路径，`jsondb_dir` 指向本地 JSONDB，`resource_dir` 指向本地 Pegasus 清单目录，`backup_dir` 指向新增条目时保存旧 Pegasus 配置的位置。相对路径以配置文件的位置为准，盘符变动也可在子命令后加 `--roms-root 'G:\roms'`。卡上的机种目录需已存在。默认映射包括 `nes → FC`、`snes → SFC`、`ps → PS1`，可用 `--folder ps=psx` 覆盖这个机种的目录名。

刮削可在本地配置里加 `"screenscraper_config": "../scraper-lite/config.json"`，用原有的四项 ScreenScraper 凭据。也可在本地配置或环境变量设置 `SS_USER`、`SS_PASSWORD`、`SS_DEV_ID`、`SS_DEV_PASSWORD`。本地配置和清单由 Git 忽略。

### 新增 ROM 和补媒体

```powershell
# 刷新清单并预览。--platform / --id 均可重复
py -3 .\tf_updater.py update --refresh --pages 3 --platform gba

# 下载清单中的 HTTPS 直链并写卡，顺手补齐媒体
py -3 .\tf_updater.py update --platform gba --apply --scrape

# 从已下载的 ROM 或 ZIP 目录预览。以 DC 的 EmuGIF 条目 15413 为例
py -3 .\tf_updater.py update --from-dir 'D:\Downloads\EmuGIF' --recursive --platform dc --id 15413

# 写入 ROM、JSONDB、Pegasus 配置和媒体，校验后同步本地 Resource 清单
py -3 .\tf_updater.py update --from-dir 'D:\Downloads\EmuGIF' --recursive --platform dc --id 15413 --apply --scrape --verify --sync-resource

# 指定单个条目和文件。缺少校验值时，确认过的裸 ROM 可以加 --unverified
py -3 .\tf_updater.py update --id 19016 --from-file 'D:\Downloads\game.sfc' --apply --scrape

# 给卡上已有 ROM 补媒体，搜索时用准确名称，也可以用 --screen-id
py -3 .\tf_updater.py scrape gba 'Tetris Worlds (USA).zip' --search 'Tetris Worlds' --apply
```

`update` 默认预览，加 `--apply` 后才写卡。`--refresh` 会保存本地清单。自动直链下载会按发布记录校验单文件 ROM，网盘和论坛链接会在预览中列出。DC、SS、PS1 和 PS2 多盘发布可用 `--from-dir` 导入清单中有校验值的各盘，收齐后登记为一个游戏。DC、SS 按 EmuGIF 盘号排序，并生成首项为启动入口的 M3U。新 ROM 以 EmuGIF 条目 ID 和内容指纹区分版本。要沿用卡上已有的 ROM 路径，请使用下文的 `update-json`。

登记新游戏时，更新器会备份旧的 Pegasus 配置、追加游戏条目，并刷新对应的 JSONDB 记录和 ROM 校验值。卡上缺少 Pegasus 清单时会尝试沿用 JSONDB 的平台启动配置。`--sync-resource` 同步本次处理的条目，供以后从 `Resource` 重建 JSONDB。新增条目默认采用 EmuGIF 标题和原名，可选择传入 `--details 'D:\Downloads\details.json'` 补充标题、简介等字段，例如 `{"15413": {"game": "樱花大战1", "description": "游戏简介"}}`。

`--scrape` 会把封面、Logo、截图和视频补到卡上的游戏媒体目录，保留已有媒体，并把找到的文件路径写入 Pegasus 和 JSONDB。优先使用 EmuGIF 提供的原名或清单里已有的刮削名，按名称查找时要求同机种且只有一个同名结果。匹配不到时，可在 `tf_updater.json` 的 `screenscraper_games` 里按 EmuGIF ID 指定，例如 `"19016": {"search": "ScreenScraper 上的原名"}`，或填写 `{"id": 1234}` 使用 ScreenScraper 游戏 ID。若下载失败或缺少所需媒体，修正后可重跑同一条命令。 [Pegasus 媒体目录说明](https://pegasus-frontend.org/docs/user-guide/meta-assets/)

### 校验卡上的 Pegasus 条目

```powershell
py -3 .\tf_updater.py verify dc --game '樱花大战1' --game '樱花大战2 愿君平安' --require-media --check-jsondb
```

`--game` 使用卡上 Pegasus 的完整标题，可重复。省略时检查整个平台。脚本读取卡上的清单，检查 ROM 和媒体实际路径及大小写、M3U 盘序和启动命令中的 ROM 路径或 URI 参数。`--require-media` 要求至少有封面和 Logo，`--check-jsondb` 回读文件并核对 SHA-256。`update --verify` 对本次处理的条目做同样的检查，搭配 `--scrape` 时同时要求封面和 Logo。校验范围是挂载卡上的文件和配置，Android 上的应用安装、存储授权、模拟器兼容性和实际启动仍需设备验证。 [Pegasus 元数据文档](https://pegasus-frontend.org/docs/user-guide/meta-files/)

### 同步 NAS ROM 备份

在本地 `tf_updater.json` 加上 `"nas_root": "Z:\\myroms"` 和 `"nas_folders": {"ss": "saturn", "dc": "dreamcast", "ps": "ps1", "snes": "snes"}`，按实际挂载位置调整。NAS 的目标机种目录需已存在，未指定映射时沿用卡上的机种目录名。也可在命令行指定 `--nas-root` 和 `--nas-folder ss=saturn`。

设置后，`update --apply`、`update-json --apply` 和 `update-folder --apply` 会在卡上游戏通过 Pegasus 和 JSONDB 检查后同步 ROM。`update-folder` 遇到备份失败会暂停后续换版，汇总列出已写卡的文件、待补备份的游戏和未执行的条目。用 `backup` 指定卡上的完整 Pegasus 标题补备份，再重新预览剩余游戏。没有 NAS 的机器可省略 `nas_root`，CLI 也可用 `--no-nas` 让一次更新仅写卡。

```powershell
py -3 .\tf_updater.py backup ss --game '格兰蒂亚 PS文本移植 v1.1 [简]'
py -3 .\tf_updater.py backup ss --game '格兰蒂亚 PS文本移植 v1.1 [简]' --apply
```

同步保留平台内相对路径和文件名。多盘游戏依据 M3U 收齐所有盘，先在 NAS 暂存并校验，再发布盘文件和 M3U，最后回读核对 SHA-256 和盘文件引用。相同内容会直接校验通过，无需重写。NAS 离线或校验失败时，已成功写卡的游戏仍可通过 `backup --apply` 重试。

### 替换卡上已有游戏的 ROM

`scan --pages 3` 会抓取近期发布，按 EmuGIF ID 更新本地清单并保留已收录的旧条目。较早的发布可以扩大抓取页数，或在子命令前加 `--catalog 'D:\Downloads\ps1-catalog.json'` 使用已有清单。

```powershell
# 清单不存在或需要刷新时执行
py -3 .\tf_updater.py scan --pages 3

# 将示例 ID、游戏名和下载路径换成实际值。确认预览后再加 --apply
py -3 .\tf_updater.py update-json sfc 'JSONDB 里的游戏名' 'D:\Downloads\新版.sfc' --emugif-id 19016
py -3 .\tf_updater.py update-json sfc 'JSONDB 里的游戏名' 'D:\Downloads\新版.sfc' --emugif-id 19016 --apply
```

`update-json` 每次处理 JSONDB 中的一个 ROM 路径。可以用条目 ID 代替游戏名，多盘游戏用 `--rom-path` 传入 JSONDB 里的准确相对路径，每张盘分别执行。脚本先校验来源并完整写入临时文件，再原位替换 ROM。SFC 和 GBA 卡上的 ZIP 保留原文件名及 `.zip` 扩展名。换版后刷新本地 JSONDB 的文件大小和哈希，Pegasus 仍使用原来的启动路径。此流程不生成 ROM `.bak`。

带 `--emugif-id` 时按清单校验文件大小和校验值。若清单的 CHD SHA-1 来自文件头，校验时还要求整文件 CRC32 匹配。更新器会跳过名为 `hack` 或以 ` hack` 结尾的目录（忽略大小写）。如果同一个普通机种目录内还有改版或自行修改过的 ROM，应通过准确的游戏 ID 选定要更新的条目。

按需加 `--scrape` 补媒体，也可用 `--search` 或 `--screen-id` 指定对应的原版游戏。刮削会把已找到的媒体路径写回本地 JSONDB。多盘游戏的媒体放在游戏共用的媒体目录。

PS2 下载的是 DVD ISO 或含 DVD ISO 的 ZIP、卡上目标是 CHD 时，请使用支持 `createdvd` 的 chdman。可以用 `chdman help createdvd` 检查是否列出该命令的选项。0.289 已验证，0.251 缺少此命令。ZIP 内有多个 ISO 时，可以用 `--emugif-id` 按校验值选中对应光盘，仍有多个候选时需单独提供所选 ISO。

```powershell
py -3 .\tf_updater.py update-json ps2 'JSONDB 里的游戏名' 'D:\Downloads\新版.zip' --chdman 'D:\Tools\MAME\chdman.exe' --max-mib 8192 --unverified --apply
```

移除 `--apply` 可先预览路径。已确认发布版本且清单缺校验值时可用 `--unverified`。清单有 ISO 或 CHD 的校验记录时，用 `--emugif-id` 加条目 ID 校验。转换时会保留下载的源 ISO，并检查生成的 CHD 完整性及解压后的数据 SHA-1，再执行原路径更新。卡上的 CHD 已经包含相同且通过校验的光盘内容时会跳过转换和写卡。此选项针对 DVD ISO，CD 游戏应使用匹配的光盘轨道格式。

### 百度网盘来源

```powershell
# 按 EmuGIF ID 列出分享里的候选文件，也可直接传带提取码的分享链接
py -3 .\tf_updater.py probe-baidu --id 15493 --ext rar

# 保存到自己的网盘后，用实际路径下载到本地
py -3 .\tf_updater.py download-baidu --path '/roms/game.chd' --out-dir 'D:\Downloads\EmuGIF' --aria2 'E:\aria2\aria2c.exe'
```

`probe-baidu` 负责浏览分享目录。`download-baidu` 用 aria2 下载「我的网盘」中的已授权文件，凭据从本地环境变量 `BAIDU_ACCESS_TOKEN` 读取，交互式终端也可输入。下载后用 `update-json` 替换已有游戏，或用 `update --from-dir` 导入新游戏。

### 按目录批量更新 EasyWin ROM

```powershell
# 刷新 PS1 的 EmuGIF 清单并预览
py -3 .\tf_updater.py update-folder 'F:\roms\PS1' --refresh

# 从手动下载的目录识别 ROM 或 ZIP，先预览再覆盖
py -3 .\tf_updater.py update-folder 'F:\roms\PS1' --refresh --from-dir 'E:\Downloads'
py -3 .\tf_updater.py update-folder 'F:\roms\PS1' --from-dir 'E:\Downloads' --apply
```

目录可以写成 `PS1` 或 TF 卡上的绝对路径。用 `--refresh` 会抓取该机种的全部清单并更新本地缓存，再执行预览或写卡。需要限制刷新范围时加 `--pages`。`--from-dir` 递归扫描本地下载目录，校验匹配的文件后，只在本地已备齐的同分支版本中选择新版。省略 `--from-dir` 时，可使用 EmuGIF 的 HTTPS 直链或「我的网盘」已授权路径。

同分支最新版缺少本地文件时，预览会列出卡上匹配的 EmuGIF ID、最新发布 ID、卡上对应的 ROM 路径，以及所需文件的格式和大小。如果本地有已备齐的中间版本，仍可预览该版本的更新。没有可执行更新时会显示「新版缺少来源」。

批量更新会同时检查 Pegasus 和 JSONDB 文件路径。自动选版要求先用校验值认出卡上的版本，再按同名、语言、汉化发布者和发布日期选同一分支的新版。卡上的 CHD 如果重新压缩过，可以添加 `--chdman 'E:\retro\chdman\chdman.exe'`，用通过完整性验证的光盘 SHA-1 识别当前版本。卡上版本无法识别、清单缺少发布信息或需要指定分支时，可在本地 `tf_updater.json` 添加 `folder_updates`（与 `roms_root` 同级）。

```json
{
  "folder_updates": {
    "GBA": {
      "exclude": ["500.宝可梦 火红[简].zip"]
    },
    "PS1": {
      "releases": {
        "JSONDB里的游戏ID": {
          "emugif_id": "11753",
          "rom_paths": ["异度装甲 汉化版/Xenogears (Disc 1).chd", "异度装甲 汉化版/Xenogears (Disc 2).chd"]
        }
      }
    }
  }
}
```

`exclude` 接受 JSONDB ID、游戏名和相对路径。手动指定多盘版本时，`rom_paths` 按发布盘号列出卡上的相对路径。按需加同顺序的 `baidu_paths`，填写「我的网盘」中的文件路径。多盘文件全部校验并写入临时文件后才开始原位替换。每个 ROM 独立替换并读回校验，写卡中途遇到错误时，可按输出记录重跑。

批量运行会排除 Hack 和保护项，列出未收录、缺文件、来源不明等条目。已有 PBP 继续使用 PBP。需要把 PS2 DVD ISO 转为 CHD 时，可用现有的单游戏 `update-json --chdman` 流程。

---

## 元数据处理流程

```text
Resource / 原始 metadata.pegasus.txt
        ↓
      jsondb
        ↓
清洗 / 修复 / 规则化：
  - RetroArch Android core alias
  - platform-level launch_block
  - game-level launch_override / core_override
  - ignore-files 异常项
  - assets / media 路径规则
  - multidisc media 规则
        ↓
CanonicalMetadata / metadata.pegasus.txt
        ↓
TF 卡 roms/<平台>/metadata.pegasus.txt
```

---

## 元数据工具

### 1. Pegasus metadata → jsondb

如果 TF 卡上的 Pegasus 配置是最新的，先用 `.\get_meta_from_tf.ps1` 把它复制到 `Resource`。脚本当前读取 `F:\roms` 并覆盖对应的本地配置，换盘符时需要调整脚本内的 `$srcRoot`。再用 `main.py` 从 `Resource/<platform>/metadata.pegasus.txt` 导入 JSONDB。

```powershell
python .\main.py
# 或
python .\main.py all
```

单个平台：

```powershell
python .\main.py fbneo_act_hack
```

导入时会自动完成 RetroArch Android core alias 清洗，不再需要额外执行
`pegasus_alias_rewrite.py`。

---

### 2. jsondb → Canonical Pegasus metadata

从 JSON 反向生成规范化 Pegasus metadata：

```powershell
python .\main.py all --export-pegasus --out-root jsondb
```

如果你保留了 alias 后的独立目录，也可以：

```powershell
python .\main.py all --export-pegasus --out-root jsondb_alias
```

输出目录：

```text
CanonicalMetadata/<platform>/metadata.pegasus.txt
```

---

### 3. RetroArch Android core alias 清洗

Android 版 RetroArch 在外部 intent 启动时，直接传 `.so` 绝对路径容易出现黑屏、ANR 或 core 初始化异常。实测更稳定的方式是传 core alias：

```text
fbneo_libretro_android.so              → fbneo
mamearcade_libretro_android.so         → mamearcade
mame_libretro_android.so               → mamearcade
mednafen_saturn_libretro_android.so    → mednafen_saturn
swanstation_libretro_android.so        → swanstation
snes9x_libretro_android.so             → snes9x
fbneo_libretro_old_android             → fbneo
```

`main.py` 的新导入结果已经自动完成这一步。独立脚本保留用于修复已有
JSONDB，或检查历史数据：

```powershell
# dry-run，只看报告
python .\pegasus_alias_rewrite.py --dry-run

# 实际写出 / 覆盖配置
python .\pegasus_alias_rewrite.py
```

清洗范围包括：

```text
顶层：
  launch_block
  default_launch_info.raw
  default_launch_info.tokens
  default_launch_info.core
  default_core

单游戏：
  games[*].launch_override
  games[*].launch_info.raw
  games[*].launch_info.tokens
  games[*].launch_info.core
  games[*].core_override
```

目标效果：

```text
-e LIBRETRO /data/data/com.retroarch.aarch64/cores/fbneo_libretro_android.so
```

变成：

```text
-e LIBRETRO fbneo
```

并自动把：

```text
-e ROM {file.path}
```

修正为：

```text
-e ROM "{file.path}"
```

---

### 4. ignore-files 异常扫描与清理

街机平台常见 `ignore-files` 里保留 BIOS / parent / device ROM，例如：

```text
neogeo.zip
pgm.zip
stvbios.zip
sys573.zip
```

这些应该保留。

但部分脏配置会把真实游戏 ROM 也塞进 `ignore-files`，例如：

```text
吞食天地2 多功能加强版/wof.zip
恐龙新世纪 无限保险版/dino.zip
```

如果这些路径同时出现在 `games[*].roms / games[*].file / games[*].files` 中，就应从 `ignore-files` 删除。

扫描：

```powershell
python .\scan_ignore_files.py
```

实际清理：

```powershell
python .\scan_ignore_files.py --apply
```

指定目录：

```powershell
python .\scan_ignore_files.py --json-root jsondb --apply
```

---

### 5. assets / media 输出规则

项目当前采用的 media 规则：

如果先把 TF 卡的配置复制到本地 `Resource`，导出时可指定卡上的实际媒体目录。

```powershell
python .\main.py ps2 --media-root 'F:\roms'
```

脚本优先保留卡上有效的显式 `assets.*`，并用卡上真实的文件名补充或修复路径。单盘以 ROM 文件名去掉扩展名作为主要目录名。多盘可共用经过检查的媒体目录。需要显式指定的路径会写进生成的 Pegasus 配置。

#### 单层 ROM

```text
file: mslugqy.zip
默认 media:
  media/mslugqy/boxfront.png
  media/mslugqy/logo.png
  media/mslugqy/video.mp4
```

这类默认资源不需要写 `assets.*`。

#### 嵌套 ROM

```text
file: mslugd/mslug.zip
assets:
  media/mslugd/boxfront.jpg
  media/mslugd/logo.png
  media/mslugd/video.mp4
```

嵌套 ROM 的资源推断不稳定，只要 JSON 中存在显式 assets，就写回 metadata。

同理：

```text
file: 恐龙新世纪 无限保险版/dino.zip
assets:
  media/恐龙新世纪 无限保险版/boxfront.jpg
```

必须保留。

#### ROM stem 资源 override

```text
file: hxs1/powerins.zip
assets:
  media/powerins/boxfront.jpg
```

虽然 `powerins` 是 ROM stem，但因为 ROM 位于子目录 `hxs1/`，仍然保留显式 assets。

#### 旧噪音资源

如果单层 ROM 被错误补成：

```text
file: mslugqy.zip
assets:
  media/合金弹头1 起源版/boxfront.png
```

这类 `media/<中文游戏名>/...` 对当前实际资源结构是噪音，导出时不写。

---

### 6. multidisc / multifile media 逻辑

多碟 / 多文件游戏继续保留老逻辑。

例如：

```text
files:
  009/Lunar 2 Eternal Blue (Japan).m3u
  009/Lunar 2 Eternal Blue (Japan) (Disc 1).chd
  009/Lunar 2 Eternal Blue (Japan) (Disc 2).chd
```

media 默认指向：

```text
media/009/boxFront.png
media/009/logo.png
media/009/video.mp4
```

multidisc 条目会显式写回 assets，避免前端推断错误。

---

### 7. TF 卡 metadata 写回

将 `CanonicalMetadata/<platform>/metadata.pegasus.txt` 写回 TF 卡：

```text
F:\roms\<平台>\metadata.pegasus.txt
```

只会写入 TF 卡上已经存在、并且至少检测到一个实际 ROM 文件的平台目录。
不存在的平台目录不会创建；空目录或只有 `media/metadata.pegasus.txt` 的目录会以
`NO_ROMS_IN_TF_FOLDER` 跳过。

由于项目 key 与 TF 卡目录名可能不同：

```text
jsondb key:
  fbneo_act_hack

TF 卡目录:
  FBNEO ACT hack
```

写回脚本会做 normalize 匹配，只覆盖存在的 TF 平台目录。

dry-run：

```powershell
python .\write_metadata_to_tf.py
```

实际覆盖：

```powershell
python .\write_metadata_to_tf.py --apply
```

覆盖前会备份旧 metadata 到：

```text
TF_Metadata_Backup/<TF平台目录>/metadata.pegasus.YYYYMMDD_HHMMSS.bak.txt
```

---

## 推荐工作流

### 标准流程

```powershell
# 1. Resource -> jsondb
python .\main.py

# 2. 清理误伤游戏的 ignore-files
python .\scan_ignore_files.py --json-root jsondb --apply

# 3. jsondb -> CanonicalMetadata
python .\main.py all --export-pegasus --out-root jsondb

# 4. dry-run 写回 TF
python .\write_metadata_to_tf.py

# 5. 实际写回 TF
python .\write_metadata_to_tf.py --apply
```

### 修复已有 JSONDB

无需重新导入 Resource 时，可以单独检查并修复历史 JSON：

```powershell
python .\pegasus_alias_rewrite.py --dry-run
python .\pegasus_alias_rewrite.py
```

### 检查缺失媒体和修改 core

```powershell
# 按 TF 卡实际媒体目录检查封面、Logo 和视频
py -3 .\scan_missing_media.py --platform ps1 --resource-root 'F:\roms'

# 预览单游戏 core override，可用 --game 或 --id 代替 --file
py -3 .\set_core_override.py --platform ps1 --file '洛克人X5.chd' --core swanstation
```

`set_core_override.py` 支持平台级默认 core、单游戏 override 和清除单游戏 override。确认预览后用 `--apply` 写入 JSONDB。PS2 的 Redump 名称映射、CHD 和媒体目录重命名见 [PS2 重命名工具](Tools/PS2Rename/README.md)。

---

## 常用检查命令

### 检查是否还有旧 RetroArch core path

```powershell
Select-String -Path .\CanonicalMetadata\**\metadata.pegasus.txt -Pattern "_libretro_android|/data/data/com.retroarch"
```

### 检查旧脏 alias 是否残留

```powershell
Select-String -Path .\CanonicalMetadata\**\metadata.pegasus.txt -Pattern "fbneo_libretro_old_android"
```

### 检查某个平台 assets

```powershell
Select-String -Path ".\CanonicalMetadata\fbneo_act_hack\metadata.pegasus.txt" -Pattern "assets.box_front|assets.logo|assets.video"
```

### 检查某个游戏

```powershell
Select-String -Path ".\CanonicalMetadata\fbneo_ftg_hack\metadata.pegasus.txt" -Pattern "豪血寺一族1 降龙简化版" -Context 0,8
```

### 检查 ignore-files 报告

```powershell
python .\scan_ignore_files.py
type .\ignore_scan_report.json
```

---

## 目录结构

```text
PEGASUS2JSONXML/
├── Resource/                     # 原始 Pegasus metadata 与 media
│   └── <platform>/
│       ├── metadata.pegasus.txt
│       └── media/
│
├── jsondb/                       # 结构化 JSON 主库
│   └── <platform>.json
│
├── jsondb_alias/                 # 可选：alias 清洗后的 JSON 输出目录
│
├── CanonicalMetadata/            # 从 jsondb 反向生成的 metadata
│   └── <platform>/
│       └── metadata.pegasus.txt
│
├── TF_Metadata_Backup/           # 写回 TF 前的旧 metadata 备份
│
├── Tools/
│   ├── README.md                 # 工具分类与入口说明
│   ├── export_to_json.py         # Pegasus metadata -> jsondb
│   ├── json_to_metadata.py       # jsondb -> CanonicalMetadata
│   ├── metadata_writer.py        # metadata 写回规则
│   ├── TFUpdater/                # EmuGIF、百度网盘、CHD、Pegasus 登记与刮削
│   ├── PS2Rename/                # PS2 映射/重命名工具
│   │   ├── scripts/
│   │   ├── data/              # 本地映射，Git 忽略
│   │   └── docs/              # 本地说明，Git 忽略
│   └── ...
│
├── Converters/                   # 其他前端导出器
│   ├── daijisho_exporter.py
│   ├── esde_exporter.py
│   └── retroarch_exporter.py
│
├── Utils/
│   └── helpers.py
│
├── main.py                       # 主 CLI
├── get_meta_from_tf.ps1          # TF 卡 Pegasus 配置同步到 Resource
├── tf_updater.py                 # ROM 导入、换版、网盘下载与补媒体
├── tf_updater.example.json       # ROM 根目录和本地 JSONDB 配置示例
├── pegasus_alias_rewrite.py      # RetroArch Android core alias 清洗
├── scan_ignore_files.py          # ignore-files 异常扫描/清理
├── write_metadata_to_tf.py       # CanonicalMetadata 写回 TF 卡
└── readme.md
```

---

## JSON Schema 示例

```json
{
  "schema_version": 1,
  "platform": "fbneo_act_hack",
  "collection": "动作街机",
  "default_sort_by": "001",
  "launch_block": "am start --user 0\n  -n com.retroarch.aarch64/com.retroarch.browser.retroactivity.RetroActivityFuture\n  -e ROM \"{file.path}\"\n  -e LIBRETRO fbneo\n  -e CONFIGFILE /storage/emulated/0/Android/data/com.retroarch.aarch64/files/retroarch.cfg\n  --activity-clear-top",
  "default_core": "fbneo",
  "assets_base": "media",
  "ignore_files": [
    "pgm.zip",
    "neogeo.zip",
    "stvbios.zip"
  ],
  "games": [
    {
      "id": "FBNEO ACT hack_a4748c16acb236ec",
      "canonical_name": "恐龙新世纪 无限保险版",
      "game": "恐龙新世纪 无限保险版",
      "file": "恐龙新世纪 无限保险版/dino.zip",
      "roms": [
        "恐龙新世纪 无限保险版/dino.zip"
      ],
      "sort_by": "0103",
      "developer": "恐龙新世纪 无限保险版",
      "description": "可以无限放保险",
      "assets": {
        "box_front": "media/恐龙新世纪 无限保险版/boxfront.jpg",
        "logo": "media/恐龙新世纪 无限保险版/logo.png",
        "video": "media/恐龙新世纪 无限保险版/video.mp4"
      },
      "core_override": "fbneo",
      "launch_override": "am start --user 0\n  -n com.retroarch.aarch64/com.retroarch.browser.retroactivity.RetroActivityFuture\n  -e ROM \"{file.path}\"\n  -e LIBRETRO fbneo\n  -e CONFIGFILE /storage/emulated/0/Android/data/com.retroarch.aarch64/files/retroarch.cfg\n  --activity-clear-top"
    }
  ]
}
```

---

## RetroArch Android core alias 规则

建议在 Pegasus / Android intent 中使用 alias，不直接传 `.so` 绝对路径。

```text
xxx_libretro_android.so       -> xxx
xxx_libretro_android          -> xxx
xxx_libretro_old_android      -> xxx
mame_libretro_android.so      -> mamearcade
mamearcade_libretro_android   -> mamearcade
fbneo_libretro_old_android    -> fbneo
```

常用 alias：

```text
fbneo
mamearcade
mame2003_plus
mame2010
snes9x
bsnes
mgba
genesis_plus_gx
swanstation
mednafen_psx
mednafen_psx_hw
mednafen_saturn
flycast
melonds
mupen64plus_next_gles3
```

---

## 其他前端适配状态

### Pegasus

当前主力输出目标。  
最适合本项目的 ROM + media + metadata 绑定模式。

### Daijisho

适合 Android 日用前端。  
优势是启动快、界面简洁、切 core/player 方便。当前支持同时导出游戏文字元数据
和 Pegasus 封面资源：

```powershell
# 单个平台
python .\main.py mame_stg --export-daijisho

# 全部平台
python .\main.py all --export-daijisho

# 自定义输出目录
python .\main.py all --export-daijisho --daijisho-out-root D:\DaijishoMedia

# 资源不在默认的 F:\roms 时，指定实际 Pegasus ROM/media 根目录
python .\main.py all --export-daijisho --daijisho-resource-root G:\roms
```

输出结构：

```text
Export_Daijisho/<platform>/
├── gamelist.xml          # 名称、说明、厂商、类型、人数、发行日期等
├── box/
│   ├── prikura.jpg       # 对应 prikura.zip
│   └── original.jpg      # 对应 subdir/original.zip
```

先让 Daijisho 扫描 ROM，然后进入对应平台的编辑页，分两步导入：

```text
Import Metadata / Import XML file -> 选择 gamelist.xml
Import Preview Media -> Box Art -> 选择 box/
```

XML 使用 Daijisho 支持的 Skraper / EmulationStation `gamelist.xml` 格式。映射字段为
`path`、`name`、`sortname`、`desc`、`developer`、`publisher`、`genre`、
`players`、`releasedate`，并保留可兼容其他前端的 `image` 相对路径。

封面导出器会以 JSONDB 的 `assets.box_front` 为首选，同时兼容 Resource 中实际
存在的 `boxFront.jpg`、`boxfront.jpg`、`cover.jpg`、PNG 等常见命名。目标图片
沿用源格式，但 basename 一律改成 ROM basename；遇到两个子目录下 ROM 同名时
不会静默覆盖。已复制、缺图和重名冲突数量会显示在控制台；Daijisho 输出目录中
只生成可导入的 `gamelist.xml` 和 `box/`，不再生成 JSON。

多盘游戏会展开 `file`、`roms`、`files` 中的全部路径并去重。每张 CHD/ISO/CUE
都会得到一份同名封面，`gamelist.xml` 也会为每张盘重复写入该游戏的名称、说明
和其他文字元数据。例如：

```text
roms:
  Xenogears (Disc 1).chd
  Xenogears (Disc 2).chd

box:
  Xenogears (Disc 1).jpg
  Xenogears (Disc 2).jpg
```

默认封面源目录为 `F:\roms\<平台>\media`。平台目录名取自对应
`metadata.pegasus.txt` 的父目录，因此本地 `Resource\MAME STG` 会映射到
`F:\roms\MAME STG`。可通过 `--daijisho-resource-root` 改成其他 ROM 根目录；
目标平台目录不存在时会警告并回退到本地 `Resource\<平台>`。

Daijisho 平台模板 JSON 和数据库直写不属于这个导出：平台/Player 仍由 Daijisho
自身管理，这里只处理可以稳定批量导入的文字元数据与媒体资源。

### RetroArch

`py -3 .\main.py all --export-ra` 将已有 `core_override` 的游戏导出为 `Export_RetroArch/<core>/<ROM 文件名>.cfg`。Playlist 和缩略图导出仍在计划中。

### ES-DE

`py -3 .\main.py all --export-esde` 生成 `Export_ESDE/gamelists/<platform>/gamelist.xml`。导出器按 JSON 文件所在目录解析媒体相对路径，把找到的封面、Logo 和视频复制到 `Export_ESDE/downloaded_media/<platform>/`。

---

## 本地 MCP 游戏换版

[MCP 开发进度](MCP_PROGRESS.md)记录已完成功能、验证结果和下一步。

`tf_mcp.py` 通过 stdio 复用 Python 更新器的 EmuGIF 校验和原位覆盖。支持 SFC、GBA、PS1、PS2 的单游戏换版和按机种批量换版，来源为已下载、格式匹配的 ROM 或 ZIP。CHD 需配置 `chdman` 并通过完整性校验。新增条目和 ISO 转 CHD 使用 Python CLI。

在项目目录安装 MCP 依赖。

```powershell
py -3 -m pip install -r requirements-mcp.txt
```

在给 MCP 使用的本地 JSON 配置中显式设置 `roms_root`、`jsondb_dir`、`download_dir`。相对路径以配置文件所在目录为准。测试时可以用已有 Pegasus 清单和 JSONDB 的临时副本。

```json
{
  "roms_root": "card/roms",
  "jsondb_dir": "db",
  "download_dir": "incoming",
  "mcp_log_dir": "logs"
}
```

可选配置包括 `folders`（站点平台代码到卡上目录名）、`max_mib`（默认 2048）、`chdman` 可执行文件路径，以及与 CLI 共用的 `nas_root` 和 `nas_folders`。启用 NAS 时，TF 卡及 JSONDB 回读通过后才同步对应 ROM 并校验备份。

在 Codex 的 `config.toml` 中添加 stdio 服务器并换成实际绝对路径。较大的 CHD 可按需调长单次调用超时。 [Codex 配置参考](https://developers.openai.com/codex/config-reference)

```toml
[mcp_servers.pegasus_tf]
command = "py"
args = ["-3", "E:/retro/pegasus2jsonxml/tf_mcp.py", "--config", "C:/local/tf-mcp.json", "--catalog", "E:/retro/pegasus2jsonxml/emugif_catalog.json"]
tool_timeout_sec = 900
```

1. 调用 `preview_rom_update`，传入 `platform`（`sfc`、`gba`、`ps1`、`ps2`）、`game`（JSONDB 条目 ID 或精确标题）、`source`（相对于 `download_dir` 的文件名）和 `emugif_id`。
2. 确认预览里的目标后，在同一 MCP 会话调用 `apply_rom_update`，只传 `plan_id`。服务会复核计划，原位更新 ROM，刷新 JSONDB 的 ROM 哈希，再按 Pegasus 清单回读。文件变更或进程重启后需重新预览。
3. 工具只返回一条 JSON 摘要。详细日志按计划 ID 存在 `mcp_log_dir`，默认是配置文件旁的 `.tf-mcp/`。下载文件可留作重试。执行失败时摘要会标明阶段，若已部分写入，可修正问题后重新预览并执行。

### 按机种批量换版

1. 调用 `preview_platform_update`，传入 `platform`。可用 `download_subdir` 限定扫描范围，相对于 `download_dir`，默认扫描整个下载目录。
2. 预览沿用 `update-folder` 的配置和匹配规则，包括 `folder_updates` 中的排除项及指定版本。自动选版要求能识别卡上版本并找到同一发布分支的本地资源。默认清单可按机种自动选用，例如 `emugif_catalog_gba.json`。摘要返回候选和跳过数量及最多五项示例，逐条结果留在本机日志。
3. 用同一个 `apply_rom_update` 执行预览的 `plan_id`。加锁后复核配置、下载文件、卡上目标和 NAS 目标。仅写入预览选定的版本，保留现有路径和条目。多盘先校验并暂存所需盘，再逐盘替换，已有 M3U 随盘文件一并回读和同步。
4. 若某款写入、回读或备份失败，暂停后续游戏。摘要返回失败阶段和已经写入、校验及备份的数量。处理问题后重新预览剩余 ROM。若只有 NAS 未完成，摘要会给出 `backup_pending`，可用下面的入口单独补同步。

预览摘要中的 `games_missing_latest` 统计同分支最新版缺少本地来源的游戏数。`missing_latest_sample` 列出最多五款及缺失文件，完整结果在日志中。

### 补做 NAS 备份

调用 `backup_roms` 并传入 `platform` 和 `game`（完整 Pegasus 标题，换版失败时可用 `backup_pending`）。默认只预览，确认后传 `apply: true` 同步并回读。工具每次都会重新校验卡上的 Pegasus、ROM 和 JSONDB，多盘包含 M3U 和所有引用的盘。可在新会话中使用，无需原换版计划或下载文件。

## 后续 TODO

### 按目录换版的后续验证

- 在实际 TF 卡上跑完整预览和小批量换版，覆盖 SFC/GBA 的 ZIP、PS1 多盘 CHD 和 PS2 CHD。
- 提高重压过的 CHD、同名不同汉化分支和缺校验记录条目的版本识别覆盖率。
- 扩展按目录更新对 PS2 DVD ISO 转 CHD 和百度分享页来源的处理。

### 面向 AI Agent 的本地 MCP 服务

- [ ] 支持查询和修改 Pegasus 条目。按机种和 ROM 相对路径唯一定位，首批开放标题、排序名、简介和开发商。预览字段差异，写入时保留注释、自定义字段和其他条目，备份后替换文件，并同步 JSONDB 中对应的条目。
- [ ] 支持查询 EmuGIF 发布和预览新增导入，复用 `update` 和 `update-folder` 的匹配及校验。补上候选版本比较和单独的清单刷新入口。
- [ ] 用实际 TF 卡验证 MCP 批量和多盘更新，补上从卡上部分写入状态直接恢复的入口。

### 其他计划

- RetroArch playlist 和缩略图导出。
- Daijisho 的标题图和截图导出。
- LaunchBox 媒体适配。

---

## AI 重写 JSONL Prompt 模板

下面是一批 JSON Lines，每行是一个游戏记录。  
请按照这些规则批量修改其中的 `description` 字段，并输出结构完全相同的 JSON Lines：

1. 除 `description` 外，不要修改、删除或新增任何字段。
2. `is_hack == false`：可以对 `description` 做适度重写，要求：
   - 中文、简洁客观
   - 不要编造不存在的系统或剧情
   - 尽量保留原文提到的关键信息
3. `is_hack == true`：视为改版 / Hack / Mod 版本：
   - 只允许轻度润色
   - 不删除任何描述改动/特性的信息
4. 输出时：
   - 保持 JSON Lines，每行一个 JSON
   - 顺序与输入一致
   - 不要输出解释文字

---

## 设计原则

```text
jsondb 是主库。
Pegasus / Daijisho / ES-DE / LaunchBox / RetroArch 都只是输出目标。
```

项目目标是把复古游戏库从“前端私有配置”升级为可检查、可清洗、可回滚、可批量分发的数据工程。
