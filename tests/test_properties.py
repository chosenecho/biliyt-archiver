"""Offline regression properties for configuration, synchronization and indexing."""

import io
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from test_bilibili_archiver import _FakeBilibiliClient, _make_target
from test_downloader import _FakeYDL
from typer.testing import CliRunner

from biliyt.bilibili.archiver import BilibiliArchiver
from biliyt.bilibili.client import BilibiliRiskControlError
from biliyt.cli import _configure_utf8_stdio, app
from biliyt.config import AppConfig, resolve_target
from biliyt.db import ArchiveDB
from biliyt.downloader import SyncEngine
from biliyt.state import RunReport, StateStore

offline = settings(max_examples=8, deadline=None)
small = st.integers(1, 8)
ids = st.sampled_from(["a", "b"])
limits = st.fixed_dictionaries({}, optional={"concurrency": small, "sleep_requests": st.integers(0, 10)})


@given(limits, limits, limits, st.booleans(), st.booleans(), st.integers(0, 20))
def test_layers(global_, platform, local, enabled, clear, top):
    cfg = AppConfig.model_validate(
        {
            "rate_limit": global_,
            "platforms": {"bilibili": {"rate_limit": platform, "archive": {"comments": {"enabled": enabled}}}},
            "filters": {"recent_limit": 5},
            "targets": [
                {
                    "id": "a",
                    "source": "42",
                    "rate_limit": local,
                    "filters": {"recent_limit": None} if clear else {},
                    "archive": {"comments": {"top_n": top}},
                }
            ],
        }
    )
    t = resolve_target(cfg, cfg.targets[0], Path.cwd())
    expected = {"concurrency": 1, "sleep_requests": 1} | global_ | platform | local
    assert all(getattr(t.rate_limit, k) == v for k, v in expected.items())
    assert t.archive.comments.enabled == enabled and t.archive.comments.top_n == top
    assert t.filters.recent_limit == (None if clear else 5)


@given(small, small, st.booleans())
def test_merged_ranges(low, high, date):
    bounds = (
        ({"date_after": f"2026010{low}"}, {"date_before": f"2026010{high}"})
        if date
        else ({"min_duration": low}, {"max_duration": high})
    )
    raw = {"filters": bounds[0], "targets": [{"source": "42", "id": "demo", "filters": bounds[1]}]}
    if low > high:
        with pytest.raises(ValueError, match="demo.*filters"):
            AppConfig.model_validate(raw)
    else:
        AppConfig.model_validate(raw)


@given(st.sampled_from(["ascii", "gbk", "cp1252", "utf-8"]), st.text(alphabet="中文测试😀", min_size=1))
@example("cp1252", "中文环境测试")
def test_streams(encoding, text):
    with (
        io.TextIOWrapper(io.BytesIO(), encoding=encoding) as out,
        io.TextIOWrapper(io.BytesIO(), encoding="cp1252") as err,
        patch.object(sys, "stdout", out),
        patch.object(sys, "stderr", err),
    ):
        _configure_utf8_stdio()
        for stream in (out, err):
            assert stream.encoding.lower() == "utf-8"
            stream.write(text)
            stream.flush()
            assert stream.buffer.getvalue() == text.encode()


class Queue(RuleBasedStateMachine):
    """Each step must already be visible to a fresh StateStore."""

    def __init__(self):
        super().__init__()
        self.tmp = TemporaryDirectory()
        self.store = StateStore(Path(self.tmp.name))
        self.expected = {}

    @rule(tid=ids, kind=st.sampled_from(["video", "comment"]), url=ids, fail=st.booleans())
    def update(self, tid, kind, url, fail):
        target = tid
        key = target, kind, url
        if fail:
            self.store.record_failure(target_id=target, platform="bilibili", url=url, item_type=kind, error="test")
            self.expected[key] = self.expected.get(key, 0) + 1
        else:
            self.store.remove_failure(target, url, item_type=kind)
            self.expected.pop(key, None)

    @rule()
    def reopen(self):
        self.store = StateStore(self.store.state_dir)

    @invariant()
    def persisted(self):
        for store in (self.store, StateStore(self.store.state_dir)):
            assert [(r.target_id, r.item_type, r.url, r.attempts) for r in store.load_failed()] == [
                (*key, attempts) for key, attempts in self.expected.items()
            ]

    def teardown(self):
        self.tmp.cleanup()


TestQueue = Queue.TestCase
TestQueue.settings = settings(max_examples=12, stateful_step_count=12, deadline=None)


