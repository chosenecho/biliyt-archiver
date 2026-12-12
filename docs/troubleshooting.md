# 常见问题与运维排查指南

## 1. Bilibili 常见问题

### Q1：只能下载 360P / 480P，没有 1080P 或 4K？
B 站对未登录请求限制画质，且 1080P 高码率 / 4K / HDR / 杜比需要大会员 Cookie（含 `SESSDATA`）。
- **解决**：在 `config.yaml` 的 `platforms.bilibili.auth` 下配置 `cookies_file`（或 `cookies_from_browser`），然后运行 `biliyt check` 确认文件有效。

### Q2：批量抓取时报错 `HTTP Error 412` 或 `-352` 风控？
请求频率过高或单次翻页过多触发了 B 站风控。
- **解决**：
  1. 将 `filters.recent_limit` 控制在 `10~30`，日常增量无需拉取全量历史列表。
  2. 适当调大 `platforms.bilibili.rate_limit` 中的 `sleep_interval`（如 `5.0~12.0`）和 `sleep_requests`（如 `2.0`）。
  3. 导出最新的浏览器 `cookies.txt`（包含 `buvid3` / `SESSDATA`）。
  4. 等待 10~30 分钟后执行 `biliyt sync --retry-failed` 补下失败条目。

### Q3：如何下载 B 站弹幕？
在全局或单个 B 站目标下设置 `media.write_danmaku: true`，`biliyt` 会自动拉取原始 XML 弹幕文件（`*.danmaku.xml`）。如需转成带滚动效果的 `.ass` 字幕，可用 DanmakuFactory 或 `yt-dlp-danmaku` 后续处理。

---

## 2. YouTube 常见问题

### Q1：提示 `No supported JavaScript runtime` 或只能下载低画质？
自 yt-dlp `2025.11.12` 起，YouTube 需要外部 JS 运行时（Deno 2.3+ 或 Node.js 20+）配合 `yt-dlp-ejs`。
- **排查**：运行 `biliyt check`，确认 `yt-dlp-ejs` 与 `JS Runtime` 均为 `OK`。
- `biliyt` 在 `platforms.youtube.js_runtime: "auto"` 下会自动检测 Deno 或 Node.js 并注入，无需手动传 `--js-runtimes`。

### 可以列出投稿，但下载提示 `Requested format is not available`？

先在配置中启用 YouTube 目标，再用 `biliyt check --youtube-video VIDEO_ID` 检查一条你能正常观看的视频。把 `VIDEO_ID` 替换为观看链接中 `v=` 后的 11 位 ID。

该检查使用首个启用的 YouTube 目标的代理、登录配置、JS 运行时和画质设置，忽略日期与投稿过滤条件。它会联网解析格式，不下载媒体或写入归档。仅有预览图、缺少音轨或解析失败时，命令以非零状态退出。解析成功仍不能保证媒体分片都能下载。

若只返回预览图，请检查 JS 运行时并同步项目锁定的依赖（源码安装运行 `uv sync --locked`），随后重试。默认的 `biliyt check` 不请求 YouTube 视频。

### Q2：报错 `Sign in to confirm you're not a bot` 或 `HTTP Error 403`？
通常由代理出口 IP 声誉较差（如常见机房 IP）或高频访问引起。
- **解决**：
  1. 切换更干净的代理节点，并在 `platforms.youtube.proxy` 中配置。
  2. 为 YouTube 配置登录 Cookie（建议使用导出文件 `cookies/youtube.txt`，并尽量用小号避免主号触发异常提醒）。
  3. 更新 `yt-dlp` 到最新版本（甚至 `nightly` 渠道，见下方第 4 节）。
  4. 如频繁遇到 PO Token 校验，可在虚拟环境中安装 `bgutil-ytdlp-pot-provider` 插件。

---

## 3. Windows 环境问题

### Q1：使用 `cookies_from_browser: "chrome"` 或 `"edge"` 报错无法复制/解密 Cookie？
Windows 下 Chrome / Edge 运行时会独占锁定 `Cookies` SQLite 文件，且新版本启用了 App-Bound Encryption。
- **解决**：优先改用 `cookies_file`（使用浏览器插件导出 Netscape 格式 `cookies.txt` 到 `cookies/` 目录），最稳定且无需关闭浏览器。

### Q2：PowerShell 执行策略拦截或本地 `.venv` 报错 `_ssl` / `_ctypes` DLL 加载失败？
- **优先使用全局 CLI**：通过 `uv tool install` 安装的 `biliyt` 在 Windows 上会生成原生可执行文件 `biliyt.exe`（可用 `where.exe biliyt` 查看路径），在 PowerShell、CMD 与 Windows 任务计划程序中均可直接运行，不受 `.ps1` 执行策略限制。
- **源码模式 `.venv` 异常回退**：若直接从仓库运行 `uv run biliyt` 时遇到 `.venv\Scripts\python.exe` 加载 `_ssl` / `_ctypes` DLL 失败，可用系统 Python 配合 `PYTHONPATH` 运行：
  ```powershell
  $env:PYTHONPATH = "$PWD\.venv\Lib\site-packages;$PWD\src"
  python -m biliyt check
  ```

---

## 4. 升级 `yt-dlp`（重要）

B 站与 YouTube 接口变更频繁，遇到解析报错时**第一步永远是更新 `yt-dlp`**：

```bash
# 全局 CLI 安装方式（推荐）：升级工具与底层依赖
uv tool upgrade biliyt

# 源码开发模式：升级锁文件并同步依赖
uv lock --upgrade-package yt-dlp --upgrade-package yt-dlp-ejs
uv sync

# 源码开发模式：如需升级到 yt-dlp nightly 预发布版
uv pip install -U --pre "yt-dlp[default,curl-cffi]"
```

更新后运行 `biliyt check` 确认版本号生效。

---

## 5. 状态文件与数据库重建

| 路径 | 作用 | 常用操作 |
| :--- | :--- | :--- |
| `state/archives/<target_id>.txt` | 已归档视频 ID（与 `<target_id>.<模块>.txt` 扩展归档） | 想重下某条条目时删除对应行；想重下整个目标时删除该文件。 |
| `state/failed.jsonl` | 失败重试队列 | 运行 `biliyt sync --retry-failed` 补下；成功后自动移出。 |
| `state/biliyt.db` | 本地 SQLite FTS5 搜索索引库 | 数据库损坏、迁移目录或清理历史目标后，运行 `biliyt db rebuild --reset` 从 `downloads/` 零网络全量重建。 |
| `state/last_run.json` & `reports/` | 最近一次与历史同步摘要 | `biliyt status` 读取最近摘要；可随时安全清理旧报告。 |

`biliyt sync` 与 `biliyt db rebuild` 共用写锁 `state/.sync.lock`，若提示“另一个写入操作正在进行”，请等待已有任务结束。

