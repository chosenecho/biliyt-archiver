# AGENTS.md

Coding-agent context for `biliyt` (`chosenecho/biliyt-archiver`), a Python 3.11+ CLI that incrementally archives Bilibili creators and YouTube channels via `yt-dlp`, Bilibili WBI Web APIs (`curl_cffi`), and local SQLite FTS5.

## Commands

- Install dependencies: `uv sync`
- Run full test suite (offline): `uv run pytest -v`
- Lint: `uvx ruff check src tests`
- Build wheel & sdist: `uv build`
- Run CLI locally: `uv run biliyt --help`

**Windows venv quirk**: If `.venv\Scripts\python.exe` fails to load `_ssl`/`_ctypes` DLLs, run tests/CLI with system Python matching `.venv`'s Python version (see `.venv\pyvenv.cfg`):

```powershell
$env:PYTHONPATH = "$PWD\.venv\Lib\site-packages;$PWD\src"
python -m pytest -v
```

## Architecture & Invariants

- **Storage boundary**: `downloads/` is the canonical source of truth (media, `.info.json`, `.srt`, `.md`, `.json`, images). `state/archives/` and `state/failed.jsonl` track incremental sync and retries. `state/biliyt.db` is a disposable, rebuildable SQLite FTS5 search index using paths relative to `download_dir` (`biliyt db rebuild --reset`).
- **Keep code & tests pragmatic**: Do not add shadow manifest layers, OS syscall fault-injection tests, or speculative recovery frameworks. Keep tests offline (`tmp_path` + fakes/stubs) focused on real failure modes.
- **Three-layer config merge**: `resolve_target()` in `src/biliyt/config.py` layers `global -> platform -> target` using `model_fields_set`. Preserve unset-field inheritance and keep `config.example.yaml` valid YAML.
- **Thread-safe state**: `downloader.py` runs concurrent workers (`rate_limit.concurrency` 1–8). Any `StateStore` write path must hold `self._lock` in `src/biliyt/state.py`.
- **Security**: Keep `config.yaml`, `cookies/`, `state/`, `downloads/`, `*.cookies.txt` untracked and never log real cookies or proxy credentials.
