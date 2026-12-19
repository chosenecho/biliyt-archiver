"""Run explicitly with uv run python tests/benchmark.py. No network or existing archives."""

import argparse
import hashlib
import json
import os
import random
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zipfile import ZipFile

import psutil

BASE = "ff75e45355750ce17f23c0625a97fb96ee201efc"
ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
CASES = [
    "CprobeLarge-10000",
    "CprobeLarge-25000",
    "Elimit-1000",
    "A1",
    "A2",
    "D1",
    "D4",
    "D8",
    "H0",
    "H10",
    "H1000",
    "Ihelp",
    "Istatus",
    "Istats",
    "Eprofile",
    "Earticles",
    "Efavorites",
    "Ecomments",
    "Freset100",
    "Ftarget100",
    "Freset1000",
]
for size in (100, 1000, 10000, 100000):
    CASES.extend(f"{op}-{size}" for op in ("B", "C1", "C10", "Cprobe", "Edynamics", "G"))


def fixture(root, case, counts):
    from test_bilibili_archiver import _FakeBilibiliClient, _make_target
    from test_downloader import _FakeYDL
    from typer.testing import CliRunner
    from yt_dlp.utils import DownloadError

    from biliyt.bilibili.archiver import BilibiliArchiver
    from biliyt.cli import app
    from biliyt.config import AppConfig, resolve_target
    from biliyt.db import ArchiveDB
    from biliyt.downloader import SyncEngine
    from biliyt.state import FailedRecord, StateStore

    op, _, size = case.partition("-")
    n = int(size or 0)
    raw = {
        "targets": [{"id": "b", "source": "23191782"}, {"id": "y", "source": "@demo"}],
        "rate_limit": {
            "concurrency": int(op[1:]) if op.startswith("D") else 1,
            "sleep_interval": 0,
            "max_sleep_interval": 0,
        },
    }
    config = root / "config.yaml"
    config.write_text(json.dumps(raw), encoding="utf-8")
    cfg = AppConfig.model_validate(raw)
    target, other = [resolve_target(cfg, t, root) for t in cfg.targets]
    state = StateStore(target.state_dir)
    state.ensure_dirs()
    db_path = state.state_dir / "biliyt.db"
    folder = target.download_dir
    folder.mkdir(parents=True)

    def metadata(path, vid, **extra):
        path.write_text(json.dumps(dict(id=vid, title="归档搜索 test " + vid, **extra)), encoding="utf-8")

    if op.startswith("I"):
        args = {"Ihelp": ["--help"], "Istatus": ["status"], "Istats": ["db", "stats"]}[op]
        with ArchiveDB(db_path):
            pass

        def cli():
            return (
                subprocess.check_output([sys.executable, "-m", "biliyt", *args], cwd=root)
                .decode()
                .replace(str(root), ".")
            )

        return cli

    if op.startswith("F"):
        total = int(op[7:] if "target" in op else op[6:])
        for i in range(total):
            metadata(folder / f"{i:06d}.info.json", str(i))
            if total >= 1000:
                (folder / f"{i:06d}.zh.srt").write_text("测试字幕", encoding="utf-8")
        other.download_dir.mkdir(parents=True)
        metadata(other.download_dir / "y.info.json", "y")
        runner = CliRunner()

        def rebuild(*args):
            result = runner.invoke(app, ["db", "rebuild", "-c", str(config), *args])
            assert result.exit_code == 0, (result.output, result.exception)
            return result.exit_code

        if "target" in op:
            rebuild("-t", "y")
            return lambda: rebuild("-t", "b")
        return lambda: rebuild("--reset")

    if op == "G":
        with ArchiveDB(db_path) as db, db._conn:
            db._conn.executemany(
                "INSERT INTO search_fts(target_id,kind,item_id,display_title,title,body,published_at,source_url) "
                "VALUES ('b','video',?,'标题','标题',?,'','')",
                ((str(i), "归档搜索 test" if i % 100 == 0 else "内容") for i in range(n)),
            )

        def search():
            with ArchiveDB(db_path) as db:
                return [
                    [asdict(hit) for hit in db.search(q, **filters)]
                    for q, filters in (
                        ("归档", {}),
                        ("归档搜索", {}),
                        ("归档搜索 test", {"target_id": "b", "kinds": {"video"}}),
                    )
                ]

        return search

    if op.startswith("E"):
        t = _make_target(root)
        if op == "Ecomments":
            t.archive.comments.targets = ["videos"]
        client = Mock(wraps=_FakeBilibiliClient())
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        ext = BilibiliArchiver(state, client_factory=lambda _: client)
        module = op[1:]
        if module == "dynamics":
            state.namespace_archive_path(t.id, module).write_text("".join(f"{i}\n" for i in range(n)), encoding="utf-8")
        if module == "limit":
            module = "comments"
            t.download_dir.mkdir(parents=True, exist_ok=True)
            for i in range(1, n + 1):
                metadata(t.download_dir / f"{i}.info.json", str(i), aid=i)
        elif module == "comments":
            t.archive.comments.refresh_recent_days = 7
            t.download_dir.mkdir(parents=True, exist_ok=True)
            for aid, days in enumerate((1, 3, 30), 1):
                metadata(
                    t.download_dir / f"{aid}.info.json",
                    str(aid),
                    aid=aid,
                    timestamp=int(NOW.timestamp()) - days * 86400,
                )
            state.namespace_archive_path(t.id, module).write_text(
                "video:1 2026-12-11T23:00:00+00:00\nvideo:2 2026-12-10T00:00:00+00:00\nvideo:3 2026-12-10T00:00:00+00:00\n",
                encoding="utf-8",
            )

        def extended():
            stats = ext.sync_all(t, only={module}, limit_override=1 if op == "Elimit" else None)[module]
            assert stats.saved and not stats.failed, stats
            counts["requests"] = len(client.method_calls)
            counts["images"] = client.download_binary.call_count
            counts["discovered"] = stats.discovered
            return asdict(stats)

        return extended

    new = {"B": 0, "C1": 1, "C10": 10, "Cprobe": 100, "CprobeLarge": 10000}.get(op, 8)
    feed = [{"id": f"BVnew{i}"} for i in range(new)]
    if n:
        lines = [f"mock BV{i}\n" for i in range(n)]
        if new:
            lines[0] = "mock BVnew0_p1\n"
            feed[0]["playlist_count"] = 2
        state.archive_path("b").write_text("".join(lines), encoding="utf-8")
        feed.extend({"id": f"BV{i}"} for i in range(1, 6))

    class Media(_FakeYDL):
        def add_post_processor(self, pp, when):
            self.collect = pp

        def extract_info(self, *args, **kwargs):
            counts["requests"] += 1
            return super().extract_info(*args, **kwargs)

        def download(self, urls):
            counts["requests"] += 1
            vid = urls[0].split("/")[-1].removeprefix("watch?v=")
            if op.startswith("D"):
                if vid == "BVnew0" and self.opts.get("writesubtitles"):
                    raise DownloadError("Unable to download video subtitles: HTTP Error 429")
                (folder / f"{vid}.mp4").write_bytes(bytes(65536))
                time.sleep(0.005)
            if n and vid == "BVnew0":
                vid += "_p2"
                urls = [urls[0] + "_p2"]
            super().download(urls)
            path = folder / f"{vid}.info.json"
            metadata(path, vid)
            self.collect.run({"infojson_filename": str(path)})
            return 0

    failures = set()
    engine = SyncEngine(state, ydl_factory=lambda opts: Media(opts, feed, failures), sleeper=lambda _: None)
    if op.startswith("H"):
        with state.failed_file.open("w", encoding="utf-8") as f:
            for i in range(int(op[1:])):
                url = f"https://www.bilibili.com/video/BV{i}"
                if i % 3 == 1:
                    failures.add(url)
                rec = FailedRecord("b" if i < 10 and i % 3 != 2 else "other", "bilibili", url, f"BV{i}", failed_at=NOW.isoformat())
                f.write(json.dumps(asdict(rec)) + "\n")
        return lambda: [asdict(s) for s in engine.retry_failed({"b": target})]

    def sync():
        nonlocal folder
        if op == "B" or op.startswith("Cprobe"):
            probe = engine.probe_target(target)
            assert not probe.error
            if op.startswith("Cprobe"):
                assert len(probe.pending) == new
                return [asdict(e) for e in probe.entries]
        results = []
        for t in [target, other] if op == "A2" else [target]:
            folder = t.download_dir
            s = engine.sync_target(t, only={"videos"}, full=op.startswith("A"))
            assert s.downloaded == new and not s.failed, s
            results.append(asdict(s))
        return results

    return sync


