# AGENTS.md

Coding-agent context for `biliyt` (`chosenecho/biliyt-archiver`), a Python 3.11+ CLI that incrementally archives Bilibili creators and YouTube channels via `yt-dlp`, Bilibili WBI Web APIs (`curl_cffi`), and local SQLite FTS5.

## Commands

- Install dependencies: `uv sync`
- Run full test suite (offline): `uv run pytest -v`
- Run a single test file: `uv run pytest tests/test_config.py -v`
- Lint: `uvx ruff check src tests` (config lives in `pyproject.toml`)
- Build wheel & sdist: `uv build`
- Run CLI locally: `uv run biliyt --help` (or `biliyt --help` when installed globally via `uv tool install`)

**Windows venv quirk**: On some Windows setups `.venv\Scripts\python.exe` fails to load `_ssl`/`_ctypes` DLLs. When that happens, run tests and CLI using system Python with site-packages on `PYTHONPATH`:

```powershell
$env:PYTHONPATH = "$PWD\.venv\Lib\site-packages;$PWD\src"
python -m pytest -v
```

## Invariants & Conventions

- **Three-layer config merge**: `resolve_target()` in `src/biliyt/config.py` layers `global -> platform -> target` using `model_fields_set`. Preserve unset-field inheritance when adding options; never overwrite inherited values with defaults.
- **Thread-safe state**: `downloader.py` runs concurrent video workers (`rate_limit.concurrency` 1–8). Any new `StateStore` write path must hold the internal lock in `src/biliyt/state.py`.
- **Hybrid storage boundary**: Store media binaries, `.md`, `.srt`, and raw `.json` under `downloads/`. Store structured metadata and FTS5 indexes in `state/biliyt.db` using POSIX paths relative to `download_dir` so archives stay portable and `biliyt db rebuild` remains lossless.
- **Schema migrations**: Never mutate existing SQLite tables in-place without adding an idempotent migration version in `schema_migrations` (`src/biliyt/db.py`).
- **Packaged config template**: `pyproject.toml` force-includes root `config.example.yaml` into the wheel as `biliyt/config.example.yaml` so `biliyt init` works outside a git checkout. Keep `config.example.yaml` valid YAML that passes `load_config()`.
- **Offline tests only**: Keep every test in `tests/` 100% offline with mocks/stubs and `tmp_path`. Add or update tests alongside any behavior change.

## Security Boundaries

- Keep runtime/secret files untracked: `config.yaml`, `cookies/`, `state/`, `downloads/`, `*.cookies.txt`, `cookies.txt`.
- Never log, echo into reports, or commit real cookies (`SESSDATA`, `bili_jct`, `DedeUserID`, `buvid3`) or proxy credentials.
- Never hardcode machine-specific absolute paths in code, docs, or tests.

## Pull Request Gate

Run before finishing any change:
1. `uv run pytest -v` (all tests green)
2. `uvx ruff check src tests` (zero warnings)
3. Verify `config.example.yaml` and `docs/configuration.md` match any schema changes.
4. Use Conventional Commits (`feat:`, `fix:`, `refactor:`, `docs:`, `test:`, `chore:`).