@offline
@given(st.lists(small, min_size=2, max_size=12), small)
def test_concurrent_state(entries, workers):
    with TemporaryDirectory() as tmp, ThreadPoolExecutor(workers) as pool:
        store = StateStore(Path(tmp))
        store.append_archive_entries("a", ["mock original"])

        def add(i):
            store.append_archive_entries("a", [f"mock {i}"])
            store.append_namespace_archive("a", "comments", str(i), meta=str(i))

        list(pool.map(add, entries))
        lines = store.archive_path("a").read_text().splitlines()
        assert sorted(lines) == sorted({"mock original", *(f"mock {i}" for i in entries)})
        assert store.read_namespace_archive_meta("a", "comments") == {str(i): str(i) for i in entries}


@offline
@given(st.lists(ids, min_size=2, max_size=5))
def test_report_identity(warnings):
    with TemporaryDirectory() as tmp:
        store = StateStore(Path(tmp))
        report = RunReport("start", "finish", "sync", [])
        for i, warning in enumerate(warnings):
            report.finished_at = f"2026-01-01T00:00:0{i}+00:00"
            report.warnings.append(warning)
            path = store.save_report(report)
            assert list(store.reports_dir.iterdir()) == [path]
            assert store.load_last_report() == json.loads(path.read_text()) == asdict(report)


@offline
@given(small, small, small, st.sampled_from(["playlist_count", "n_entries"]))
@example(1, 2, 3, "playlist_count")
@example(2, 2, 3, "playlist_count")
def test_parts_and_stop(have, total, stop, field):
    with TemporaryDirectory() as tmp:
        t = _make_target(Path(tmp))
        t.filters.early_stop_after = stop
        state = StateStore(t.state_dir)
        state.append_archive_entries(
            t.id, [f"mock BV_a_p{i + 1}" for i in range(have)] + ["mock BVold", "mock BV_ab_p2"]
        )
        feed = [{"id": "BV_a", field: total}] + [{"id": "BVold"}] * stop + [{"id": "BVtail"}]
        engine = SyncEngine(state, ydl_factory=lambda opts: _FakeYDL(opts, feed, set()))
        short = engine.probe_target(t)
        assert short.early_stopped and len(short.entries) == stop + (have < total)
        full = engine.probe_target(t, full=True)
        assert full.entries[0].status == ("pending" if have < total else "archived")
        assert [p.video_id for p in full.pending] == (["BV_a"] if have < total else []) + ["BVtail"]


@offline
@given(small, small, st.lists(st.sampled_from(["ok", "fail", "skip"]), min_size=2, max_size=9))
@example(4, 2, ["fail", "ok", "skip", "ok", "ok"])
def test_quota(workers, limit, outcomes):
    with TemporaryDirectory() as tmp:
        t = _make_target(Path(tmp))
        t.rate_limit.concurrency = workers
        feed = [{"id": f"BV{i}"} for i in range(len(outcomes))]

        t.media.write_info_json = t.media.write_subtitles = t.media.write_thumbnail = False

        class Mixed(_FakeYDL):
            def download(self, urls):
                if outcomes[int(urls[0].split("BV")[-1])] == "skip":
                    return 0
                result = super().download(urls)
                vid = urls[0].rsplit("/", 1)[-1]
                (t.download_dir / f"2026-01-01 - demo [{vid}].mp4").write_bytes(b"video")
                return result

        failures = {f"https://www.bilibili.com/video/BV{i}" for i, v in enumerate(outcomes) if v == "fail"}
        state = StateStore(t.state_dir)
        engine = SyncEngine(state, ydl_factory=lambda opts: Mixed(opts, feed, failures), sleeper=lambda _: None)
        args = dict(full=True, only={"videos"}, limit_override=limit)
        s = engine.sync_target(t, **args)
        assert s.downloaded == min(limit, outcomes.count("ok"))
        assert s.failed == len(state.load_failed())
        assert len(state.read_archive_entries(t.id)) == s.downloaded
        for _ in range(len(outcomes)):
            if s.downloaded < limit:
                break
            s = engine.sync_target(t, **args)
        assert state.read_archive_video_ids(t.id) == {f"BV{i}" for i, v in enumerate(outcomes) if v == "ok"}