def digest(root, result, parallel):
    """Compare files, retry order, summary and DB content. Only worker completion order varies."""
    h = hashlib.sha256(json.dumps(result, sort_keys=True).encode())
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        h.update(p.relative_to(root).as_posix().encode())
        if p.suffix == ".db":
            with sqlite3.connect(p) as conn:
                for table in (
                    "videos",
                    "profiles",
                    "profile_snapshots",
                    "articles",
                    "dynamics",
                    "favorites",
                    "favorite_items",
                    "comments",
                    "search_fts",
                ):
                    # Compare the shared v1 fields; v2 adds a local display path.
                    columns = "target_id,kind,item_id,display_title,title,body,published_at,source_url" if table == "search_fts" else "*"
                    rows = conn.execute(f"SELECT {columns} FROM {table}").fetchall()
                    if parallel and table == "videos":
                        rows = [row[1:] for row in rows]  # AUTOINCREMENT follows worker completion order.
                    h.update(repr(sorted(rows) if parallel else rows).encode())
            conn.close()
        elif p.name == ".sync.lock":
            assert p.read_text().startswith(f"pid={os.getpid()} ")
        elif parallel and p.suffix == ".txt":
            h.update(repr(sorted(p.read_text().splitlines())).encode())
        else:
            h.update(p.read_bytes())
    return h.hexdigest()


