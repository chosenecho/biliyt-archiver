<p align="left">
  <img src="docs/assets/biliyt-logo.svg" alt="biliyt logo" width="56" height="56" />
</p>

# biliyt

基于 `yt-dlp`、B 站 WBI Web API 与本地 SQLite FTS5 的命令行归档工具，用一份 `config.yaml` 增量同步 Bilibili UP 主与 YouTube 频道的视频、字幕、动态、专栏、公开收藏夹与精选评论，并支持离线中文全文检索。

[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-22C55E)](LICENSE)
[![Status: v0.1.0 Beta](https://img.shields.io/badge/status-v0.1.0%20beta-F59E0B)](CHANGELOG.md)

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
> - **离线安装包**：可从 [GitHub Releases](https://github.com/chosenecho/biliyt-archiver/releases) 下载 `.whl` 后执行 `uv tool install biliyt-*.whl`。
> - **源码模式**：克隆仓库后执行 `uv sync`，用 `uv run biliyt <子命令>` 运行。

### 配置与同步流程

编辑 `config.yaml`（完整字段见 [`config.example.yaml`](config.example.yaml) 与 [配置详解](docs/configuration.md)），配置代理、Cookie 并将目标 `enabled` 设为 `true`：

```bash
biliyt probe                  # 1) 轻量探查各目标待下载条目（不写盘）
biliyt sync --dry-run         # 2) 演练预览将要下载的条目
biliyt sync                   # 3) 正式增量同步所有启用的目标
biliyt search "关键词" -k subtitle,article   # 4) 离线全文检索
```

## 命令速查

| 命令 | 说明 | 常用参数 |
| :--- | :--- | :--- |
| `biliyt init` | 生成 `config.yaml` 与 `cookies/` 目录 | `-c/--config`, `-f/--force` |
| `biliyt check` | 检查依赖、配置、代理与 Cookie 文件，可选联网解析 YouTube 音视频流 | `-c/--config`, `--youtube-video VIDEO_ID` |
| `biliyt probe` | 探查投稿列表与 B 站扩展内容（不下载） | `-c/--config`, `-t/--target`, `-p/--platform`, `-n/--limit`, `--show` |
| `biliyt sync` | 增量视频同步、B 站扩展归档或失败重试 | `-c/--config`, `-t/--target`, `-p/--platform`, `-n/--limit`, `--only`, `--full`, `--refresh-comments`, `--dry-run`, `--retry-failed` |
| `biliyt status` | 汇总各目标归档数、失败队列与最近运行摘要 | `-c/--config` |
| `biliyt db stats` | 查看 `state/biliyt.db` 体积与各表行数 | `-c/--config` |
| `biliyt db rebuild` | 从 `downloads/` 本地文件离线重建 SQLite 搜索索引 | `-c/--config`, `-t/--target`, `--reset` |
| `biliyt search <query>` | 跨视频、字幕、动态、专栏与评论离线检索 | `-c/--config`, `-t/--target`, `-k/--kind`, `-n/--limit` |

- `sync --only` 支持：`profile,videos,dynamics,articles,favorites,comments`。
- `search --kind` 支持：`video,subtitle,dynamic,article,comment`。
- 退出码：`0` 成功；`1` 参数或配置错误；`2` 部分条目同步失败；`3` 存在其他正在运行的写入进程（`state/.sync.lock`）。

## 归档目录与数据边界

`downloads/` 是唯一事实源，保存媒体与可读稿件；`state/archives/` 与 `state/failed.jsonl` 负责增量同步与失败重试；`state/biliyt.db` 是可随时从 `downloads/` 零网络重建的 SQLite FTS5 索引。

```text
downloads/<platform>/<target_id>/
├── 2026-01-01 - 标题 [BVxxx].mp4 / .info.json / .srt / .jpg / .comments.md / .comments.json
├── profile/                  # UP 主最新档案（profile.md / profile.json / collections.json / assets/）
├── dynamics/<日期 - ID>/     # 动态正文（dynamic.md/.json）、原图（images/）与精选评论
├── articles/<日期 - cvID>/   # 专栏（article.md/.json）、插图（images/）与精选评论
└── favorites/                # 公开收藏夹元数据清单（不下载他人视频）

state/
├── biliyt.db                 # SQLite WAL + FTS5 trigram 全文检索库（可随时 `db rebuild --reset`）
├── archives/<target_id>.txt  # yt-dlp 与扩展模块已归档 ID 记录
├── failed.jsonl              # 失败重试队列（`--retry-failed` 消费）
├── last_run.json             # 最近一次运行摘要
└── reports/                  # 历史同步 JSON 报告
```

## 安全与开发

- **凭据安全**：`config.yaml`、`cookies/`、`state/`、`downloads/` 已加入 `.gitignore`，分享日志前请清理 `SESSDATA`、`bili_jct` 与代理账密；安全问题请按 [SECURITY.md](SECURITY.md) 私密上报。
- **开发与测试**：运行 `uv run pytest -v`（全离线）与 `uvx ruff check src tests`；维护约定见 [AGENTS.md](AGENTS.md)，常见问题见 [故障排查指南](docs/troubleshooting.md)。

## 许可证

基于 [MIT License](LICENSE) 开源。
[开发计划](docs/development-plan.md) · [离线性能与验收报告](docs/performance.md) · [历史缺陷与回归保护](docs/regressions.md)