@offline
@given(small, st.booleans())
def test_video_outcome_preserves_comment_retry(i, skip):
    with TemporaryDirectory() as tmp:
        t = _make_target(Path(tmp))
        store = StateStore(t.state_dir)
        url = f"https://www.bilibili.com/video/BV{i}"
        for kind in ("video", "comment"):
            store.record_failure(target_id=t.id, platform="bilibili", url=url, item_type=kind, error="offline")

        class Video(_FakeYDL):
            def download(self, urls):
                return 0 if skip else super().download(urls)

        engine = SyncEngine(store, ydl_factory=lambda opts: Video(opts, [{"id": f"BV{i}"}], set()))
        result = engine.sync_target(t, only={"videos"})
        assert result.downloaded + result.filtered_out == 1
        assert [r.item_type for r in store.load_failed()] == ["comment"]


@offline
@given(st.integers(1, 3))
def test_circuit_progress(n):
    class CutOff(_FakeBilibiliClient):
        def get_dynamics_page(self, uid, *, offset=""):
            if offset:
                raise BilibiliRiskControlError("stop", code=-352)
            page = super().get_dynamics_page(uid)
            page["items"] = page["items"][:n]
            return page

    with TemporaryDirectory() as tmp:
        t = _make_target(Path(tmp))
        ext = BilibiliArchiver(StateStore(t.state_dir), client_factory=lambda _: CutOff())
        results = ext.sync_all(t, only={"dynamics"}, full=True)
        assert results["dynamics"].saved == n
        assert sum(s.failed for s in results.values()) == 1


@offline
@given(st.sampled_from([("videos", 1), ("articles", 12), ("dynamics", 17)]), small)
def test_retry_comment(kind, oid):
    with TemporaryDirectory() as tmp:
        t = _make_target(Path(tmp))
        state = StateStore(t.state_dir)
        ext = BilibiliArchiver(state, client_factory=lambda _: _FakeBilibiliClient())
        key = f"{kind[0][:-1]}:{oid}"
        rec = state.record_failure(
            target_id=t.id,
            platform="bilibili",
            url="demo",
            item_type="comment",
            error="timeout",
            extra=dict(
                carrier_kind=kind[0], oid=oid, rtype=kind[1], archive_key=key, json_path="demo.json", md_path="demo.md"
            ),
        )
        assert ext.retry_failed_item(t, rec)[0] == "downloaded"
        assert state.load_failed() == [] and key in state.read_namespace_archive(t.id, "comments")
        with ArchiveDB(t.state_dir / "biliyt.db") as db:
            assert db.search("置顶勘误", kinds={"comment"}, target_id=t.id)


@offline
@given(ids, st.sampled_from(["zh", "fr", "ai-zh"]), st.integers(1, 3))
@example("a", "zh", 2)
@example("b", "fr", 1)
def test_rebuild_isolation(chosen, language, parts):
    with TemporaryDirectory() as tmp:
        cfg = AppConfig(targets=[{"id": "a", "source": "42"}, {"id": "b", "source": "@demo"}])
        config = Path(tmp) / "config.yaml"
        config.write_text(cfg.model_dump_json(exclude_unset=True), encoding="utf-8")
        runner = CliRunner()
        targets = {t.id: resolve_target(cfg, t, Path(tmp)) for t in cfg.targets}
        for target in targets.values():
            folder = target.download_dir / "videos"
            folder.mkdir(parents=True)
            for p in range(parts):
                stem = folder / f"标题 [{p}]"
                Path(f"{stem}.info.json").write_text(json.dumps(dict(id=f"BV_p{p + 1}")), encoding="utf-8")
                Path(f"{stem}.{language}.srt").write_text(
                    "1\n00:00:01,000 --> 00:00:02,000\n内容检索", encoding="utf-8"
                )
        cmd = ["db", "rebuild", "-c", str(config)]
        assert runner.invoke(app, cmd + ["--reset"]).exit_code == 0
        assert runner.invoke(app, cmd + ["-t", chosen, "--reset"]).exit_code == 1
        new_file = targets[chosen].download_dir / "second.info.json"
        new_file.write_text(json.dumps({"id": "second", "title": "second entry"}), encoding="utf-8")
        for _ in range(2):
            assert runner.invoke(app, cmd + ["-t", chosen]).exit_code == 0
            with ArchiveDB(Path(tmp) / "state/biliyt.db") as db:
                assert db.stats()["counts"]["videos"] == 2 * parts + 1
                hit, = db.search("second", kinds={"video"})
                assert hit.target_id == chosen
                for k in "ab":
                    assert len(db.search("内容检索", target_id=k)) == parts