def measure(case):
    from biliyt import db, state
    from biliyt.bilibili import archiver

    random.seed(42)
    counters = Counter()
    process = psutil.Process()
    with TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        for module in (state, db):
            stack.enter_context(patch.object(module, "_utc_now_iso", NOW.isoformat))
        stack.enter_context(patch.object(archiver, "_utc_now", lambda: NOW))
        run = fixture(root, case, counters)
        read, write, connect = Path.read_text, Path.write_text, sqlite3.connect

        def read_text(path, *args, **kwargs):
            data = read(path, *args, **kwargs)
            counters[path.suffix + "_read"] += len(data)
            return data

        def write_text(path, data, *args, **kwargs):
            if path.name.startswith(".tmp_"):
                counters["temp_chars"] += len(data)
            return write(path, data, *args, **kwargs)

        def trace(sql):
            if sql == "COMMIT":
                counters["commits"] += 1

        def traced(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(trace)
            return conn

        with (
            patch.object(Path, "read_text", read_text),
            patch.object(Path, "write_text", write_text),
            patch.object(sqlite3, "connect", traced),
        ):
            before = process.io_counters()
            cpu = time.process_time()
            start = time.perf_counter()
            result = run()
            elapsed = time.perf_counter() - start
            counters.update(ms=round(elapsed * 1000, 3), cpu_ms=round((time.process_time() - cpu) * 1000, 3))
            after = process.io_counters()
            mem = process.memory_info()
            counters.update(
                read=after.read_bytes - before.read_bytes,
                write=after.write_bytes - before.write_bytes,
                rss=getattr(mem, "peak_wset", mem.rss),
            )
        if case.startswith("C") and not case.startswith("Cprobe"):
            # Verify repeat separately, outside timed region and I/O counters.
            from test_downloader import _FakeYDL

            from biliyt.config import load_config, resolve_target
            from biliyt.downloader import SyncEngine

            config, base = load_config(root / "config.yaml")
            feed = [{"id": f"BVnew{i}"} for i in range(int(case.split("-")[0][1:]))]
            feed[0]["playlist_count"] = 2
            engine = SyncEngine(state.StateStore(root / "state"), ydl_factory=lambda opts: _FakeYDL(opts, feed, set()))
            # This fixture seeds historical IDs without the corresponding media.
            # Verify every ID via the ordinary incremental path, disabling early stop.
            target = resolve_target(config, config.targets[0], base)
            target.filters.early_stop_after = None
            repeat = engine.sync_target(target, only={"videos"})
            assert repeat.already_archived == len(feed)
            result.append(asdict(repeat))
        return dict(counters, digest=digest(root, result, case in ("D4", "D8")))


def compare():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="*", default=CASES)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--base", default=BASE)
    args = parser.parse_args()
    with TemporaryDirectory() as tmp, ExitStack() as stack:
        archive = Path(tmp) / "old.zip"
        subprocess.run(["git", "archive", "-o", archive, args.base, "src"], cwd=ROOT, check=True)
        with ZipFile(archive) as files:
            files.extractall(tmp)
        workers = {}
        for label, path in (("base", Path(tmp)), ("new", ROOT)):
            env = dict(os.environ, PYTHONPATH=str(path / "src"), PYTHONHASHSEED="42", PYTHONUTF8="1", COLUMNS="240")
            proc = stack.enter_context(
                subprocess.Popen(
                    [sys.executable, __file__, "--worker"],
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                )
            )
            stack.callback(proc.stdin.close)
            workers[label] = proc
        for case in args.cases:
            expected = None
            for i in range(args.rounds + 1):
                for label in ["base", "new"] if i % 2 == 0 else ["new", "base"]:
                    proc = workers[label]
                    print(case, file=proc.stdin, flush=True)
                    row = json.loads(proc.stdout.readline())
                    print(json.dumps(dict(case=case, version=label, iteration=i, **row)), flush=True)
                    expected = expected or row["digest"]
                    assert row["digest"] == expected, (case, label, i, row)


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        import biliyt

        assert Path(biliyt.__file__).is_relative_to(Path(os.environ["PYTHONPATH"]))
        for line in sys.stdin:
            print(json.dumps(measure(line.strip())), flush=True)
    else:
        compare()
