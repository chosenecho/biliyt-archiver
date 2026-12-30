# biliyt 归档数据规范

供下游归档仓库、检索服务和后处理程序使用。所有采集成果都在同一个目标根下。示例使用测试数据，省略部分平台扩展字段，各节可以独立读取。

**接收方需要每个目标的归档目录，以及目录与 `platform`、`target_id` 的对应关系。** 默认布局可从路径推断这两个标识。自定义目录时由交付方提供对应关系，无需传递含凭据的配置。要关联到平台账号，可另附公开的 UID 或频道 ID。

| 想解决的问题 | 阅读位置 |
|---|---|
| 应接收哪些文件，怎么定位目标和去重 | [交付边界](#1-交付边界)、[目录与关联键](#2-目录与关联键) |
| 怎么解析视频、分 P、音频、封面、元数据、字幕和弹幕 | [视频与伴随文件](#3-视频与伴随文件) |
| 怎么解析 B 站扩展归档 | [主页与合集](#4-主页与合集)、[动态](#5-动态)、[专栏](#6-专栏)、[收藏夹](#7-收藏夹)、[评论与回复](#8-评论与回复) |
| 怎么处理新文件、补充下载、重复导入和刷新 | [下游接收与更新](#9-下游接收与更新) |
| 怎么接收独立音乐、评论配图、卡片封面、YouTube 精选评论和社区帖 | [音乐图片与社区内容](#13-音乐图片与社区内容) |
| 怎么看失败原因、报告和本地索引 | [同步状态](#10-同步状态)、[SQLite 检索索引](#11-sqlite-检索索引) |

## 1. 交付边界

| 对象 | 用途和处理方式 |
|---|---|
| `paths.download_dir`，默认 `downloads/` | 归档原件。保留各目标目录下的相对路径、原始文件名和字节。支持仅交付一个目标，或仅交付其中一种内容。 |
| `paths.state_dir`，默认 `state/` | 运行状态和派生索引。需要对账、排障或迁移同步任务时单独接收。正常的内容入库不依赖这里的文件。 |
| `config.yaml`、`cookies/`、外部 Cookie 文件、代理参数 | 运行输入。`init` 可生成配置模板和凭据目录。不得随内容交付。 |
| `paths.temp_dir`、下载分片、`*.part`、`*.ytdl`、`*.tmp`、锁、数据库日志 | 运行中间产物。不要作为已完成内容入库。 |
| CLI 表格、进度、诊断、搜索输出 | 供人查看。没有固定的机器可读列宽或导出协议。运行报告另见第 10 节。 |

### 独立交付、解析与检索

标准布局可直接执行 `biliyt db rebuild --downloads ./downloads --state-dir ./restored-index`。从目录读取平台和目标 ID，B 站旧评论需要补充判断 UP 主身份时只参考主页中的 UID，不从文件夹名称猜测。输出目录须在下载树外，推荐使用空目录。此模式遇到解析异常会保留可用行、报告异常并返回退出码 2。自定义目录映射仍通过配置指定。

下表中的文件都能单独交付。接收方应保留原始文件，即使本地 SQLite 无法为它建立记录。表中重建能力以目标目录内的标准相对路径、有效标识和可解析内容为前提。

| 单独交付的文件 | 可直接读取的内容 | 本项目离线重建结果 |
|---|---|---|
| 音视频、封面、图片、弹幕、ASS 等其他字幕 | 各自原始内容 | 无独立全文记录 |
| `*.info.json` | 作品或分 P 元数据 | 有效非列表对象建视频记录 |
| SRT、VTT | 字幕和时间轴 | 按相对路径独立索引 |
| `dynamic.json` | 动态对象、关联卡片和转发信息 | 提取本条及直接转发的部分文字 |
| `article.json` | 列表元数据及可能取得的正文 | 优先提取 Opus、HTML，最后回退到摘要 |
| 旁置或独立评论 JSON | 精选根评论和子回复 | 可独立索引有 ID 的评论，旧格式见第 8 节 |
| `profile.json`、收藏夹 JSON | 主页或单个收藏夹快照 | 各自建立结构记录，无独立全文记录 |
| `collections.json` | 合集和系列数组 | 仅在主页对象缺少合集时辅助重建 |
| 各类 Markdown | 可读正文、摘要、链接或清单 | 单独提供时不创建业务行，和 JSON 同时存在时能辅助索引 |
| 音乐详情、附件登记、图片映射、YouTube 评论正文和状态、社区帖 | 见第 13 节 | 分别重建结构表，音乐、评论和社区帖还可检索 |

例如只交付 `articles/旧目录/article.json`，其中 `{"cv_id":"7","meta":{"summary":"摘要"},"html_text":"<p>正文关键词</p>"}` 可搜到“正文关键词”。重建不会创建 Markdown。只交付 `article.md` 时仍可直接阅读。

### 字段约定

- **项目字段**指 biliyt 构造的键。除注明可缺省外，当前写入器成功生成对应 JSON 时会写入这些键。`T?` 表示值可以是 `null`。文件本身都可能缺席。旧数据可能少字段。
- **上游字段**来自 yt-dlp 或 B 站。列出当前代码读取的字段、常见扩展及其嵌套结构。除明确标明的识别条件外，均允许缺失、为 `null` 或因平台变化出现其他类型。原样保留未知键和值，避免用固定字段白名单重写原件。
- `str`、`int`、`num`、`bool`、`obj` 分别表示字符串、整数、数值、布尔值、JSON 对象。`T[]` 表示数组，`a.b[]` 表示嵌套字段 `b` 的元素。`ID` 表示上游可能返回字符串或整数。路径和字段名区分大小写。
- 业务 ID 按字符串比较，保留原值和大小写。优先选 `id_str`、`rpid_str` 等字符串形式。解析超长 JSON 整数时使用无损整数解析器，避免先转浮点数再转字符串。
- 项目生成的 JSON、JSONL、Markdown、进度文本为 UTF-8，接受 LF 和 CRLF。JSON 以对象为主，`collections.json` 是数组，`failed.jsonl` 每行一个对象。字幕和媒体遵循自身格式。
- `fetched_at` 等项目时间为 UTC ISO 8601，精确到秒，如 `2026-01-02T03:04:05+00:00`。平台 Unix 时间通常为秒。B 站动态、专栏、收藏和评论的展示日期按 UTC+8 转换。视频的 `upload_date` 为上游日期，不推断具体时刻。抓取时间、发布时间和文件修改时间分别保存。
- 当前没有统一的 `manifest.json`、每条记录的 `schema_version` 或跨文件事务。`.info.json` 中的 `_version` 属于 yt-dlp。SQLite 版本只描述数据库结构。

### 旧归档与部署变体

以下文件在历史采集快照中出现过。按原相对路径和字节保存，当前写入器不要求它们存在，也不据此恢复同步进度。快照来源无法证明某个正式版本一定写过这些文件。

| 相对目标根目录的路径 | 内容与读取方式 |
|---|---|
| `.biliyt/manifests/<kind>/*.json` | 观察到 `schema_version=1`，`kind` 有 `profile`、`video`、`dynamic`、`comment`。还可能有 `target_id`、`item_id`、`source_url`、`artifacts[]`、`index_status`、`index_error`、`context`、`updated_at`。这些运行记录不作为正文或当前资源清单。 |
| `artifacts[]` 的元素 | `kind`、`status`、`path`、`source_url`、`language`、`error`。保留未知值。路径、链接、错误和上下文可能含环境信息，公开副本需单独审查。 |
| `profile/snapshots/<snapshot_id>.json` | 主页字段另加字符串 `snapshot_id`。用目标和快照 ID 识别历史统计。当前 `profile.json` 优先，缺失时重建可使用最近的有效历史快照。 |

示例中所有标识、文字和网址均为替换值。可执行的最小样本见 [实采结构脱敏样本](tests/fixtures/archive_shapes.json) 和 [回归测试](tests/test_archive_shapes.py)。两者不依赖任何真实账号、凭据或归档。

## 2. 目录与关联键

相对配置路径基于配置文件所在目录解析。下文 `R` 为某一目标的实际 `download_dir`。默认是 `<download_dir>/<platform>/<target_id>/`。若设置 `target.output_subdir`，该值取代整个 `<platform>/<target_id>` 部分。`platform` 为 `bilibili` 或 `youtube`。`target_id` 是用户配置的 `targets[].id`，不等同于账号 UID、昵称或频道 ID。

`V` 是媒体输出目录。B 站 `archive.layout: grouped` 时为 `R/videos/`，其余情况为 `R/`。`S` 是一组媒体文件去除复合后缀后的共同名称，可包含自定义子目录。下图每行均按配置和来源可用性独立出现。

```text
R/
├── <S>.* 或 videos/<S>.*                具体后缀见第 3 节
├── profile/
│   ├── profile.json、profile.md、collections.json
│   └── assets/<序号>_<摘要>.<扩展名>
├── dynamics/<日期> - <id_str>/
│   ├── dynamic.json、dynamic.md
│   ├── images/<序号>_<摘要>.<扩展名>
│   └── comments.json、comments.md
├── articles/<日期> - <安全标题> [cv<cv_id>]/
│   ├── article.json、article.md
│   ├── images/<序号>_<摘要>.<扩展名>
│   └── comments.json、comments.md
├── favorites/
│   ├── index.md
│   └── fav_<media_id>_<安全标题>.json 和同名 .md
├── comments/<type>-<oid>.json 和同名 .md     B 站
├── audio/、comment_images/、card_images/     B 站
├── comments/<视频 ID>.json 和同名 .md、status/<视频 ID>.json   YouTube
└── community/<帖子 ID>/post.json、post.md、images/             YouTube
```

两个平台都可生成媒体组。其余五个目录由 B 站扩展模块生成。切换布局不会统一迁移旧文件，接收端应递归扫描实际目录。不要只扫描 `videos/` 或只处理带视频的目录。

自定义媒体模板可以使用 `profile/`、`articles/`、`dynamics/`、`favorites/`、`comments/` 作为前缀，例如 `profile/%(id)s.%(ext)s`。补缺扫描按文件角色识别，跳过 `profile/assets/`、动态和专栏条目 `images/` 中的配图。避免与固定文件或配图路径重名。媒体会递归扫描，评论载体的本地发现范围另见第 8 节。

### 建议的下游逻辑键

下表各键默认带前缀 `(platform, target_id)`。接收多个独立仓库时再加来源仓库标识。括号内是下游关联建议，文件中没有额外写入这些组合键。

| 对象 | 键 | 关联与边界 |
|---|---|---|
| 目标 | 前缀本身 | 同一作者可能有多个目标。需要跨目标合并时另用平台 UID 或频道 ID 确认。 |
| 主页、合集 | `uid`，合集再加种类及 `season_id` 或 `series_id` | 合集编号与收藏夹编号分开存。 |
| 视频或分 P | 完整 `video_id` | B 站 `BV…_p1`、`BV…_p2` 各自保存，用基础 BV 号关联作品。YouTube ID 整体使用。 |
| 媒体附件 | `(video_id, 文件角色, 语言或轨道, 格式)` | 再保留相对路径区分同类多份文件。没有可靠 ID 时先以目标内相对路径接收。 |
| 动态、专栏 | 分别为 `id_str`、`cv_id` | 两类独立命名空间。专栏的 `opus_id` 为关联信息。 |
| 收藏夹、成员 | `folder.id`、`(folder.id, bvid 或 id)` | 缺成员 ID 时保留原数组位置和原始对象。收藏者与原作者分别存。 |
| 评论区、单条评论 | `(type, oid)`、`(type, oid, rpid)` | 回复和根评论共用评论 ID 空间。用根评论 ID 记录层级。 |

### 路径、图片与时间

- B 站动态及专栏的日期形如 `2023-11-15`，时间缺失或非正时通常为 `unknown`。异常原始值可能保留为文本。用 JSON 识别内容，避免按空格或横线切割标题。
- 专栏标题最多 70 字符，收藏夹标题最多 60 字符。连续的 Windows 文件名非法字符或控制字符替换为 `_`，连续空白压缩，去除首尾空格和句点。空名分别回退到 `cv<ID>`、`fav_<ID>`。视频名称由 yt-dlp 单独处理。
- 主页、动态、专栏图片按规范化 URL 首次出现的顺序去重。`//…` 补 `https:`，`bfs/…` 或 `/bfs/…` 补 `https://i0.hdslb.com/`。文件名如 `01_e8ee69ce3b.jpg`，序号从 1 开始、至少两位，摘要为规范化 URL 的 UTF-8 字节经 SHA-1 得到的前 10 个十六进制字符。摘要用于查找同 URL 的本地图片，不能用来校验文件内容。
- 图片优先按响应类型选扩展名，否则看 URL，支持 `.jpg`、`.png`、`.webp`、`.gif`、`.avif`，`.jpeg` 归为 `.jpg`，未知回退 `.jpg`。已有图片可沿用旧序号。未开启图片下载、下载失败或只存正文时，本地图片可缺失。
- JSON 内的 `avatar_relpath`、`banner_relpath` 以及索引中的相对路径基于 `R`。Markdown 的相对链接基于**该 Markdown 所在目录**。动态、专栏原始 JSON 保留上游 URL，Markdown 可混用相对路径和远程链接。没有单独持久化的 URL 映射表。图片目录还可能有正文未引用的封面。

## 3. 视频与伴随文件

默认 `paths.filename_template` 为 `%(upload_date>%Y-%m-%d|unknown)s - %(title).120B [%(id)s].%(ext)s`。标题限制按字节，yt-dlp 还会处理系统不允许的文件名字符。自定义模板可能完全省略日期、标题或 ID。

| 相对 `V` 的文件 | 生成条件与含义 |
|---|---|
| `<S>.mp4`、`.mkv`、`.webm` 等 | `write_video`。`container` 控制合并偏好，单流或无需合并时实际容器由来源决定。补缺扫描也识别 `.flv .mov .avi`。 |
| `<S>.m4a` | `write_audio`。单选音频优先下载独立音轨，只有合流时从临时副本提取 M4A。同名 MP4 即使为空也会保留。音视频同选或利用已有视频时用 FFmpeg 抽取首条音轨，优先复制，必要时转 AAC。扫描还识别 `.mp3 .opus .ogg .mka .wav .flac .aac`。 |
| `<S>.info.json` | `write_info_json`。yt-dlp 输出的元数据对象。可能单独存在。 |
| `<S>.jpg`、`.png`、`.webp` 等 | `write_thumbnail`。`convert_thumbnail` 可为 `jpg/png/webp/none`，保留原格式时还可能见到 `.jpeg .avif` 等。 |
| `<S>.<lang>.<ext>` | `write_subtitles`。同作品可有多语言。`write_auto_subtitles` 在字幕开关启用时允许自动字幕。 |
| `<S>.danmaku.xml` | B 站 `write_danmaku` 通过名为 `danmaku` 的特殊字幕轨请求。按实际输出格式识别，独立于普通字幕开关。 |
| `<S>.comments.json`、`<S>.comments.md` | B 站扩展评论模块写入，详见第 8 节。也可能只在 `R/comments/` 找到。 |

视频可配置嵌入元数据、章节、字幕和封面。YouTube 还可按 SponsorBlock 分类剪辑。内嵌轨道、外置文件和原始平台轨道是三种不同信息。以成品实际流、时长和时间轴为准，必要时用 ffprobe 检查。后处理可能改变外置附件的保留情况。

B 站普通字幕和弹幕可以同时选择。弹幕始终作为 XML 原件单独保存，不参与普通字幕的 SRT、VTT 或 ASS 转换，也不参与视频内嵌。`subtitle_langs: ["all"]` 在未开启 `write_danmaku` 时排除 `danmaku` 轨。全量补缺和重试按展开后的语言忽略大小写匹配，保留原文件名。例如本地已有 `<S>.ZH.vtt`，平台提供 `zh` 和 `en` 时，仅补英文。

### 文件匹配

```text
2023-11-15 - 示例视频 [BV17x411w7KC].info.json
2023-11-15 - 示例视频 [BV17x411w7KC].zh-Hans.srt
2023-11-15 - 示例视频 [BV17x411w7KC].en.vtt
2023-11-15 - 示例视频 [BV17x411w7KC].mp4
2023-11-15 - 示例视频 [BV17x411w7KC].m4a
2023-11-15 - 示例视频 [BV17x411w7KC].jpg
```

1. 先识别 `.info.json`、`.comments.json`、`.comments.md`、`.danmaku.xml` 等复合后缀。字幕从右侧分离格式和语言。标题本身可以含句点、方括号和空格。
2. 用同目录、同完整名称 `S` 关联。字幕若存在 `<S>.<lang>.info.json`，先考虑这是无语言后缀的同名作品，再尝试去掉最后一段语言。不要用标题子串匹配。
3. 全量补缺优先读取同组元数据 `id`，再尝试从模板中的 `%(id)s` 或结尾 `[ID]` 提取。索引另允许 `display_id` 回退。只读重试恢复时，旧元数据缺少 `id` 且非播放列表，文件名解析出的 ID 和 `display_id` 都必须与任务 ID 完全一致。例如 `demo [BVdemo_p1].info.json` 中的 `{"display_id":"BVdemo_p1"}` 可用于恢复该分 P。此兼容规则不允许改写原件。
4. B 站仅在完整 ID 以 `_p<数字>` 结尾时按此约定拆分。例如 `BV1bK411W797_p2` 对应 `?p=2`。没有后缀的 ID 原样保留，不自动等同于第 1 P。按 ID 还可找回标题变更后位于不同文件组的附件。

### 3.1 元数据对象

`.info.json` 由 yt-dlp 序列化，属于开放结构。示例保留主要字段，不能据此断言本地视频、字幕或封面已下载。

```json
{
  "_type": "video",
  "id": "BV17x411w7KC",
  "title": "示例视频",
  "description": "示例简介",
  "uploader": "测试UP",
  "uploader_id": "23191782",
  "upload_date": "20231115",
  "duration": 120.5,
  "webpage_url": "https://www.bilibili.com/video/BV17x411w7KC",
  "extractor_key": "BiliBili",
  "chapters": [{"start_time": 0, "end_time": 120.5, "title": "开场"}]
}
```

| 上游字段 | 常见类型 | 用途 |
|---|---|---|
| `id`、`display_id` | str | 完整视频或分 P ID、展示 ID。索引至少要有其一才能建立视频记录。 |
| `bvid`、`aid`、`cid` | ID | 若有，分别为 B 站 BV 号、数字稿件号、内容分段标识。三者不可互换。 |
| `_type`、`extractor`、`extractor_key` | str | 对象类型、提取器和提取器键。若出现播放列表级元数据，按类型单独处理，不把它计作一个已保存的分 P。 |
| `_version`、`epoch` | obj、int | 提取器版本信息和提取时间。版本对象可含 `version`、`current_git_head`、`release_git_head`、`repository` 字符串。 |
| `title`、`fulltitle`、`alt_title`、`description` | str | 标题、完整标题、别名、简介。文件名可能截断。 |
| `webpage_url`、`webpage_url_domain`、`webpage_url_basename` | str | 原页面地址、域名、路径末段。优先用页面地址回链。 |
| `uploader`、`uploader_id`、`uploader_url` | str、ID、str | 上传者名称、标识和主页。 |
| `channel`、`channel_id`、`channel_url`、`channel_follower_count`、`channel_is_verified` | str、ID、str、int、bool | 频道、频道标识、主页、关注数及认证。频道 ID 与用户配置的目标 ID 分开。 |
| `upload_date`、`release_date`、`modified_date` | str | 上传、发布、修改日期，常为 `YYYYMMDD`。 |
| `timestamp`、`release_timestamp`、`modified_timestamp`、`created` | num | 上游时间，通常 Unix 秒。`created` 也用于 B 站列表发现评论。 |
| `duration`、`duration_string`、`start_time`、`end_time` | num、str、num、num | 秒数、展示时长和截取区间。 |
| `view_count`、`like_count`、`dislike_count`、`comment_count`、`repost_count`、`concurrent_view_count` | int | 各类互动或观看计数快照。缺失不等于零。 |
| `tags`、`categories`、`language`、`license`、`age_limit`、`availability` | str[]、str[]、str、str、int、str | 标签、分类、语言、许可、年龄限制、可见性。 |
| `is_live`、`was_live`、`live_status` | bool、bool、str | 直播状态。 |
| `playlist`、`playlist_id`、`playlist_title`、`playlist_index`、`playlist_count`、`n_entries` | str、ID、str、int、int、int | 列表上下文、位置及数量线索。列表序号不是独立作品标识。 |
| `series`、`season`、`episode`、`season_number`、`episode_number` | str、str、str、int、int | 系列、季、集及序号。 |
| `chapters[]` | obj | `start_time`、`end_time` 为秒，`title` 为章节标题。 |
| `thumbnail`、`thumbnails` | str、obj[] | 缩略图 URL、候选图。元素可含 `url`、`id`、`width`、`height`、`resolution`、`preference`。 |
| `subtitles`、`automatic_captions` | obj | 键为语言或轨道名，值为候选轨道对象数组。元素可含 `ext`、`url`、`name`、`data` 字符串。分别表示普通轨与自动轨来源，均不等于落盘清单。 |
| `formats` | obj[] | 可选格式列表。以下格式字段也可能直接出现在顶层，描述选中的格式。合并格式未必对应单一远端文件。 |
| `format_id`、`format`、`format_note`、`ext`、`container`、`protocol`、`resolution` | str | 格式标识、描述、备注、扩展名、容器、协议、分辨率。 |
| `audio_ext`、`video_ext`、`dynamic_range` | str | 音频和视频对应的扩展名及动态范围。扩展名可为 `none`，不能据此断言存在单独音频文件。 |
| `quality`、`preference`、`source_preference`、`language_preference` | num | 提取器用于选择格式的质量、总体、来源和语言偏好。 |
| `width`、`height`、`fps`、`vcodec`、`acodec`、`audio_channels`、`asr` | int、int、num、str、str、int、int | 宽高、帧率、视频和音频编码、声道数、采样率 Hz。编码为 `none` 可表示该流不存在。 |
| `tbr`、`vbr`、`abr`、`filesize`、`filesize_approx` | num | 总码率、视频和音频码率通常以 kb/s 表示，文件大小或估值以字节表示。 |
| `url`、`manifest_url`、`http_headers`、`fragments[]` | str、str、obj、obj | 临时资源地址、清单、请求头和分片信息。分片可含 `url`、`path`、`duration`。跨系统分发前检查敏感参数。 |

YouTube 另见 `location`（字符串，可能含位置信息）、`formats[].rows` 和 `formats[].columns`（整数，某些格式的布局参数，不能当作视频分辨率）、`subtitles.<lang>[].impersonate` 及 `automatic_captions.<lang>[].impersonate`（实采为布尔值，表示上游请求选项）。保留原值，不依据请求参数判定是否已下载。

其他可能出现的上游字段如下。

| 字段 | 常见类型 | 含义 |
|---|---|---|
| `_old_archive_ids` | str[] | 提取器曾使用的旧进度标识，例如 B 站的旧分 P 标识。只作为别名线索。 |
| `playlist_uploader`、`playlist_uploader_id`、`playlist_channel`、`playlist_channel_id`、`playlist_webpage_url` | str | 列表创建者、频道及列表页面，可能与视频的上传者不同。 |
| `track`、`album`、`artist`、`artists`、`release_year` | str、str、str、str[]、int | 音乐类内容的曲名、专辑、艺人及发行年份。 |
| `heatmap[]` | obj | 可选的观看热度区间，`start_time`、`end_time` 为秒，`value` 为热度数值。 |
| `live_chat` 等特殊字幕键 | obj[] | 可能出现在 `subtitles` 映射中。是否有独立文件取决于请求的轨道和下载结果。 |
| `aspect_ratio`、`available_at`、`has_drm`、`media_type`、`playable_in_embed` | num、int、bool、str、bool | yt-dlp 可能写出的播放比例、可用时间、DRM、媒体类型和嵌入播放标志。 |
| `downloader_options`、`_format_sort_fields` | obj、str[] | yt-dlp 可能写出的下载器选项及格式排序信息。它们属于上游开放字段，缺失时不能补默认值。 |

YouTube 示例保留了频道和语言轨道。示例中存在候选英文字幕，需另查本地文件才能确认归档结果。

```json
{
  "_type": "video",
  "id": "abc12345678",
  "title": "示例讲座",
  "channel": "示例频道",
  "channel_id": "UC0000000000000000000000",
  "uploader_id": "@demo",
  "webpage_url": "https://www.youtube.com/watch?v=abc12345678",
  "subtitles": {"en": [{"ext": "vtt", "name": "English", "url": "https://example.org/en.vtt"}]},
  "automatic_captions": {},
  "formats": [{"format_id": "demo", "ext": "mp4", "width": 1280, "height": 720, "fps": 30}]
}
```

yt-dlp 默认清理部分内部字段。不要依赖 `filepath`、`requested_formats`、`requested_subtitles` 或 `entries` 存在。格式对象可能随提取器增加字段。完整原件与可公开分发的脱敏副本应分开管理。

### 3.2 字幕和弹幕

| 格式 | 读取规则 |
|---|---|
| `.srt` | 字幕块通常由序号、`HH:MM:SS,mmm --> HH:MM:SS,mmm`、一行或多行文本组成，空行分块。 |
| `.vtt` | `WEBVTT` 文件头，时间小数点为 `.`。可有提示标识、位置设置、样式和注释。不要把它们当正文。 |
| `.ass` | 按 `[Events]` 段的 `Format` 解析 `Dialogue` 行，保留样式、时间和转义。文本中也可有逗号。 |
| `subtitle_format: original` | 保留来源格式。补缺识别的字幕扩展名还包括 `.lrc .ttml .srv1 .srv2 .srv3 .json3`。以扩展名和实际内容选择解析器。 |
| `.danmaku.xml` | B 站弹幕轨，保留 XML 原件。常见 `<i>` 下有多个 `<d p="…">文本</d>`。`p` 是上游逗号分隔属性，首项通常是视频内秒数。缺属性时也要保留文本。 |

示例文件 `2023-11-15 - 示例视频 [BV17x411w7KC].zh-Hans.srt`

```text
1
00:00:00,400 --> 00:00:02,100
第一行字幕
第二行字幕
```

语言代码保留原值，如 `zh-Hans`、`ai-zh`、`en-US`。同一语言的普通和自动字幕可能共用名称。没有可靠来源标记时将生成方式记为未知。后处理可另存 `(相对路径, 字幕块序号, 开始毫秒, 结束毫秒, 文本)`，原件仍保留全部时间码和样式。

## 4. 主页与合集

早期 `profile.json` 可能只有 `uid`、`fetched_at`、`user_info`、`relation_stat`、`upstat`。`collections` 缺失或为 null 时可读同目录 `collections.json`。已有空数组不据此替换。两个图片路径缺失时按未知处理。

`user_info` 中还可有 `sex`、`birthday`、`official`、`vip`、`live_room`、`school`、`profession`、`tags`、`fans_medal`、`pendant`、`nameplate`、`sys_notice`，统计中可有 `relation_stat.whisper`、`relation_stat.black`、`upstat.article`。这些可选平台属性、关系和个人资料不默认进入公开副本。

`R/profile/profile.json` 是目标主页的当前快照。`profile.md` 展示头像、横幅、账号信息、简介和公开合集。`assets/` 保存已成功本地化的图片。

| 项目字段 | 类型 | 含义 |
|---|---|---|
| `uid` | int | 从目标来源解析的 B 站 UID。 |
| `fetched_at` | str | 本次快照的 UTC 时间。 |
| `user_info` | obj | 用户信息原始对象。 |
| `relation_stat` | obj? | 关注统计。可选接口未取得数据时可为 null。 |
| `upstat` | obj? | 播放和点赞统计，可能不可用。 |
| `collections` | obj[] | 先合集后系列，合并 `items_lists.seasons_list` 和 `items_lists.series_list` 中的对象。 |
| `avatar_relpath`、`banner_relpath` | str? | 相对 `R` 的头像和横幅路径，未保存时为 null。 |

| 上游字段 | 常见类型 | 含义 |
|---|---|---|
| `user_info.mid`、`user_info.name`、`user_info.sign`、`user_info.level` | ID、str、str、int | 账号 ID、昵称、签名、等级。 |
| `user_info.official.title` | str | 认证说明。 |
| `user_info.face`、`user_info.top_photo`、`user_info.top_photo_v2.l_img` | str | 头像、首选横幅、备用横幅的 URL 或 BFS 路径。 |
| `relation_stat.follower`、`relation_stat.following` | int | 粉丝数、关注数。 |
| `upstat.archive.view`、`upstat.likes` | int | 累计播放和累计获赞。 |
| `collections[].meta` | obj | 有此对象时从中取下列字段，否则从元素本身取。 |
| `season_id`、`series_id`、`name`、`title`、`description`、`total` | ID、ID、str、str、str、int | 合集号、系列号、名称、备用标题、描述和平台声明的条目数。 |
| `collections[].archives` | obj[]? | 主页接口返回的原始预览，条数可以少于 `meta.total`。 |
| `collections[].members` | obj[]? | 开启 `archive.collection_members` 后分页取得的公开成员。数组顺序即列表顺序，每项保存 `aid`、`bvid` 和 `title`。缺失表示未采集，空数组表示已确认没有成员。 |

成员清单仅针对可识别的合集和系列。合集按平台默认顺序、系列按降序读取，在同一列表中按 `aid` 去除跨页重复，保留首次出现的位置。同一投稿可以出现在多个列表。成员清单不代表已下载对应视频。平台返回的总数与实收条数不符时，本次主页更新失败，保留原有主页。

```json
{
  "uid": 23191782,
  "fetched_at": "2026-01-02T03:04:05+00:00",
  "user_info": {
    "mid": 23191782, "name": "测试UP", "sign": "测试简介", "level": 6,
    "face": "https://i0.hdslb.com/bfs/face/avatar.jpg",
    "top_photo": "https://i0.hdslb.com/bfs/space/banner.jpg"
  },
  "relation_stat": {"follower": 12345, "following": 10},
  "upstat": {"archive": {"view": 99999}, "likes": 8888},
  "collections": [{"meta": {"name": "合集一", "total": 5, "season_id": 10}}],
  "avatar_relpath": "profile/assets/01_0a28a01c91.jpg",
  "banner_relpath": "profile/assets/02_cd3edb3d31.jpg"
}
```

`R/profile/collections.json` 与同次 `profile.json` 的 `collections` 数组相同，根节点没有包装对象。两者只入库一次。数组本身没有来源分界标记。优先读 `meta` 对象，否则读元素本身。仅有有效 `season_id` 时识别为合集，仅有有效 `series_id` 时识别为系列。两者都存在或都缺失时按未知类型保留原始对象和位置，不按数组顺序猜测或合并。例如 `{"meta":{"name":"未标注"}}` 应原样保留。当前只请求合集接口第一页，默认每页 20 条。空数组可能表示接口不可用，条目数也不保证等于账号全部合集数。

```json
[{"meta": {"name": "合集一", "total": 5, "season_id": 10}}]
```

## 5. 动态

示例目录 `R/dynamics/2023-11-15 - dyn_2/`。`dynamic.json` 直接保存接口返回的单个动态对象。没有项目附加的 `fetched_at`、`target_id`、`images` 清单或统一 `body` 键。常规同步从 `items[]` 取对象，失败重试也可能从详情的 `item` 获取。

```json
{
  "id_str": "dyn_2",
  "type": "DYNAMIC_TYPE_DRAW",
  "basic": {"comment_id_str": "2002", "comment_type": 11},
  "modules": {
    "module_author": {"name": "测试UP", "pub_ts": 1700000100},
    "module_stat": {"like": {"count": 20}, "comment": {"count": 3}, "forward": {"count": 0}},
    "module_dynamic": {
      "desc": {"text": "最新动态"},
      "major": {"draw": {"items": [{"src": "https://i0.hdslb.com/bfs/dyn/img1.jpg"}]}}
    }
  }
}
```

| 上游字段 | 常见类型 | 含义 |
|---|---|---|
| `id_str` | str | 动态标识。常规同步跳过缺失或空 ID 的项目。原链接为 `https://t.bilibili.com/<id_str>`。 |
| `type` | str | 平台动态类型，例如 `DYNAMIC_TYPE_WORD`、`DYNAMIC_TYPE_DRAW`、`DYNAMIC_TYPE_FORWARD`。允许其他值。 |
| `basic.comment_id_str`、`basic.comment_type` | ID、int | 评论对象 ID 和类型，缺省分别回退到动态 ID 和 17。上例的评论键为 `(11, "2002")`。 |
| `modules.module_tag.text` | str | `置顶` 用于增量扫描判断。 |
| `modules.module_author.name`、`.mid`、`.pub_ts`、`.pub_time` | str、ID、int、str | 发布者名称、账号、发布时间秒数和展示时间。目录日期使用 `pub_ts`。 |
| `modules.module_stat.like.count`、`.comment.count`、`.forward.count` | int | 点赞、评论、转发量。三个对象均直接位于 `module_stat` 下。 |
| `modules.module_dynamic` | obj | 话题、正文和关联内容，子字段见下表。 |
| `orig` | obj? | 被转发动态，沿用本节结构。可不完整或只剩不可见提示。转发者与原作者独立保留。 |

以下路径相对于 `modules.module_dynamic`。一个动态可以同时有说明文字和卡片。

| 路径 | 常见类型 | 读取方式 |
|---|---|---|
| `topic.name` | str | 话题名。 |
| `desc.text`、`desc.rich_text_nodes[]` | str、obj | 说明文字。Markdown 优先拼接非空节点数组。节点有 `type`、`text`、`orig_text`、`jump_url` 字符串，网页与话题节点可带链接。 |
| `major.opus.title`、`major.opus.summary` | str、obj | 图文标题与摘要。摘要沿用 `text`、`rich_text_nodes[]`。 |
| `major.opus.pics[].url`、`major.draw.items[].src` | str | 两类图集的图片 URL。 |
| `major.archive` | obj | 关联视频的 `title`、`bvid`、`jump_url`、`desc`、`cover` 字符串。 |
| `major.article` | obj | 关联专栏的 `title`、`jump_url`、`desc` 字符串及 `covers` 字符串数组。 |
| `major.common`、`major.none.tips` | obj、str | 通用卡片有 `title`、`jump_url`、`desc`、`cover`。后者为不可用提示。 |

#### 可见性、转发和扩展卡片

- `visible` 为布尔值。`modules.module_fold`、`module_dispute`、`module_interaction` 分别可能附带折叠、提示和互动信息。`modules.module_author` 还可有 `pub_action`、`pub_location_text`、`is_top`。保留 `basic.rid_str`、`in_audit`、`is_only_fans`、`editable`、`jump_url`、`aigc`，不把状态值解释为内容已删除。
- `orig.type="DYNAMIC_TYPE_NONE"` 可伴随 `orig.id_str="0"`。保留原对象。占位值不用于构造回链、去重或关联原动态。转发关系可以存在于原作者或原动态 ID 未知的记录中。
- `basic.comment_type` 还见过 14。`comment_id_str` 可以与动态 ID 不同。视频及专栏发布动态可能和原稿件共用同一评论区。

以下路径相对于 `modules.module_dynamic`，同样适用于直接转发的原动态。新增卡片提取标题和可用网页链接，不为此额外下载直播、音乐或关联视频。

| 载荷 | 观察到的字段与含义 |
|---|---|
| `major.archive` | `aid` 为数字稿件号的字符串，`duration_text` 为展示时长。`stat.play`、`stat.danmaku` 可为展示字符串，保留 `stat.vt`、`badge`、`enable_vt`、`disable_preview`、`premiere_online`、`stat_hidden`。 |
| `major.live_rcmd.content` | 采集样本中为 JSON 字符串，另有下游已展开成对象的副本。只在解析时展开。内部有 `type`、`live_play_info`、`live_record_info`。房间信息可含 `room_id`、`uid`、`live_status`、`title`、`cover`、`online`、`area_id`、`area_name`、`parent_area_id`、`parent_area_name`、`live_start_time`、`link`、`live_id`。 |
| `major.live`、`major.music` | `id`、`title`、`jump_url`、`cover`，直播还可有 `live_state`、`desc_first`、`desc_second`，音乐可有 `label`。 |
| `additional.ugc` | `additional.type=ADDITIONAL_TYPE_UGC` 时仍可能缺少对象。可含 `id_str`、`head_text`、`title`、`desc_second`、`jump_url`、`cover`、`duration`、`multi_line` 和 `stat`。 |

`dynamic.md` 包含作者、时间、类型、原链接、互动统计、正文和关联卡片。直接转发的原动态以引用块呈现。图像还会从 `orig` 递归提取。示例的本地图片为 `images/01_e8ee69ce3b.jpg`。图文摘要或卡片内容不代表关联稿件全文。

## 6. 专栏

示例目录 `R/articles/2023-11-15 - 深度长文 [cv987654]/`。`article.json` 同时保留列表元数据和可能取得的正文来源。

| 项目字段 | 类型 | 含义 |
|---|---|---|
| `cv_id` | str | 专栏号，不含 `cv`。原链接为 `https://www.bilibili.com/read/cv<cv_id>`。 |
| `opus_id` | str? | 优先取 `meta.dyn_id_str`，再取 `meta.opus_id`、`view.dyn_id_str`。 |
| `fetched_at` | str | UTC 抓取时间。 |
| `meta` | obj | 列表返回的专栏对象。旧失败记录重试时可能只含 ID、标题。 |
| `view` | obj? | 专栏详情接口对象，可含 `dyn_id_str`、`opus`、`content` 等。 |
| `opus_detail` | obj? | `view.opus` 对象或依据 `opus_id` 单独取得的详情。 |
| `html_text` | str? | `view.content` 中的非空 HTML 字符串，或回退请求得到的旧版页面 HTML。可能含整页，不能直接当可信页面执行。 |

```json
{
  "cv_id": "987654",
  "opus_id": null,
  "fetched_at": "2026-01-02T03:04:05+00:00",
  "meta": {
    "id": 987654, "title": "深度长文", "author": {"name": "测试UP"},
    "publish_time": 1700000000, "stats": {"view": 1000, "like": 80, "reply": 15}
  },
  "view": null,
  "opus_detail": null,
  "html_text": "<div id='read-article-holder'><p>专栏正文内容</p><img data-src='//i0.hdslb.com/bfs/art/p1.png' /></div>"
}
```

| `meta` 下的上游字段 | 常见类型 | 含义 |
|---|---|---|
| `id`、`dyn_id_str`、`opus_id` | ID | 专栏号及关联的图文标识。 |
| `title`、`summary`、`words` | str、str、int | 标题、摘要、平台字数。 |
| `author.name`、`author.mid`、`category.name` | str、ID、str | 作者、账号及分类。 |
| `publish_time`、`stats.view`、`stats.like`、`stats.reply` | int | 发布时间秒数、阅读、点赞和评论数。 |
| `origin_image_urls`、`image_urls` | str[] | 封面候选，前者非空时优先使用。 |

旧文件可能完全没有 `html_text`。`view.content` 可独立保留 HTML。`opus_detail.opus_id` 可能是超过 JavaScript 安全整数范围的整数，例如顶层 `"9007199254740993"` 对应嵌套整数 `9007199254740993`。先无损读取再比较。保留 `opus_detail.h5_content`、`version`、`pub_info` 和 `view.tags[]`，不要将平台版本当作契约版本。

`meta` 中还可有 `ctime`、`mtime`（Unix 时间线索）、`categories[]`、`banner_url`、`original`、`reprint`。`meta.stats` 除上表外还可含 `favorite`、`dislike`、`share`、`coin`、`dynamic` 等平台计数。保留原值，不把修改时间当作抓取时间。

### Opus 正文

`opus_detail` 有两种主要结构。先检查 `content.paragraphs[]`。没有直接段落数组时，读取 `item.modules[]` 或根级 `modules[]`。每个模块的 `module_top.display.album.pics[].url` 是顶部图片，`module_content.paragraphs[]` 是正文。保留原数组顺序。

```json
{
  "content": {
    "paragraphs": [
      {"para_type": 1, "text": {"nodes": [{"node_type": 1, "word": {"words": "段落内容", "style": {"bold": true}}}]}},
      {"para_type": 2, "pic": {"pics": [{"url": "https://example.org/figure.png"}]}}
    ]
  }
}
```

| `para_type` 数字或字符串 | 关联字段与类型 |
|---|---|
| `1` / `PARA_TYPE_TEXT`、`4` / `PARA_TYPE_QUOTE` | `text.nodes[]` 为正文或引用节点。 |
| `2` / `PARA_TYPE_PIC` | `pic.pics[].url` 为图片 URL 字符串。 |
| `3` / `PARA_TYPE_LINE` | 分隔线，无需正文。 |
| `5` / `PARA_TYPE_LIST` | `list.style` 为整数，1 表示有序列表，其他按无序展示。`list.items[].nodes[]` 为列表项节点。 |
| `6` + `text.nodes[]` | 见过 `format.list_format.level` 和 `order`，依层级、序号和节点渲染列表项。 |
| `9` + `text.nodes[]` | `format.heading_type` 为标题级别线索。例如 1 生成二级标题，保留文章主标题。 |
| `6` / `PARA_TYPE_LINK_CARD` + `link_card` | `link_card.card.title`、`link_card.card.jump_url` 为卡片标题和链接。 |
| `7` / `PARA_TYPE_CODE` | `code.lang`、`code.content` 为语言和代码文本。 |

数字类型依接口和载荷解释。优先保留可识别的 `text.nodes[]`，未知类型有文字时按普通段落处理，不生成虚假的链接卡片。遇到无法识别的段落或无法渲染的扩展文字节点时，如有 HTML 正文，尝试补入缺失文字。补入的文字可能位于末尾，精确顺序仍以原始段落为准。例如 `{"para_type":6,"format":{"list_format":{"level":1,"order":1}},"text":{"nodes":[{"node_type":1,"word":{"words":"检查水位"}}]}}`。

| 节点 `node_type` 或 `type` | 字段与含义 |
|---|---|
| `1` / `TEXT_NODE_TYPE_WORD` | `word.words` 文本。`word.style` 下 `bold`、`italic`、`strikethrough` 为样式标志。 |
| `2` / `TEXT_NODE_TYPE_RICH` | `rich.text` 或 `rich.orig_text` 为文字，`rich.jump_url` 为链接。 |
| `3` / `TEXT_NODE_TYPE_FORMULA` | `formula.latex_content` 为 LaTeX 字符串。 |
| `4` / `TEXT_NODE_TYPE_EMOJI` | `emoji.text` 为表情文本。 |

`article.md` 先写标题、作者、发布时间、专栏号、分类、链接和统计，再依次尝试渲染 Opus、旧 HTML 正文、`meta.summary`。均无可用内容时只有头部。**存在 Markdown 文件不保证取得全文**。处理时区分全文、摘要和仅元数据，保留无法识别的原始节点。配图来自 Opus、HTML 和封面候选，落在同目录的 `images/`。

## 7. 收藏夹

`R/favorites/index.md` 是公开收藏夹总览，列出名称、Media ID、条目数、清单链接。`fav_777_参考资料.md` 逐行展示序号、作品 ID、标题、原作者、时长、收藏日期和链接。实际接收以各 `fav_*.json` 为准。该模块只保存清单，不会因收藏关系下载条目对应的媒体。

```json
{
  "fetched_at": "2026-01-02T03:04:05+00:00",
  "folder": {"id": 777, "title": "参考资料", "media_count": 1},
  "medias": [
    {"bvid": "BV17x411w7KC", "title": "收藏的视频", "upper": {"name": "别人UP"}, "duration": 120, "fav_time": 1700000000}
  ]
}
```

| 字段 | 类型 | 来源与含义 |
|---|---|---|
| `fetched_at` | str | 项目字段，抓取 UTC 时间。 |
| `folder` | obj | 项目键，值为平台的单个收藏夹对象。 |
| `medias` | obj[] | 项目键，按分页顺序合并的资源对象数组，允许为空。 |
| `folder.id`、`folder.title` | ID、str | 收藏夹 Media ID 和名称。没有有效 ID 的文件夹跳过。 |
| `folder.media_count`、`folder.mtime`、`folder.ctime` | int | 平台条目数、修改时间和创建时间。数量可能与实际数组长度不同。 |
| `medias[].bvid`、`.id`、`.type` | str、ID、int | 资源 BV 号、备用资源号、类型。缺 BV 号时不要强行拼视频链接。 |
| `medias[].title`、`.upper.name`、`.upper.mid` | str、str、ID | 资源标题、原作者、作者 ID。失效条目可能只有部分字段。 |
| `medias[].duration`、`.fav_time` | num、int | 时长秒数和收藏时刻的 Unix 秒数。 |

`_md_filename` 只在渲染总览时临时添加。总览可能沿用旧版本，或只列出本轮成功与跳过的文件夹。重命名后旧文件可能仍在，应按 `folder.id` 归为同一收藏夹。

## 8. 评论与回复

本节描述 B 站评论。YouTube 精选评论的载体、主键、回复结构和取样范围见[音乐图片与社区内容](#13-音乐图片与社区内容)。

### 8.1 存放位置与载体

播放列表级 `.info.json` 可以有同名 `.comments.json`。即便播放列表不计入分 P 视频数量，也应使用它的标题、稿件号和页面地址恢复旧评论的关联。

每个评论包由 JSON 和同名 Markdown 组成。没有视频、动态或专栏正文时，评论也可独立归档。

| 载体 | JSON 相对路径 | `type` 与 `oid` |
|---|---|---|
| 视频 | `V/<S>.comments.json` | `1` 和数字稿件号的字符串。优先读 `aid`，否则按 `bvid`、`id`、`display_id` 取标识，完整 BV 号末尾的 `_p<数字>` 去掉后再转稿件号。例如 `BV17x411w7KC_p2` 和 `BV17x411w7KC_p1` 共用评论区 `(1, "170001")`，视频记录仍用各自完整 ID。不要用分 P 的 `cid`。 |
| 专栏 | `R/articles/<目录>/comments.json` | `12` 和不带 `cv` 的专栏号。 |
| 动态 | `R/dynamics/<目录>/comments.json` | `basic.comment_type` 与 `basic.comment_id_str`，回退规则见第 5 节。 |
| 独立评论 | `R/comments/<type>-<oid>.json` | 例如 `1-170001.json`、`11-2002.json`。用包内字段判断载体。 |

本地发现依次扫描视频、专栏、动态。视频只检查 `R` 和 `R/videos` 直接子文件中的 `*.info.json`。平台列表还能补充没有本地载体的对象。同一目标本轮按 `(type, oid)` 去重。已有独立评论包且旁置位置没有文件时，可继续写入独立位置。同一稿件多个分 P 优先复用已有旁置评论包。不能要求每份分 P 文件旁都有一份评论。

### 8.2 评论包的完整项目字段

| 字段 | 类型 | 含义 |
|---|---|---|
| `oid` | str | 评论区对象 ID。来源可能是数字，保存时转字符串。 |
| `type` | int | 平台评论区类型。内部与重试记录中也称 `rtype`。 |
| `carrier_kind` | str? | `video`、`article` 或 `dynamic`。新版必写，历史评论包可缺省。 |
| `carrier_title`、`source_url` | str? | 所属内容标题和来源页面。动态的标题可能由动态 ID 生成。新版必写，历史评论包可缺省。 |
| `up_uid` | int? | 当前归档目标的 B 站 UID，用于判断 UP 主身份。新版写入。历史评论包可能缺少该字段，导入时从目标配置或相邻载体推断。 |
| `fetched_at` | str | 本次抓取 UTC 时间。 |
| `total_count` | int? | 平台游标 `all_count`，不可用时为 null。包含范围由平台决定。 |
| `strategy` | obj | 本次筛选参数，字段见下四行。 |
| `strategy.top_n` | int | 非置顶热门根评论上限，0–500，默认 50。 |
| `strategy.include_pinned` | bool | 是否提取首页置顶，默认 true。 |
| `strategy.include_up_replies` | bool | 是否识别热门列表中 UP 主参与的评论，默认 true。 |
| `strategy.max_sub_replies_per_root` | int | 每条根评论保留的子回复上限，0–100，默认 20。 |
| `pinned` | obj[] | 从首页 `top.upper` 和 `top_replies` 提取，按评论 ID 去重。 |
| `top` | obj[] | 热门根评论，排除已经收录的置顶 ID。受抓取页数和 `top_n` 限制。 |
| `up_replied` | obj[] | 从 `top` 选出的 UP 主相关根评论，**同一条也保留在 `top`**。 |

历史版本的评论包可能缺少 `carrier_kind`、`carrier_title`、`source_url`、`up_uid`。下游必须按可选字段读取。对于位于动态、专栏或视频旁的评论包，载体类型、标题和来源地址可由相邻原始 JSON 推断。无法推断时保留空值，不应拒绝整个评论包。索引优先使用包内 `carrier_kind`，其次采用旁置位置指示的载体。独立旧包有 `type` 时，1、12、11/17 分别回退到 `video`、`article`、`dynamic`，未知类型保留空串。显式类型优先，例如动态关联稿件评论时可能有 `type=1` 和 `carrier_kind="dynamic"`。

```json
{
  "oid": "170001",
  "type": 1,
  "fetched_at": "2026-01-02T03:04:05+00:00",
  "total_count": 3,
  "strategy": {
    "top_n": 50,
    "include_pinned": true,
    "include_up_replies": true,
    "max_sub_replies_per_root": 20
  },
  "pinned": [
    {"rpid": 100, "member": {"mid": 23191782, "uname": "测试UP"}, "content": {"message": "置顶勘误"}, "replies": []}
  ],
  "up_replied": [
    {
      "rpid": 200, "ctime": 1700000100, "like": 55, "rcount": 1,
      "member": {"mid": "42", "uname": "读者"}, "content": {"message": "请问出处？"},
      "up_action": {"reply": true},
      "replies": [{"rpid": 201, "member": {"mid": 23191782, "uname": "测试UP"}, "content": {"message": "见简介"}}]
    }
  ],
  "top": [
    {
      "rpid": 200, "ctime": 1700000100, "like": 55, "rcount": 1,
      "member": {"mid": "42", "uname": "读者"}, "content": {"message": "请问出处？"},
      "up_action": {"reply": true},
      "replies": [{"rpid": 201, "member": {"mid": 23191782, "uname": "测试UP"}, "content": {"message": "见简介"}}]
    }
  ],
  "carrier_kind": "video",
  "carrier_title": "示例视频",
  "source_url": "https://www.bilibili.com/video/BV17x411w7KC",
  "up_uid": 23191782
}
```

### 8.3 单条评论和子回复

三个数组中的元素均为平台评论对象。项目可能补取、替换或截断 `replies`。以下路径相对于每条评论或回复。

| 上游字段 | 常见类型 | 含义 |
|---|---|---|
| `rpid_str`、`rpid` | str、ID | 优先取字符串 ID，再取 `rpid`。缺少有效 ID 的根评论不会进入精选列表。 |
| `root`、`parent`、`oid`、`type` | ID、ID、ID、int | 若平台提供，分别为根评论、直接父评论、所属对象及类型。层级也可由数组位置推断到根评论。 |
| `member.mid`、`member.uname` | ID、str | 作者 ID 和昵称。把 ID 转为字符串与 `up_uid` 比较判断是否为 UP 主本人。 |
| `content.message` | str | 正文，允许换行、空白或空内容。 |
| `ctime`、`like`、`rcount` | int | 评论时间戳、点赞数、平台声明的子回复数。 |
| `up_action.reply` | bool 或标志值 | 平台报告的 UP 主回复标志。 |
| `replies[]` | obj | 子回复，沿用本表。数组可缺失、为 null 或为空。 |

#### 评论的扩展字段

- `oid_str`、`mid_str`、`root_str`、`parent_str`、`dialog_str` 对应平台 ID 的字符串形式。`root` 指根评论，`parent` 指直接父评论，`dialog` 是平台对话标识，三者不能互换。`mid` 和 `member.mid` 也可提供作者 ID。原件保留直接回复关系，结构表的 `root_rpid` 只表示所属根评论。
- 保留 `dynamic_id`、`dynamic_id_str`、`note_cvid`、`note_cvid_str`、`invisible`、`reply_control`、`parent_reply_member`、`card_label`。`up_action.like` 与 `up_action.reply` 区分。`member` 可含头像、签名、认证及等级等个人资料。
- `content.jump_url` 为链接映射，元素可有 `title`、`pc_url`。`emote` 为表情映射，元素可有 `text`、`url`。`members[]`、`at_name_to_mid`、`at_name_to_mid_str` 表达提及关系，`topics_meta` 为话题信息。保留未知结构。
- `content.pictures[]` 可含 `img_src`、`img_width`、`img_height`、`img_size`、`top_right_icon`、`play_gif_thumbnail`，同级可有 `picture_scale`。新渲染的 Markdown 可链接远程附图，索引可检索图片标记、链接标题、表情和提及名称。结构表 `content` 保留消息文本。出现 URL 不代表图片已下载，不自动下载评论附件。

**上例去重后只有两条根评论 `100`、`200` 和一条子回复 `201`。** 根评论 `200` 同时标为热门及 UP 主参与，`201` 的根为 `200`。依次遍历 `pinned`、`up_replied`、`top`，包括每项的 `replies`，以 `(type, oid, rpid)` 合并并保留全部来源标签。不要把三个数组长度相加。

只要热门根评论作者是 UP 主、`up_action.reply` 为真，或现有子回复有 UP 主，均可能归入 `up_replied`。置顶和 UP 主相关根评论会尝试补取子回复。普通热门评论只保留已有回复并截断。评论包是精选快照，`total_count`、`rcount` 和实际保存数量可以不同。Markdown 分组三次展示，可能重复，子回复展示还会合并换行。结构化后处理优先使用 JSON。

## 9. 下游接收与更新

### 9.1 建议的导入顺序

1. **确定来源**。为每个目标记录来源仓库、平台、目标 ID 和根目录。保留文件原始相对路径。读取文件内的本地引用时限制在交付根目录内，拒绝越界引用。将 HTML、Markdown、外部链接和附件作为外部输入处理。
2. **先保存原件**。按目标递归列举完成的文件，记录相对路径、大小和内容摘要。跳过临时文件。优先在同步结束后接收。若边写边读，遇到文件变化或 JSON 解析失败，稍后再读，不能用空对象覆盖有效数据。
3. **再识别内容**。先识别固定目录和复合后缀，再关联媒体组。保留缺少载体的评论、缺少视频的字幕以及未知文件。正文提取结果、向量等派生数据另存，回指原件及其版本。
4. **按内容更新**。同目标、同路径、相同字节跳过。新路径先接收，再按逻辑键归组。相同路径内容发生改变时更新快照，需保留历史的接收方自行留存旧版。相同作品的新语言、新分 P 和新文件角色分别追加。
5. **处理冲突**。同一 ID 出现不同路径时，保留来源路径和原件。可比较有效 `fetched_at` 判断同类快照的新旧。没有可靠时间时保留冲突记录。一次扫描没看到某文件、某次刷新没选到某评论，都不能据此推断源对象已删除。

### 9.2 各类文件的变化方式

| 场景 | 实际行为与接收建议 |
|---|---|
| 增量同步 | 视频主要按 ID 和分 P 进度判断。已归档只说明处理过，不能据此假设所有附件都存在。 |
| 全量补缺 `sync --full` | 对仍能发现的候选，按当前选择检查非空本地文件及字幕语言。模板无法匹配时可能重复获取。从已有视频提取音频时优先用当前列表和详情筛选，历史元数据仅作补充。全量扫描不保证逐文件校验或恢复上游已不可见的作品。 |
| B 站分 P | 已存最大 P 号不能代表总数。全量补缺和整稿重试都会核对缺少总数的已存作品，包括原单 P 作品。播放列表元数据不抵扣任何分 P。首次整稿下载也校验分 P 列表。接口失败、列表为空或页码不连续时报告失败并保留重试任务。 |
| 写入保护 | 增量、全量和重试均检查实际输出路径。已有媒体不再写入内嵌信息，同名字幕和封面不会因格式转换被覆盖或删除。进度丢失时，增量同步可用匹配的已选非空字幕或封面恢复进度。旁置元数据归属冲突时保留文件并报告失败。 |
| 零字节文件 | 仅重取本次选中、位于目标目录或配置的临时目录内且能确认归属的普通空文件。模板中的 ID 须与平台结果一致。本地提取音频也检查空 M4A 的归属，旁置元数据损坏、属于播放列表或 ID 冲突时不替换。临时文件不交付下游。补缺扫描和离线重建排除归档内配置的临时目录。视频或音频成品缺失或为空时不为该媒体写入成功进度。 |
| 未提供所选字幕 | 可能没有新文件、没有失败记录。缺文件还可能由未选择、权限、限流或后处理导致，不能单凭缺席判断原因。 |
| 字幕失败但视频成功 | 允许已存视频和失败队列记录同时存在。重试依当前配置和本地缺项重新计划。先入库成功文件，后续再接收字幕。 |
| 重试恢复 | 按作品或分 P 核对归属，将已有和新补齐的元数据、字幕一起索引，再恢复进度。归属冲突或恢复失败的部分保留重试任务，不影响其他分 P。例如 P1 已齐全、P2 下载失败时，恢复 P1 并只重试 P2。 |
| 过滤与缺少字幕 | 已选文件齐全时也要先筛选，被排除的作品或分 P 不新增进度。已有匹配字幕、其余所选文件齐全且平台未提供其他候选语言时，可以恢复进度。 |
| 同语言多种字幕格式 | 增量恢复和重试均按路径索引已有的 SRT、VTT。例如 `demo [BVdemo].zh.srt` 和 `demo [BVdemo].zh.vtt` 可分别检索。原件不变。 |
| 主页 | 每次成功抓取可重写当前 JSON、合集数组和 Markdown。目录没有按日期保留全部历史快照。 |
| 动态、专栏 | 增量按 ID 跳过已归档内容。全量检查缺失文件，补图从现存 JSON 获取来源，可新增图片并改写 Markdown 图片链接。不要只观察 JSON 的修改时间。 |
| 收藏夹 | 增量依据条目数、修改或创建时间、标题摘要及文件存在情况跳过。全量可重新获取列表。同名文件内容可变。 |
| 评论 | `--refresh-comments` 可强制刷新。`refresh_recent_days` 大于 0 时按载体发布时间判断近期对象，已有有效记录的自动刷新至少间隔 12 小时。`--full` 本身不强制刷新全部评论。 |
| 缩小选择或上游删除 | 同步不会据此清空旧原件。路径迁移、重命名和清理应由接收方单独确认。 |

例如第一批只有 `示例 [BV17x411w7KC].zh.srt`，第二批补入同名 `.mp4`，第三批增加 `.en.srt`。下游应得到一件作品、三份文件和两条语言轨道。重复导入第三批后数量不变。若第四批仅更新评论包，只更新对应评论及其派生数据。

### 全量补缺的边界

`--full` 只处理本轮能发现且已选中的对象。运行前可加 `--dry-run`。同步进度不能证明每个附件都已保存，补缺也不验证所有已有文件的字节完整性。

| 内容 | 有进度但缺文件时的行为 |
|---|---|
| 视频、音频、字幕和封面 | 按当前筛选、命名和可用轨道检查已选文件，见上表 |
| 动态、专栏 | 全量按文件内 ID 识别已改名的条目目录。JSON 缺失时重新采集，保留同路径已有 Markdown。只有 Markdown 缺失时从本地 JSON 渲染。已有 JSON 不因补图重写 |
| 动态和专栏图片 | 开启图片下载时按本地 JSON 的图片 URL 补图，可更新 Markdown 图片链接 |
| 评论 | 对仍可发现的载体，JSON 缺失时重新采集并保留已有同名 Markdown。仅 Markdown 缺失时用本地包渲染。显式刷新另按新快照处理 |
| 主页和收藏夹 | 主页按快照更新，收藏夹全量重新读取，增量也检查 JSON 和 Markdown 是否存在 |

重新采集得到的是当前平台快照，可能与历史 Markdown 不同。上游已删除的内容无法保证恢复。首次动态、专栏正文成功但部分图片失败时，保留正文和进度，模块报告失败，按 `extra.image_source` 排队补图。主页图片部分失败时报告失败，下一次同步主页再尝试，不新建独立图片清单。

## 10. 同步状态

以下路径相对于 `paths.state_dir`。本节描述运维数据，接收内容可跳过。错误文本、路径和请求 URL 可能含环境信息，向外提供前检查并脱敏。

### 10.1 增量进度

UTF-8 文本，每行一个记录。视频文件通常是 `<extractor> <id>`。扩展模块按第一次空白拆为键与可选的元数据，读取时忽略空行和 `#` 注释行。更新元数据可能重写文件，不能用上次的字节偏移量追踪所有变更。

| 路径 | 行示例 | 含义 |
|---|---|---|
| `archives/<target_id>.txt` | `bilibili BV1bK411W797_p2` 或 `youtube abc12345678` | 视频、分 P 或独立伴随文件的进度。提取器名字由写入方决定。 |
| `archives/<target_id>.dynamics.txt` | `dyn_2` | 动态 ID。 |
| `archives/<target_id>.articles.txt` | `cv987654` | 带 `cv` 的专栏号。 |
| `archives/<target_id>.favorites.txt` | `fav:777 count=1\|mtime=\|title=54709db3b7dc` | 收藏夹键及变更指纹。 |
| `archives/<target_id>.comments.txt` | `video:170001 2026-01-02T03:04:05+00:00` | 载体键和最后成功抓取时间。另有 `article:987654`、`dynamic:11:2002` 等键。 |

收藏夹指纹的分隔符为竖线，依次是 `media_count`、`mtime`（回退到 `ctime` 或空串）、标题 UTF-8 的 SHA-1 前 12 个十六进制字符。进度时间与包内时间分别生成，允许略有差异。主页无同类进度文件。`.sync.lock` 用于写入互斥，文件存在本身不能证明正在同步。

### 10.2 失败队列

`failed.jsonl` 为当前待重试集合。下方完整示例占一行。队列为空时文件可能不存在或为空文件。

```json
{"target_id":"bili_test","platform":"bilibili","url":"https://www.bilibili.com/video/BV17x411w7KC","video_id":"video:170001","title":"评论: 示例视频","error":"timeout","attempts":1,"failed_at":"2026-01-02T03:04:05+00:00","item_type":"comment","extra":{"carrier_kind":"videos","oid":"170001","rtype":1,"title":"示例视频","json_path":"comments/1-170001.json","md_path":"comments/1-170001.md","archive_key":"video:170001"}}
```

| 项目字段 | 类型 | 含义 |
|---|---|---|
| `target_id`、`platform`、`url` | str | 目标 ID、平台、失败对象的来源地址。 |
| `video_id`、`title` | str? | 对象标识和标题。非视频任务也使用 `video_id` 保存动态 ID、`cv…` 或评论载体键。 |
| `error`、`attempts`、`failed_at` | str、int、str | 最近错误、记录失败的累计次数（初始 1）、最近失败的 UTC 时间。 |
| `item_type` | str | `video`、`dynamic`、`article`、`comment`、`music`、`comment_images`、`card_images`、`youtube_comment`、`youtube_community`，旧记录省略时按 `video`。 |
| `extra` | obj | 类型特有的重试上下文，默认空对象。 |

| `item_type` | `extra` 的字段 |
|---|---|
| `video` | 通常为 `{}`，具体补哪些内容在重试时重新判断。 |
| `dynamic` | `dynamic_id` 为字符串。补图失败另有 `image_source`，指向目标内对应的 JSON。 |
| `article` | `cv_id` 为不带前缀的字符串，`meta` 为专栏列表对象。补图失败也可含 `image_source`。 |
| `comment` | `carrier_kind` 为 `videos/articles/dynamics/music` 等原始类别，`oid` 为字符串，`rtype` 为整数，`title`、`json_path`、`md_path`、`archive_key` 均为字符串。路径通常相对 `R`，历史数据可能为绝对路径。与成品的单数 `carrier_kind` 和 `type` 区分。 |
| `music` | 使用 `video_id` 中的 AU 标识及作品地址重试。 |
| `comment_images`、`card_images` | 用来源摘要查找映射，队列地址采用 `biliyt://image/<来源摘要>`。 |
| `youtube_comment`、`youtube_community` | 已知时保留 `channel`，`video_id` 分别存视频或帖子 ID，列表失败时可为空。 |

队列按 `(target_id, item_type, url)` 合并，重复失败更新字段、合并 `extra` 并递增次数。成功处理的记录可被移除。模块级接口错误、主页和收藏夹等失败不一定进入队列，故队列长度与报告失败数可不同。

- B 站整稿重试拆分后，仍失败的分 P 各自使用带 `?p=N` 的 URL，取代整稿记录。指定分 P 的重试只处理该 P。
- B 站评论主列表明确返回 `12061` 或 `12002` 时，跳过该评论区，移除匹配的评论失败记录。保留已有原件、索引和进度，不写入空评论包或新成功标记。旧失败记录需在同步或重试时重新确认关闭。缺少快照本身不能证明评论区已关闭。
- 带 `extra.image_source` 的动态或专栏补图任务在补齐或确认图片已齐全后移除。关闭 `archive.download_images` 时跳过并保留该任务。

动态详情重试必须提供非空 `id_str` 且与任务 ID 一致。专栏按不带 `cv` 的 ID 比较。缺少或冲突时不得写入其他对象、登记成功进度或删除失败任务。例如请求动态 `42` 却返回 `{"id_str":"99"}`，应保留任务 `42`。旧专栏任务没有列表对象时仍可用已有 ID 和标题构造元数据。

### 10.3 运行报告

历史报告可能只有 `started_at`、`finished_at`、`mode`、`targets`。缺少 `warnings` 时按空列表读取。缺少 `run_id` 时保留来源路径、时间与摘要，不按空 ID 合并。历史专项流程出现过 `yt_only_backfill`，保留未知模式，当前 CLI 写入模式见下表。


`reports/run_<run_id>.json` 和 `last_run.json` 写入同一份报告。后者随下一次保存覆盖。按 `run_id` 去重。CLI 演练不落运行报告。

```json
{
  "started_at": "2026-01-02T03:04:00+00:00",
  "finished_at": "2026-01-02T03:04:05+00:00",
  "mode": "sync",
  "targets": [{
    "target_id": "bili_test",
    "target_name": "测试UP",
    "platform": "bilibili",
    "url": "https://space.bilibili.com/23191782/upload/video",
    "discovered": 2, "already_archived": 1, "filtered_out": 0, "downloaded": 1, "failed": 0,
    "dry_run": false, "errors": [],
    "module_stats": {"videos": {"discovered": 2, "already_archived": 1, "saved": 1, "failed": 0}}
  }],
  "run_id": "68a4efc2-656c-4342-b604-ef9c2d35c1cb",
  "warnings": []
}
```

| 项目字段 | 类型 | 含义 |
|---|---|---|
| `run_id`、`mode` | str | 默认 UUID v4、操作模式。CLI 落盘为 `sync` 或 `retry_failed`。 |
| `started_at`、`finished_at` | str | 起止 UTC 时间。 |
| `warnings`、`targets` | str[]、obj[] | 运行警告、目标汇总。控制台后续警告未必写入已保存的报告。 |
| `targets[].target_id`、`.target_name`、`.platform`、`.url` | str | 目标 ID、显示名、平台、标准化的目标列表 URL。 |
| `targets[].discovered`、`.already_archived`、`.filtered_out` | int | 发现数、已归档数、过滤或跳过数。重试时发现数为待处理记录数。 |
| `targets[].downloaded`、`.failed` | int | 新保存和失败的任务数量。分 P、图片或多个文件可合计为一个候选项。 |
| `targets[].dry_run`、`.errors` | bool、str[] | 演练标志、目标级错误文本。 |
| `targets[].module_stats` | obj | 模块名到统计对象的映射。可能为空，特别是重试。 |
| `module_stats.<模块>` | obj | 每项有四个整数 `discovered`、`already_archived`、`saved`、`failed`。键可为 `videos`、`profile`、`dynamics`、`articles`、`favorites`、`comments`、`music`、`comment_images`、`card_images`、`community`、`circuit_breaker`。最后一项表示鉴权或风控中断。 |
| `module_stats.comments.closed` | int? | 已确认关闭或访问受限的评论区数。非零时提供，计入目标 `filtered_out`。具体结论看平台状态。 |
| `module_stats.comment_images.closed`、`module_stats.card_images.closed` | int? | 依据有效缺失证据跳过的图片来源数。图片按来源计数，多个来源可复用同一对象。 |

例如发现 2 个评论区，保存 1 个，另 1 个已关闭，评论模块报告为 `{"discovered":2,"already_archived":0,"saved":1,"failed":0,"closed":1}`。旧报告没有单独统计关闭数，读取时可按 0 展示。下游无需修改评论原件或重建评论索引。

`sync` 正常完成返回 0，加载配置或参数处理失败可返回 1，汇总出现失败返回 2，写锁冲突返回 3。退出码 2 时仍可能有成功落盘的文件。运行报告只提供汇总，无法列出每份新增文件。

## 11. SQLite 检索索引

`state/biliyt.db` 当前数据库结构版本为 **3**。以下是新建数据库的全部业务表与检索列。接入历史库时按列名读取。SQLite 自身的序列表、FTS5 内部表、WAL 和共享内存不属于业务对象。

部分历史库将版本 2 用于 `profile_snapshots.snapshot_id` 和 `sync_runs.run_id` 两个可空 TEXT 列。它们可以保留，但不能据此推断全文表已有 `local_path`。程序打开旧库时按实际列迁移，保留检索记录。迁移时可从 `videos.subtitle_relpath` 恢复部分字幕路径，其余历史命中的路径可通过重新索引原件补齐。

- `INTEGER`、`REAL`、`TEXT` 分别为整数、实数、文本。`PK` 为主键，`?` 表示表定义允许 NULL，`= 0` 表示默认值为 0。`FTS` 为虚拟表列。标志用 0 或 1，后缀 `_json` 的文本需要再次进行 JSON 解析。
- `id` 自增行号不能跨重建关联。`target_id` 对应配置目标。内容路径使用相对 `R` 的正斜线路径。数据库可能存在旧路径、空值或未索引的原件。
- `biliyt db rebuild` 扫描原件写入索引。`--reset` 会先删除并重建全库表，无法从当前原件恢复完整的主页历史或运行历史。未重置时，旧评论、旧成员以及历史标志可能留在索引里。当前快照应读对应 JSON。
- 播放列表及缺少 `id` 和 `display_id` 的元数据不计入视频数。视频元数据和评论包严格按 UTF-8 解码，非法字节会导致该文件报错。视频元数据无法解析或字段无法写入 SQLite（如 `"duration": {"seconds": 12}`）时，记录文件错误并继续重建。可读的 SRT、VTT 和评论包仍独立入索引，独立字幕用相对路径作为检索标识。重建不修改原件。
- 具体列来自 [db.py](src/biliyt/db.py)。第 3–8 节的字段解释也适用于这些派生列。各表的业务唯一约束与下游推荐的跨仓库逻辑键分别列出。

### `schema_migrations` 迁移记录

主键 `version`。

| 列名 | 类型 | 含义 |
|---|---|---|
| `version` | INTEGER PK | 结构版本 |
| `applied_at` | TEXT | 应用时间（UTC） |
| `description` | TEXT? | 迁移说明 |

### `profiles` 最新主页

主键 `target_id`。

| 列名 | 类型 | 含义 |
|---|---|---|
| `target_id` | TEXT PK | 配置目标 ID |
| `platform` | TEXT | 来源平台 |
| `uid` | TEXT? | UID 字符串 |
| `name` | TEXT? | 昵称 |
| `sign` | TEXT? | 简介 |
| `level` | INTEGER? | 等级 |
| `official_title` | TEXT? | 认证标题 |
| `follower` | INTEGER? | 粉丝数 |
| `following` | INTEGER? | 关注数 |
| `archive_views` | INTEGER? | 累计播放 |
| `likes` | INTEGER? | 累计获赞 |
| `avatar_relpath` | TEXT? | 头像相对路径 |
| `banner_relpath` | TEXT? | 横幅相对路径 |
| `collections_json` | TEXT? | 合集和系列数组 |
| `raw_json` | TEXT? | 仅 user_info 对象 |
| `updated_at` | TEXT | 主页快照时间或写入时间 |

### `profile_snapshots` 主页统计历史

历史快照按目标和 `snapshot_id` 识别。无 ID 的当前快照按目标、时间和四项统计避免重复追加。

| 列名 | 类型 | 含义 |
|---|---|---|
| `id` | INTEGER PK | 自增行号 |
| `target_id` | TEXT | 目标 ID |
| `fetched_at` | TEXT | 快照时间 |
| `follower` | INTEGER? | 粉丝数 |
| `following` | INTEGER? | 关注数 |
| `archive_views` | INTEGER? | 累计播放 |
| `likes` | INTEGER? | 累计获赞 |
| `snapshot_id` | TEXT? | 历史文件的快照 ID，当前快照可空 |

### `videos` 视频元数据

唯一键 `(target_id, video_id)`。

| 列名 | 类型 | 含义 |
|---|---|---|
| `id` | INTEGER PK | 自增行号 |
| `target_id` | TEXT | 目标 ID |
| `platform` | TEXT | 平台 |
| `video_id` | TEXT | 完整视频或分 P ID |
| `aid` | TEXT? | B 站数字稿件号字符串 |
| `title` | TEXT? | 标题 |
| `description` | TEXT? | 简介 |
| `uploader` | TEXT? | 上传者名称 |
| `upload_date` | TEXT? | 上传日期，通常 YYYY-MM-DD |
| `duration` | REAL? | 时长（秒） |
| `view_count` | INTEGER? | 播放量 |
| `like_count` | INTEGER? | 点赞数 |
| `comment_count` | INTEGER? | 评论数 |
| `webpage_url` | TEXT? | 页面地址 |
| `subtitle_text` | TEXT? | 选中一份字幕的提取文本 |
| `video_relpath` | TEXT? | 视频文件路径 |
| `info_json_relpath` | TEXT? | 元数据路径 |
| `subtitle_relpath` | TEXT? | 代表字幕路径 |
| `thumbnail_relpath` | TEXT? | 封面路径 |
| `raw_json` | TEXT? | info.json 对象 |
| `archived_at` | TEXT | 行首次建档时间 |
| `updated_at` | TEXT | 行更新时间 |
| `audio_relpath` | TEXT? | 同名视频音轨，优先 M4A。独立 AU 音乐另见 audio 表。 |

### `dynamics` 动态

唯一键 `(target_id, dynamic_id)`。

| 列名 | 类型 | 含义 |
|---|---|---|
| `id` | INTEGER PK | 自增行号 |
| `target_id` | TEXT | 目标 ID |
| `dynamic_id` | TEXT | id_str |
| `dynamic_type` | TEXT? | 动态类型 |
| `published_at` | TEXT? | 展示时间 |
| `pub_ts` | INTEGER? | 发布 Unix 秒 |
| `author_name` | TEXT? | 作者名 |
| `text_content` | TEXT? | 提取的本条正文 |
| `markdown_content` | TEXT? | Markdown 全文 |
| `is_forward` | INTEGER = 0 | 是否为转发，失效的原动态也可为 1 |
| `orig_dynamic_id` | TEXT? | 原动态 ID |
| `orig_text` | TEXT? | 原动态提取文字 |
| `like_count` | INTEGER? | 点赞数 |
| `comment_count` | INTEGER? | 评论数 |
| `forward_count` | INTEGER? | 转发数 |
| `comment_oid` | TEXT? | 评论对象 ID |
| `comment_type` | INTEGER? | 评论类型 |
| `images_json` | TEXT? | 本地图片相对路径数组 |
| `folder_relpath` | TEXT? | 动态目录相对路径 |
| `raw_json` | TEXT? | dynamic.json 对象 |
| `archived_at` | TEXT | 建档时间 |

### `articles` 专栏

唯一键 `(target_id, cv_id)`。

| 列名 | 类型 | 含义 |
|---|---|---|
| `id` | INTEGER PK | 自增行号 |
| `target_id` | TEXT | 目标 ID |
| `cv_id` | TEXT | 不带 cv 的专栏号 |
| `opus_id` | TEXT? | 关联图文 ID |
| `title` | TEXT? | 标题 |
| `category` | TEXT? | 分类名称 |
| `published_at` | TEXT? | 展示时间 |
| `pub_ts` | INTEGER? | 发布 Unix 秒 |
| `summary` | TEXT? | 摘要 |
| `text_content` | TEXT? | 提取的纯文本 |
| `markdown_content` | TEXT? | Markdown 全文 |
| `words` | INTEGER? | 字数 |
| `view_count` | INTEGER? | 阅读数 |
| `like_count` | INTEGER? | 点赞数 |
| `reply_count` | INTEGER? | 回复数 |
| `images_json` | TEXT? | 本地图片相对路径数组 |
| `folder_relpath` | TEXT? | 专栏目录相对路径 |
| `raw_json` | TEXT? | article.json 对象 |
| `archived_at` | TEXT | 建档时间 |

### `comments` 按评论 ID 展开的根评论和直接子回复

唯一键 `(target_id, rtype, oid, rpid)`。数据库版本 3 在事务内合并旧版不同载体下的同一评论，更新全文命中并保留历史置顶、UP 主参与标记。载体已知优先，其次按项目 UTC 抓取时间取较新记录，同一时刻优先视频或专栏。记录代表快照的标题、路径和来源，其他快照的原件仍分别保留。重建计数按本轮不同评论身份计算。检索展示 ID 不替代业务键。

例如视频包收录 `[101,102]`，发布动态收录 `[101,103]`，两者均为 `(1,"52")` 时合计三条。另一评论区 `(17,"52")` 的 101 单独计算。

| 列名 | 类型 | 含义 |
|---|---|---|
| `id` | INTEGER PK | 自增行号 |
| `target_id` | TEXT | 目标 ID |
| `carrier_kind` | TEXT | 载体种类 |
| `oid` | TEXT | 评论对象 ID |
| `rtype` | INTEGER | 评论区类型 |
| `rpid` | TEXT | 评论 ID |
| `root_rpid` | TEXT? | 所属根评论 ID，根评论自身为空 |
| `author_mid` | TEXT? | 作者 ID |
| `author_name` | TEXT? | 作者名 |
| `is_up` | INTEGER = 0 | 作者是 UP 主 |
| `is_pinned` | INTEGER = 0 | 被收录为置顶 |
| `has_up_reply` | INTEGER = 0 | 根评论被列入 up_replied、作者为 UP 主、已收录直接子回复有 UP 主，或平台标记回复。子回复自身仅按集合和平台标记。0 不证明没有参与，历史 1 可保留 |
| `content` | TEXT? | 正文 |
| `like_count` | INTEGER? | 点赞数 |
| `ctime` | INTEGER? | 发表 Unix 秒 |
| `published_at` | TEXT? | 展示时间 |
| `fetched_at` | TEXT | 抓取时间，原包缺失时新索引写空字符串，避免将重建时间当成采集时间 |

### `favorites` 收藏夹

唯一键 `(target_id, media_id)`。

| 列名 | 类型 | 含义 |
|---|---|---|
| `id` | INTEGER PK | 自增行号 |
| `target_id` | TEXT | 目标 ID |
| `media_id` | TEXT | 收藏夹 ID |
| `title` | TEXT? | 标题 |
| `media_count` | INTEGER? | 写入时 medias 数组长度 |
| `updated_at` | TEXT | 索引更新时间 |

### `favorite_items` 收藏夹成员

唯一键 `(target_id, media_id, bvid)`。

| 列名 | 类型 | 含义 |
|---|---|---|
| `id` | INTEGER PK | 自增行号 |
| `target_id` | TEXT | 目标 ID |
| `media_id` | TEXT | 收藏夹 ID |
| `bvid` | TEXT | bvid 或资源 id 字符串 |
| `title` | TEXT? | 条目标题 |
| `upper_name` | TEXT? | 原作者名 |
| `duration` | INTEGER? | 时长（秒） |
| `fav_time` | TEXT? | 收藏日期，按 UTC+8 转换 |
| `url` | TEXT? | BV 号对应的页面链接，无法推导时为空串 |

### `sync_runs` 同步运行记录

主键 `id`。

| 列名 | 类型 | 含义 |
|---|---|---|
| `id` | INTEGER PK | 自增行号 |
| `mode` | TEXT | 运行模式 |
| `started_at` | TEXT | 开始时间 |
| `finished_at` | TEXT | 结束时间 |
| `summary_json` | TEXT | 第 10 节的完整报告对象 |

### `search_fts` FTS5 全文索引

`trigram` 分词，只有 `title` 和 `body` 参与全文匹配。

| 列名 | 类型 | 含义 |
|---|---|---|
| `target_id` | FTS? | 目标 ID |
| `kind` | FTS? | 检索类型 |
| `item_id` | FTS? | 下表定义的标识 |
| `display_title` | FTS? | 展示标题 |
| `title` | FTS? | 检索标题，评论可为空 |
| `body` | FTS? | 检索正文 |
| `published_at` | FTS? | 展示日期或时间 |
| `source_url` | FTS? | 源页面 URL |
| `local_path` | FTS? | 相对目标目录的原件路径 |

### 派生文本与图片的来源

- 字幕检索提取支持 SRT 和 VTT 的小时或分秒时间码。忽略 VTT 头、NOTE、STYLE、REGION 块和时间码前的提示标识。数字正文如 `2026` 保留。字幕原件仍是时间、样式和逐字内容的依据。
- 专栏 `text_content` 先取本地 Markdown 转出的非空文字，保留手工编辑的优先权。对旧渲染器遗漏的标题、列表及扩展段落，仅在派生文本补充缺失节点。Markdown 缺失时依次尝试 `opus_detail`、`view.opus`、`html_text`、`view.content`、`opus_detail.h5_content`、`meta.summary`。只有摘要或标题仍可建立记录，不能据此断定正文完整。
- 动态、专栏重建的 `images_json` 只接收条目 `images/` 目录中非空的 JPG、JPEG、PNG、WebP、GIF 和 AVIF 文件。忽略分片、临时文件和其他扩展名，不校验图片解码结果。
- 旧归档无需改名或补字段。新规则影响派生内容。重建时，若同一目标、评论区类型、对象 ID 和评论 ID 的历史记录只有空载体类型，新快照能确定类型时会合并旧行并保留历史置顶、UP 主参与标记。未被当前快照覆盖的历史评论仍可能保留。需要清除历史索引时先备份状态，确认能接受第 11 节所述历史记录损失，再对全部目标使用 `biliyt db rebuild --reset`。

### 检索命中与文件定位

| `kind` | `item_id` | `local_path` |
|---|---|---|
| `video` | 视频 ID 或展示 ID | 优先 `.info.json`，可回退到视频路径。 |
| `subtitle` | 已知时为视频 ID，否则独立索引可用字幕相对路径 | 具体语言的字幕文件。多条轨道可以共用 ID。 |
| `dynamic` | 动态 ID | 对应 `dynamic.json`。 |
| `article` | `cv<cv_id>` | 对应 `article.json`。 |
| `comment` | `<carrier_kind>:<oid>:<rpid>` | 所在评论包的 JSON。多条命中可指向同一个文件。 |
| `audio` | `au<数字>` | 音乐详情。 |
| `youtube_comment` | `<视频 ID>:<评论 ID>` | 精选评论包。 |
| `community` | 帖子 ID | `post.json`。 |

- `ArchiveDB.search()` 返回 `SearchHit` 列表。每项有八个字符串字段 `target_id`、`kind`、`item_id`、`title`（展示标题）、`snippet`（匹配片段）、`published_at`、`source_url`、`local_path`。未知链接和路径可为空串，日期可为 `unknown`。读取前检查路径和文件是否存在。
- 字幕全文索引扫描 SRT、VTT。`videos` 中代表字幕优先选择 `ai-zh.srt`、`zh-Hans.srt`、`zh-CN.srt`、`zh.srt`、`zh-Hant.srt`、`en.srt`，其他匹配项靠后。全文表按字幕路径区分语言。检索文本会去除部分时间码、标记和相邻重复行，不能据此重建字幕。
- 主页和收藏夹写结构表，没有对应的全文检索类型。仅有音视频、弹幕或图片也不保证生成可搜索的行。视频同伴文件自动定位范围比补缺扫描窄，默认只寻找同名 MP4、MKV、WebM 和 JPG、PNG、WebP。
- `ArchiveDB.stats()` 返回 `db_path`（字符串）、`size_bytes`（整数字节数）、`counts`（除迁移记录以外的上述表名到整数行数的映射）。`rebuild_target_from_disk()` 返回 `profiles`、`videos`、`subtitles`、`dynamics`、`articles`、`favorites`、`comments` 以及下列 11 张扩展表各自的整数计数。二者均为程序内返回值，不另写 JSON 文件。

扩展表的来源和关联规则见第 13 节。表内 `relpath` 及以 `_relpath` 结尾的字段均相对 R。`raw_json` 是用于建索引的对象，恢复以源文件为准。

### `audio` 独立音乐

| 字段 | SQLite 类型 |
|---|---|
| `target_id` | TEXT PK |
| `audio_id` | TEXT PK |
| `uid` | TEXT? |
| `title` | TEXT? |
| `intro` | TEXT? |
| `duration` | REAL? |
| `dynamic_id` | TEXT? |
| `rtype` | INTEGER? |
| `oid` | TEXT? |
| `registered` | INTEGER |
| `detail_relpath` | TEXT? |
| `media_relpath` | TEXT? |
| `cover_relpath` | TEXT? |
| `raw_json` | TEXT? |

### `audio_assets` 音乐登记文件

| 字段 | SQLite 类型 |
|---|---|
| `target_id` | TEXT PK |
| `audio_id` | TEXT |
| `relpath` | TEXT PK |
| `size` | INTEGER? |
| `sha256` | TEXT? |
| `status` | TEXT |

### `image_sources` 图片来源和对象

| 字段 | SQLite 类型 |
|---|---|
| `target_id` | TEXT PK |
| `scope` | TEXT PK |
| `url_sha256` | TEXT PK |
| `status` | TEXT |
| `relpath` | TEXT? |
| `sha256` | TEXT? |
| `size` | INTEGER? |
| `width` | INTEGER? |
| `height` | INTEGER? |
| `reason` | TEXT? |
| `evidence_relpath` | TEXT? |
| `evidence_sha256` | TEXT? |

### `image_evidence` 不可用图片证据

| 字段 | SQLite 类型 |
|---|---|
| `target_id` | TEXT PK |
| `scope` | TEXT PK |
| `url_sha256` | TEXT PK |
| `kind` | TEXT PK |
| `relpath` | TEXT? |
| `sha256` | TEXT? |
| `size` | INTEGER? |
| `decoded` | INTEGER? |
| `width` | INTEGER? |
| `height` | INTEGER? |
| `status` | TEXT? |

### `comment_images` 评论图片引用

| 字段 | SQLite 类型 |
|---|---|
| `target_id` | TEXT PK |
| `scope` | TEXT PK |
| `url_sha256` | TEXT PK |
| `ref_index` | INTEGER PK |
| `rtype` | INTEGER |
| `oid` | TEXT |
| `rpid` | TEXT |
| `position` | INTEGER |
| `width` | INTEGER? |
| `height` | INTEGER? |

### `card_images` 卡片封面引用

| 字段 | SQLite 类型 |
|---|---|
| `target_id` | TEXT PK |
| `scope` | TEXT PK |
| `url_sha256` | TEXT PK |
| `ref_index` | INTEGER PK |
| `dynamic_id` | TEXT |
| `origin` | TEXT |
| `kind` | TEXT |
| `position` | INTEGER |

### `youtube_comment_sections` YouTube 评论包

| 字段 | SQLite 类型 |
|---|---|
| `target_id` | TEXT PK |
| `video_id` | TEXT PK |
| `channel` | TEXT? |
| `title` | TEXT? |
| `at` | TEXT? |
| `relpath` | TEXT |
| `received` | INTEGER? |
| `scanned_roots` | INTEGER? |
| `duplicates` | INTEGER? |
| `not_selected` | INTEGER? |
| `reply_count` | INTEGER? |
| `replies_at_request_limit` | INTEGER? |
| `max_depth` | INTEGER? |
| `raw_json` | TEXT? |

### `youtube_comments` YouTube 评论及回复

| 字段 | SQLite 类型 |
|---|---|
| `target_id` | TEXT PK |
| `video_id` | TEXT PK |
| `comment_id` | TEXT PK |
| `parent` | TEXT |
| `depth` | INTEGER |
| `position` | INTEGER |
| `is_pinned` | INTEGER? |
| `root_position` | INTEGER? |
| `text` | TEXT? |
| `author` | TEXT? |
| `author_id` | TEXT? |
| `time_text` | TEXT? |
| `timestamp` | INTEGER? |
| `raw_json` | TEXT? |

### `youtube_comment_status` YouTube 评论区状态

| 字段 | SQLite 类型 |
|---|---|
| `target_id` | TEXT PK |
| `video_id` | TEXT PK |
| `channel` | TEXT? |
| `at` | TEXT? |
| `status` | TEXT? |
| `partial` | INTEGER? |
| `sort_unconfirmed` | INTEGER? |
| `capped` | INTEGER? |
| `reported` | INTEGER? |
| `relpath` | TEXT |
| `raw_json` | TEXT? |

### `community_posts` 社区帖子

| 字段 | SQLite 类型 |
|---|---|
| `target_id` | TEXT PK |
| `post_id` | TEXT PK |
| `channel` | TEXT? |
| `author` | TEXT? |
| `text` | TEXT? |
| `published_relative` | TEXT? |
| `observed_at` | TEXT? |
| `url` | TEXT? |
| `relpath` | TEXT |
| `raw_json` | TEXT? |

### `community_images` 社区帖图片

| 字段 | SQLite 类型 |
|---|---|
| `target_id` | TEXT PK |
| `post_id` | TEXT |
| `relpath` | TEXT PK |
| `size` | INTEGER? |
| `position` | INTEGER? |
| `sha256` | TEXT? |
| `width` | INTEGER? |
| `height` | INTEGER? |
| `status` | TEXT |

## 12. 实现对照

| 核对内容 | 代码入口 |
|---|---|
| 目标目录、模板、选择项 | [config.py](src/biliyt/config.py)、[options.py](src/biliyt/options.py) |
| 缺项识别、分 P、字幕失败及独立音频 | [outputs.py](src/biliyt/outputs.py)、[downloader.py](src/biliyt/downloader.py)、[media.py](src/biliyt/media.py) |
| 主页、动态、专栏、收藏夹、评论及原始对象 | [archiver.py](src/biliyt/bilibili/archiver.py)、[client.py](src/biliyt/bilibili/client.py) |
| Markdown、图片名及 BV 与数字稿件号的关联 | [render.py](src/biliyt/bilibili/render.py)、[identifiers.py](src/biliyt/bilibili/identifiers.py) |
| 状态、报告、索引和 CLI 行为 | [state.py](src/biliyt/state.py)、[db.py](src/biliyt/db.py)、[cli.py](src/biliyt/cli.py) |
| 音乐、评论图片、卡片封面 | [music.py](src/biliyt/bilibili/music.py)、[attachments.py](src/biliyt/bilibili/attachments.py) |
| YouTube 评论与社区帖、两站扩展索引 | [youtube/](src/biliyt/youtube/)、[extra_index.py](src/biliyt/extra_index.py) |

## 13. 音乐图片与社区内容

### 13.1 来源与路径

所有路径均相对第 2 节的目标根 R。配置决定同步时采集的内容，离线重建按已有文件识别，不依赖模块开关。常规视频封面按第 3 节处理，主页、动态和专栏正文配图按第 4–6 节处理。

| R 下路径 | 主程序模块 | 关系来源 |
|---|---|---|
| `audio/` | `music` | 详情、登记及作品文件 |
| `comment_images/` | `comment_images` | 评论区、评论 ID、图片位置 |
| `card_images/` | `card_images` | 承载动态、来源和卡片类别 |
| `comments/` 和其下的 `status/` | YouTube `comments` | 视频 ID、评论 ID 与父 ID |
| `community/` | YouTube `community` | 频道、帖子 ID 和配图位置 |

运行日志、网络诊断、失败队列、Cookie 和本地派生数据库不属于内容。单独交付某一类时，保留其在 R 下的相对路径。

### 13.2 B 站独立音乐

已观察到的成品为 `audio/au<数字>/au<数字>.m4a`、同名 `.json` 和同目录 `cover.jpg`。识别实际封面扩展名。详情来自音频稿件，`id` 为数字稿件号，`uid` 为投稿人，另有 `title`、`intro`、`cover`、`duration`、`lyric`、`statistic` 等开放字段。保留原对象。不能根据详情里的链接断言存在本地歌词或视频。独立音乐不计为 BV 分 P 音轨。 新采音乐的扩展名按探测到的容器选择，歌词存在时保留为 `lyrics.lrc`。

`audio/registry.json` 的 `total` 对应 `items` 长度。每项的 `id` 带 `au` 前缀，`owner` 对应详情的 `uid`，`title` 是标题，`dynamic` 为关联动态 ID，`comment_key` 用冒号连接 B 站评论的类型与对象号，`probe` 为探测结果。仅按登记的关系关联，不能从标题推断。`files` 的键相对 **audio 目录**，值包含 `size` 和文件字节的 `sha256`。登记中的动态与评论可分开交付。缺少登记时保留文件并标注缺少关系证据。

例如登记项片段 `{"id":"au42","owner":7,"comment_key":"14:42","dynamic":"93"}` 将作品关联到评论区 `(14,"42")` 和动态 `"93"`。文件键 `au42/au42.m4a` 定位到 `R/audio/au42/au42.m4a`。

### 13.3 B 站评论配图和卡片封面

两类文件各有自己的根目录 `F`，分别为 `R/comment_images` 和 `R/card_images`。同一张图片可被多次引用。以下关系不依赖 SQLite。

1. `F/links.json` 是按来源 URL 分组的对象，每个值是有序引用数组。以文件中的原始键字符串编码为 UTF-8 求 SHA-256，得到 `url_sha256`。不要再次改写查询串或重新规范化 URL。
2. 评论图片来自精选根评论及其回复的 `content.pictures`。每个引用含 `section`、`rpid`、`position`、`width`、`height`。例如 `{"section":"1:52","rpid":"101","position":2,"width":640,"height":480}` 指评论区 `(1,"52")` 中评论 `"101"` 的第 2 张图。序号从 1 开始，来源宽高允许缺失或为空。相同评论在多个分组中出现时按评论区和评论 ID 识别。
3. 卡片引用是三元素数组 `[动态ID,来源,卡片类别]`，例如 `["93","forwarded","live"]`。来源为 `author` 或 `forwarded`，动态 ID 始终是承载这次引用的动态。已见类别有 `live`、`ugc`、`music`。按原顺序保留重复引用。索引按相同三元组在映射中的出现次序从 1 计数，原数组没有第四个位置字段。关联封面不证明相关作品已归档或属于目标作者。
4. `F/images.jsonl` 每行包含 `url_sha256`、`sha256`、`path`、`size`、`width`、`height`。用前者匹配来源，用后者核对实际文件字节。`path` 相对 F，形式为 `objects/<内容摘要前两位>/<内容摘要>.<实际扩展名>`。多个来源可以共享同一对象。按实际路径读取，不从来源 URL 猜扩展名。
5. 若提供 `F/unavailable.json`，以来源摘要查找 `reason`、`evidence`、`evidence_sha256`。证据路径相对 F。证据可能分别登记 `original`、`preview`、`render`，文件项可含 `path`、`bytes`、`sha256`、`decoded`、`width` 和 `height`。缺失、截断的原件和可解码的预览分开报告。没有成功记录或缺失证据的引用保持未决。

来源映射和证据可能含敏感链接。仅在获准的交付范围内处理。独立图片仍可按路径保存，缺失映射时不推断归属。公开分发不能直接照搬内部映射和诊断文件。

### 13.4 YouTube 精选评论

`comments/<视频 ID>.json` 的 `id` 与文件名中的完整视频 ID 相同。`channel` 是频道 ID，`title` 为视频标题，`at` 为采集时间，`published_time_source` 说明发布时间来源。同名 Markdown 便于阅读，结构化处理以 JSON 为准。此格式和 B 站 `comments/<type>-<oid>.json` 按目标平台区分。

| 字段 | 含义 |
|---|---|
| `policy` | 实采值为 `{"sort":"top","pinned":true,"top_non_pinned":50,"max_root_scan":51,"reply_request_per_thread":20,"only_available":true}`。只覆盖平台返回的精选范围。 |
| `pinned`、`top` | 置顶和选中的非置顶主评论 ID 数组，两者互斥。保留顺序。 |
| `comments` | 按所选主评论及其回复展开的对象数组。键为视频 ID 与评论 `id`。主评论的 `parent` 为字符串 `root`，回复指向同一视频内的直接父评论 ID。允许多层，校验父项存在且无环。 |
| `received`、`scanned_roots` | 实际接收数量和去重后扫描的主评论数。 |
| `duplicates`、`not_selected` | 重复条目数、未选中的评论及回复数。两者与 `comments` 长度之和等于 `received`。 |
| `reply_count`、`replies_at_request_limit`、`max_depth` | 已收回复数、直接回复达到请求上限的入选主线程数、最大深度。主评论深度为 0。 |

评论对象的必要关联字段为 `id` 和 `parent`。实际保留的可选字段有 `text`、`author`、`author_id`、`author_is_uploader`、`author_is_verified`、`like_count`、`is_favorited`、`is_pinned`、`_time_text`、`timestamp`。保留平台相对时间文本。提取器估算的时间戳不能作为精确发布时间。

例如以下片段包含一个主评论和一条回复。

```json
{
  "id": "demoVideo01",
  "pinned": [],
  "top": ["a"],
  "comments": [{"id":"a","parent":"root"},{"id":"b","parent":"a"}],
  "reply_count": 1
}
```

每个有结论的视频可独立交付 `comments/status/<视频 ID>.json`，包含 `id`、`channel`、`at` 和 `status`。保留已有的 `partial`、`sort_unconfirmed`、`capped`、`reported`，缺失字段不推断为零或完整。状态 `saved` 和 `empty` 对应有内容和空的正文包。`closed`、`restricted`、`top_unavailable` 可以单独存在。热门只返回标题不算空评论。按视频 ID 关联，并核对采集时间，旧快照与新状态可能来自不同轮次。

### 13.5 YouTube 社区帖

`community/<帖子 ID>/post.json` 按 `channel` 和 `id` 识别。另有 `author`、`published_relative`、`text`、`runs`、`pictures`、`attached_kinds`、`url`、`observed_at`。最后一项是观测时间。`runs` 按正文顺序保存，可含 `text`、`channel`、`video`、`list` 和 `url`。已交付的纯文字帖中各段文字拼接为 `text`，`pictures` 和 `attached_kinds` 均为空数组。同目录 `post.md` 保存正文和帖子链接。

有图时 `pictures` 保留来源描述。已下载图片登记在 `images[]` 中，字段为 `position`（从 1 开始）、`path`（相对帖子目录）、`sha256`、`size`、`width` 和 `height`。本地文件为 `images/<三位序号>-<内容摘要>.<扩展名>`。来源描述不能证明文件已保存。本轮真实样本为纯文字帖。

### 13.6 独立接收与更新

沿用第 9 节。按实际交付根、目标、相对路径和内容判断变化，保留未知键和未能关联的原件。同一帖子、评论包或登记表刷新时分别记录文件变化。不能把一次精选快照中不再出现的评论当成已删除。所有来自文件的路径必须限制在其声明的根内，无需联网访问正文中的 URL。

分别报告可解析关系、缺件、冲突和不可公开项。重建只读归档文件，不能恢复平台未返回的内容或曾经使用的同步进度。
