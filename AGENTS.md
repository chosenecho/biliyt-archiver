# AGENTS.md

## 项目

Python 3.11+ 创作者内容归档 CLI，基于 yt-dlp、Bilibili WBI Web API 和 SQLite FTS5。

产品需求见 [PRD.md](PRD.md)，使用说明见 [README.md](README.md)，模块与数据流见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 常用命令

```bash
uv sync
uv run biliyt --help
uv run pytest -q -ra
uvx ruff check src tests
uv build
```

## 工程约束

- `downloads/` 是归档内容的唯一事实来源。
- `state/archives/` 管理增量进度，`state/failed.jsonl` 管理失败重试。
- SQLite 仅用于检索，使用相对路径，支持离线重建。
- 保持 `global → platform → target` 逐字段配置继承，区分未设置与显式覆盖。
- `StateStore` 所有写入必须持有 `self._lock`，保留进程互斥机制。
- 保持已有配置、归档格式及同步状态兼容。
- 禁止提交真实配置、凭据、运行状态及归档数据。

## 开发原则

- 数据安全与正确性优先于性能和代码精简。
- 保持实现简单，避免重复机制、过度抽象和预设未来需求。
- 不引入重复的持久化清单及不必要的恢复框架。
- 产品、使用方式或配置发生变化时，同步更新相关文档。
- 修改输出目录、文件命名、数据结构、字段或更新规则时，同步更新 [DATA_CONTRACT.md](DATA_CONTRACT.md) 中的定义和示例。

## 测试规则

- 按[测试矩阵](ARCHITECTURE.md#7-测试矩阵)验证改动。修复缺陷时补回归用例。
- 改代码后跑完整 pytest、Ruff 和 `git diff --check`。只改文档时核对链接、命令和格式。
- 自动化测试离线运行。联网抽验用隔离目录和临时凭据，结束后清理。跳过或受阻的项目单独说明。
- 涉及兼容性时跑 `uv run python tests/upgrade.py`，优化性能时用 `tests/benchmark.py` 对比相同输入的结果和耗时。发布前构建并验证安装。
