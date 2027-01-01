<p align="left">
  <img src="docs/assets/biliyt-logo.svg" alt="biliyt logo" width="56" height="56" />
</p>

# biliyt

基于 `yt-dlp`、B 站 WBI Web API 与本地 SQLite FTS5 的命令行归档工具，用一份 `config.yaml` 增量同步 Bilibili UP 主与 YouTube 频道的视频、字幕、动态、专栏、公开收藏夹与精选评论，并支持离线中文全文检索。

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-22C55E)](LICENSE)
[![Version: v0.2.2](https://img.shields.io/badge/version-v0.2.2-16803C)](https://github.com/chosenecho/biliyt-archiver/releases)

如果音频提取提示视频没有音轨，请检查平台的音频流和本地视频。程序保留视频及待重试记录，不会生成静音文件。分 P 列表异常时仍保留任务，平台有返回错误码时会一并显示。

## 快速开始

### 前置依赖

- **Python `>=3.11`** 与 [**`uv`**](https://docs.astral.sh/uv/)
- **`ffmpeg` / `ffprobe`**（加入系统 `PATH`，用于音视频混流与封面/字幕转换）
- **Deno `2.3+` 或 Node.js `20+`**（抓取 YouTube 时必需，用于 `yt-dlp-ejs` 挑战脚本解析，`biliyt` 会自动检测并注入）

### 安装与体检

```bash
# 全局安装跨平台 CLI（Windows / macOS / Linux 通用）
uv tool install git+https://github.com/chosenecho/biliyt-archiver.git

# 1) 在归档工作目录生成 config.yaml 与 cookies/ 目录
biliyt init

# 2) 检查依赖、JS Runtime、配置、代理与 Cookie 文件
biliyt check
```

> [!NOTE]
> - **本地安装包**可用 `uv tool install ./biliyt-0.2.2-py3-none-any.whl` 安装。首次安装仍需下载依赖或准备好本地缓存。
> - **源码模式**：克隆仓库后执行 `uv sync`，用 `uv run biliyt <子命令>` 运行。

### 配置与同步流程

编辑 `config.yaml`（参阅 [配置示例](config.example.yaml) 和 [常用配置](#常用配置)），配置代理、Cookie 并将目标 `enabled` 设为 `true`：

```bash
biliyt probe                  # 1) 轻量探查各目标待下载条目（不写盘）
biliyt sync --dry-run         # 2) 预览候选条目
biliyt sync                   # 3) 正式增量同步所有启用的目标
biliyt search "关键词" -k subtitle,article   # 4) 离线全文检索
```

## 命令速查

| 命令 | 说明 | 常用参数 |
| :--- | :--- | :--- |
| `biliyt init` | 生成 `config.yaml` 与 `cookies/` 目录 | `-c/--config`, `-f/--force` |
| `biliyt check` | 检查依赖、配置、代理与 Cookie 文件，可选联网解析 YouTube 音视频流 | `-c/--config`, `--youtube-video VIDEO_ID` |
| `biliyt probe` | 探查投稿列表与 B 站扩展内容（不下载） | `-c/--config`, `-t/--target`, `-p/--platform`, `-n/--limit`, `--show` |
| `biliyt sync` | 增量视频同步、两站扩展归档或失败重试 | `-c/--config`, `-t/--target`, `-p/--platform`, `-n/--limit`, `--only`, `--full`, `--refresh-existing`, `--refresh-comments`, `--dry-run`, `--retry-failed` |
| `biliyt status` | 汇总各目标归档数、失败队列与最近运行摘要 | `-c/--config` |
| `biliyt db stats` | 查看 `state/biliyt.db` 体积与各表行数 | `-c/--config` |
| `biliyt db rebuild` | 从 `downloads/` 本地文件离线重建 SQLite 搜索索引 | `-c/--config`, `-t/--target`, `--reset` |
| `biliyt search <query>` | 跨视频、字幕、动态、专栏、独立音乐、社区帖与两站评论离线检索 | `-c/--config`, `-t/--target`, `-k/--kind`, `-n/--limit` |

- `sync --only` 支持 `profile,videos,dynamics,articles,favorites,comments,music,comment_images,card_images,community`。
- `search --kind` 支持 `video,subtitle,dynamic,article,comment,audio,youtube_comment,community`。
- 退出码：`0` 成功；`1` 参数或配置错误；`2` 部分条目同步失败；`3` 存在其他正在运行的写入进程（`state/.sync.lock`）。

## 常用配置

配置按全局、平台、创作者逐级覆盖。只填写需要修改的字段，显式设置的 `false` 也会生效。

| 需求 | 设置或命令 |
|---|---|
| 添加创作者 | 在 `targets` 中设置唯一且稳定的 `id`、`source` 和 `enabled: true`。B 站可填 UID，YouTube 可填 `@handle` |
| 选择 YouTube 栏目 | `youtube_tab` 可选 `videos`（默认）、`shorts`、`streams` 或 `raw` |
| 控制画质与字幕 | 在 `media` 中设置 `max_height`、`subtitle_langs` 和 `write_auto_subtitles`。B 站弹幕使用 `write_danmaku: true` |
| 筛选投稿 | 用 `filters` 设置日期、时长和关键词。`recent_limit` 限制检查范围，`max_downloads` 限制新增下载数 |
| 分批补历史视频 | `biliyt sync --only videos --full --limit 15` 全量探查，每批最多补 15 条 |
| 每周刷新 B 站 | `biliyt sync -p bilibili --refresh-existing` 同时归档新增内容并刷新已有内容。用 `--only videos,dynamics,articles` 限定范围。|
| 归档 B 站扩展内容 | 在 `platforms.bilibili.archive` 启用对应模块。收藏夹仅保存清单。用 `biliyt sync --only comments --refresh-comments` 刷新精选评论 |
| 保存合集和系列的完整视频顺序 | 同时打开 `platforms.bilibili.archive.profile` 和 `collection_members`，再用 `biliyt sync --only profile`。保留原有预览，另存成员清单，不额外下载成员视频 |

默认归档目录为 `downloads/<platform>/<target_id>/`。迁移时一并备份 `state/`，重建搜索索引无法恢复同步进度和失败队列。详见[存储结构](ARCHITECTURE.md#4-数据存储)。下游导入、文件关联和字段定义见[归档数据规范](DATA_CONTRACT.md)。

### 在同一目标内补齐资料

下列模块默认关闭。可在 `platforms.<平台>.archive` 或目标的 `archive` 中启用，也可单次指定 `--only`。命令中的目标 ID 替换成自己的配置值。

| 操作 | 示例与范围 |
|---|---|
| B 站独立音乐 | `biliyt sync -t bili_test --only music` 保存 AU 详情、音频及可用附件。采集音乐评论时把 `music` 加入 `comments.targets` 并选择 `comments`。 |
| B 站评论图片、卡片封面 | `biliyt sync -t bili_test --only comment_images,card_images` 从已有评论和动态发现引用。日常同步可打开 `comments.download_images`、`card_images`。 |
| YouTube 精选评论 | `biliyt sync -t yt_test --only comments` 默认从已有归档选视频。设置 `comments.scope: listing` 可从频道列表选择。热门只返回标题时保留状态和重试任务。 |
| YouTube 社区 | `biliyt sync -t yt_test --only community` 保存帖子和可用配图，可用 `download_images: false` 关闭图片下载。 |
| 限定重试范围 | `biliyt sync -t yt_test --retry-failed --only comments` 仅处理对应队列。 |

音乐、社区帖和 YouTube 评论保存后只更新对应文件的搜索结果。图片及附件关系保留在[归档文件](DATA_CONTRACT.md#13-音乐图片与社区内容)中。

### 每周刷新已有内容

`--refresh-existing` 关闭 B 站视频、动态和专栏的连续命中早停，扫描范围分别使用 `filters.recent_limit`、`archive.dynamics_limit` 和 `archive.articles_limit`。未设上限时可能扫描全部历史。视频刷新单独计入 `video_metadata`，只更新已有 `.info.json`。即使指定 `--only videos`，此模式下 `videos: false` 也不会下载新视频。动态、专栏按 ID 在原目录更新。刷新已有内容失败时查看本次报告并重跑同一命令。此选项不能与 `--full` 或 `--retry-failed` 同用，评论继续使用原刷新策略。

### 只存字幕，之后再补视频

在全局、平台或单个目标中设置 `media`。以下配置只保存中文字幕，自动字幕仍由 `write_auto_subtitles` 控制。

```yaml
media:
  write_video: false
  write_audio: false
  write_subtitles: true
  subtitle_langs: ["zh-Hans", "zh"]
  write_info_json: false
  write_thumbnail: false
  write_danmaku: false
```

日常用 `biliyt sync` 增量更新。要补历史视频时，打开 `write_video`，先用 `biliyt sync --full --dry-run` 查看本地缺项，再用 `biliyt sync --full --limit 100` 分批补齐。演练列出的语言仍取决于平台是否提供。关闭某项保留已有文件，手动删除的已选文件会在全量同步时重新获取。

- `probe`、`sync --dry-run` 和正式同步都将 Cookie 文件作为只读输入。yt-dlp 每次下载或重试使用独立的内存副本，关闭时不会改写原件。登录失效时请重新导出 Cookie 文件。
- `probe` 和 `sync --dry-run` 会联网查询。`--dry-run --limit N` 只预览前 N 条视频候选。实际同步按成功数计，遇到过滤或失败会继续尝试后面的候选。
- B 站明确返回评论区已关闭时，控制台列出评论区标识和返回码，单独统计关闭数量。已有评论保留，不创建空快照。旧任务在重试确认关闭后移出失败队列。重新开放后可用 `biliyt sync --only comments --refresh-comments` 刷新。
- B 站 `--full` 和整稿重试会核对已存投稿有没有新增分 P，包括原单 P 视频。列表缺少总数时会查询详情，核对失败会保留任务，稍后用 `--retry-failed` 重试。
- `write_video` 默认开启。`write_audio` 默认关闭，开启后另存 M4A。本地提取前优先用当前投稿信息筛选，缺少标题或标签时可能需要联网查详情。仅选音频时在独立临时目录处理媒体。两项都关闭时仍可保存字幕、元数据、封面或 B 站弹幕。
- 即使同步进度丢失，也会保护同名已有媒体、字幕和封面。增量同步匹配到已选的非空字幕或封面时可恢复进度，已有 SRT、VTT 也会进入检索索引。遇到元数据归属冲突，会保留原件并报错。选中的空文件只有在能确认归属时才会重取，空媒体不能记为成功。
- 自定义文件名建议保留 `%(id)s`。缺少 ID 和配套元数据时，程序可能无法识别已有文件。用 `biliyt sync --retry-failed` 补缺。文件已齐全时仍会筛选，各分 P 独立恢复。重试期间索引失败会保留原件和失败任务，修复后可再次重试。
- B 站 `--full` 会为仍可发现的动态、专栏和评论补缺失的 JSON 或 Markdown。重新抓取的 JSON 反映当前快照，保留同名已有 Markdown。开启 `archive.download_images` 后还能补已有动态、专栏的图片。正文保存后有缺图会记录补图任务。关闭后，重试会跳过并保留补图任务。`biliyt sync --only comments` 可单独归档精选评论，无本地原文时保存到目标的 `comments/`。
- `biliyt search` 支持查找独立的 SRT、VTT 和各语言字幕。结果列出目标和相对文件路径。旧索引可运行 `biliyt db rebuild --reset` 补齐路径和多语言索引。

## 故障排查

先运行 `biliyt check`。全局安装可用 `uv tool upgrade biliyt` 更新，源码环境可用 `uv sync --locked` 恢复锁定依赖。

| 现象 | 处理 |
|---|---|
| B 站画质受限或浏览器 Cookie 被锁 | 检查账号权限。在平台的 `auth.cookies_file` 指定 Netscape 格式的 Cookie 文件 |
| B 站返回 412 或 -352 | 暂停同步，减小 `filters.recent_limit`，增大 `rate_limit.sleep_requests`，稍后重试 |
| YouTube 缺少格式或返回 403 | 检查 JS 运行时、yt-dlp-ejs、代理和登录状态。启用目标后用 `biliyt check --youtube-video VIDEO_ID` 联网检查格式，不下载媒体 |
| Windows 缺少 `_ssl` 或 `_ctypes` | 在 PowerShell 设置 `$env:PYTHONPATH = "$PWD\.venv\Lib\site-packages;$PWD\src"`，用与虚拟环境同版本的系统 Python 运行 `python -m biliyt check` |
| 任务部分失败 | 用 `biliyt status` 查看摘要，再运行 `biliyt sync --retry-failed` |
| 搜索索引损坏 | 等待写入任务结束，运行 `biliyt db rebuild --reset` 离线重建 |

## 安全政策

安全修复覆盖 `main` 和最新的 0.x 发布版。请通过 [GitHub 私密报告](https://github.com/chosenecho/biliyt-archiver/security/advisories/new) 提交复现步骤、受影响命令及影响范围。维护者会在 7 天内确认收到并反馈处置计划。

请勿在公开 Issue 披露漏洞细节。不要提交真实配置、Cookie、运行状态或归档内容。分享日志前清除登录信息和代理凭据。

### 旧归档与检索升级

打开已有 SQLite 索引时，程序会在事务中升级到结构版本 3。升级前建议备份 `state/`。旧版程序不应继续写入升级后的索引。回退时应使用旧索引备份或在隔离目录重建。无需重新下载或修改 `downloads/`。

- `biliyt db rebuild` 从原件更新检索，可补回旧 Markdown 遗漏的专栏标题和列表、动态卡片标题，以及播放列表旁置评论的作品信息。
- 同一目标下视频、动态和专栏共享的评论区按评论身份合并，保留各快照独有的回复。因此检索和重建显示的评论数可能减少。每条命中指向一个代表文件，所有来源文件继续保留。
- 历史主页快照可恢复统计。评论中的图片链接指向远程资源，程序不下载这些图片。旧 Manifest 不作为内容依据。详见[数据契约](DATA_CONTRACT.md)。

## 开发与历史记录

[产品需求](PRD.md) · [系统架构](ARCHITECTURE.md) · [开发约定](AGENTS.md) · [版本发布](https://github.com/chosenecho/biliyt-archiver/releases)

历史快照包括[变更记录](https://github.com/chosenecho/biliyt-archiver/blob/5377b78aed7f105bcb872582847f64c56a4dde09/CHANGELOG.md)、[离线性能报告](https://github.com/chosenecho/biliyt-archiver/blob/5377b78aed7f105bcb872582847f64c56a4dde09/docs/performance.md)和[回归清单](https://github.com/chosenecho/biliyt-archiver/blob/5377b78aed7f105bcb872582847f64c56a4dde09/docs/regressions.md)。报告中的倍率仅适用于对应的离线场景。

## 许可证

基于 [MIT License](LICENSE) 开源。
