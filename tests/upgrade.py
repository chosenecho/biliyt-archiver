"""Opt-in two-version CLI smoke test. Needs Git and the base commit."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from benchmark import BASE, ROOT


def exercise(root, old):
    from test_downloader import _FakeYDL
    from typer.testing import CliRunner

    from biliyt.cli import app
    from biliyt.db import ArchiveDB
    from biliyt.state import StateStore

    config = root / "config.yaml"
    folder = root / "downloads/bilibili/demo"
    state = StateStore(root / "state")
    db_path = state.state_dir / "biliyt.db"
    runner = CliRunner()

    def run(*args, expected=0):
        r = runner.invoke(app, [*args, "-c", str(config)])
        assert r.exit_code == expected, (r.exit_code, r.output, r.exception)
        return r.output

    class Local(_FakeYDL):
        def download(self, urls):
            super().download(urls)
            vid = urls[0].split("/")[-1]
            (folder / f"{vid}.info.json").write_text(json.dumps({"id": vid, "title": f"归档记录 {vid}"}), encoding="utf-8")
            (folder / f"{vid}.mp4").write_bytes(vid.encode())
            (folder / f"{vid}.zh.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\n验证字幕", encoding="utf-8")
            return 0

    failed = {"https://www.bilibili.com/video/BV2"}
    feed = [{"id": "BV1"}, {"id": "BV2"}] if old else [{"id": "BV3"}, {"id": "BV1"}]
    with patch("yt_dlp.YoutubeDL", lambda opts: Local(opts, feed, failed)):
        if old:
            config.write_text("rate_limit: {sleep_interval: 0, max_sleep_interval: 0}\ntargets: [{id: demo, source: '42'}]\n")
            run("sync", expected=2)
            assert state.load_last_report()["targets"][0]["failed"] == 1
            return
        assert state.read_archive_video_ids("demo") == {"BV1"}
        assert state.load_failed()[0].attempts == 1
        assert state.load_last_report()["targets"][0]["downloaded"] == 1
        assert "BV1" in run("search", "归档记录")
        run("sync", "--dry-run")
        assert state.read_archive_video_ids("demo") == {"BV1"}
        run("sync")
        run("sync", "--retry-failed", expected=2)
        assert state.load_failed()[0].attempts == 2
        failed.clear()
        run("sync", "--retry-failed")
        assert not state.load_failed()
        assert state.read_archive_video_ids("demo") == {"BV1", "BV2", "BV3"}
        assert state.load_last_report()["mode"] == "retry_failed"
        assert len(list(state.reports_dir.glob("*.json"))) == 4

    def hits():
        with ArchiveDB(db_path) as db:
            return {
                kind: sorted(h.item_id for h in db.search(q, kinds={kind}))
                for kind, q in (("video", "归档记录"), ("subtitle", "验证字幕"))
            }

    before = hits()
    assert all(items == ["BV1", "BV2", "BV3"] for items in before.values()), before
    files = {p: p.read_bytes() for p in folder.iterdir()}
    with state.acquire_sync_lock():
        run("db", "rebuild", expected=3)
    db_path.unlink()
    run("db", "rebuild", "--reset")
    assert hits() == before
    assert {p: p.read_bytes() for p in folder.iterdir()} == files


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        archive = root / "base.zip"
        subprocess.run(["git", "archive", "-o", archive, BASE, "src"], cwd=ROOT, check=True)
        with ZipFile(archive) as z:
            z.extractall(root)
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, [root / "src", ROOT / "tests"])),
                   PYTHONUTF8="1", COLUMNS="200")
        seed = "from pathlib import Path; from upgrade import exercise; exercise(Path.cwd(), True)"
        subprocess.run([sys.executable, "-c", seed], env=env, cwd=root, check=True)
        sys.path.insert(0, str(ROOT / "src"))
        original = {p: p.read_bytes() for p in (root / "downloads").rglob("*") if p.is_file()}
        exercise(root, False)
        assert original and all(p.read_bytes() == data for p, data in original.items())
        print("Old archive, incremental sync, retry, CLI exit codes, search and reset verified.")
