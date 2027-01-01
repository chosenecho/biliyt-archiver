"""Tests for SyncEngine two-stage pipeline, retry_failed, and CLI smoke tests."""

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest
import yt_dlp
from hypothesis import example, given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from biliyt.cli import app
from biliyt.config import AppConfig, load_config, resolve_target
from biliyt.downloader import SyncEngine
from biliyt.state import StateStore


class _FakeYDL:
    """In-memory mock for yt_dlp.YoutubeDL."""

    def __init__(self, opts: dict[str, Any], feed: list[dict[str, Any]], fail_urls: set[str]) -> None:
        self.opts = opts
        self.feed = feed
        self.fail_urls = fail_urls

    def __enter__(self) -> "_FakeYDL":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
        if url.startswith("https://www.bilibili.com/video/"):
            vid = url.rsplit("/", 1)[-1]
            return next((entry for entry in self.feed if entry.get("id") == vid), {"id": vid})
        limit = self.opts.get("playlistend")
        entries = self.feed[:limit] if limit else self.feed
        return {"entries": entries}

    def finish_media(self, vid: str, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"video")
        for hook in self.opts.get("postprocessor_hooks", []):
            hook({"status": "finished", "postprocessor": "MoveFiles",
                  "info_dict": {"id": vid, "filepath": str(path)}})

    def download(self, urls: list[str]) -> int:
        url = urls[0]
        if url in self.fail_urls:
            raise yt_dlp.utils.DownloadError("simulated network error")

        vid = url.rsplit("/", 1)[-1].replace("watch?v=", "")
        self.finish_media(vid, Path(self.opts["paths"]["home"]) / f"{vid.replace('?p=', '_p')}.mock")
        archive = self.opts.get("download_archive")
        if archive is not None:
            if isinstance(archive, set):
                archive.add(f"mock {vid}")
            else:  # The benchmark also runs against the file-based baseline.
                with Path(archive).open("a", encoding="utf-8") as fh:
                    fh.write(f"mock {vid}\n")

        for hook in self.opts.get("progress_hooks", []):
            hook({"status": "finished", "filename": "demo.mp4"})
        return 0


def test_download_cookie_writeback_is_private_even_on_retry(tmp_path: Path) -> None:
    path = tmp_path / "cookies.txt"
    path.write_text("# Netscape HTTP Cookie File\n.example.org\tTRUE\t/\tFALSE\t0\ttest\tvalue\n", encoding="utf-8-sig")
    original = path.read_bytes(), path.stat().st_mtime_ns
    cfg = AppConfig.model_validate({
        "targets": [{"id": "b", "source": "42", "auth": {"cookies_file": path.name}}],
        "media": {"write_subtitles": True, "write_info_json": True, "write_video": False},
    })
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    jars = []

    class LocalYDL(yt_dlp.YoutubeDL):
        def download(self, urls):
            assert self.cookiejar.get_cookie_header("https://example.org/") == "test=value"
            jars.append(self.params["cookiefile"])
            self.cookiejar.clear()
            if len(jars) == 1:
                raise yt_dlp.utils.DownloadError("Unable to download video subtitles")
            return 0

    engine = SyncEngine(StateStore(target.state_dir), ydl_factory=lambda opts: LocalYDL(opts, auto_init=False))
    engine._download_single(target, "demo?p=1", video_id="BV1")
    assert len(jars) == 2 and jars[0] is not jars[1]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original


def test_real_yt_dlp_archive_on_partial_failure(tmp_path: Path) -> None:
    cfg = AppConfig(targets=[{"id": "b", "source": "42"}])
    t = resolve_target(cfg, cfg.targets[0], tmp_path)
    store = StateStore(t.state_dir)
    store.append_archive_entries(t.id, ["bilibili BV1_p1"])

    class LocalYDL(yt_dlp.YoutubeDL):
        def download(self, urls):
            assert self.in_download_archive({"id": "BV1_p1", "ie_key": "Bilibili"})
            for part in (3, 2, 3):
                path = t.download_dir / f"BV1_p{part}.mp4"
                path.write_bytes(b"media")
                self.params["postprocessor_hooks"][0]({
                    "status": "finished", "postprocessor": "MoveFiles",
                    "info_dict": {"id": f"BV1_p{part}", "filepath": str(path)},
                })
                self.record_download_archive({"id": f"BV1_p{part}", "ie_key": "Bilibili"})
            self.record_download_archive({"id": "BV1_p4", "ie_key": "Bilibili"})
            raise yt_dlp.utils.DownloadError("later part failed")

    engine = SyncEngine(store, ydl_factory=lambda opts: LocalYDL(
        opts, auto_init=False,
    ))
    outcome, _ = engine._download_single(t, "demo", video_id="BV1")
    assert outcome == "failed"
    assert store.archive_path(t.id).read_text().splitlines() == ["bilibili BV1_p1", "bilibili BV1_p3", "bilibili BV1_p2"]
    assert store.load_failed()[0].video_id == "BV1"


def test_partial_bilibili_retry_and_full_refresh(tmp_path):
    from test_media import target_for

    target = target_for(tmp_path, write_video=True)
    store = StateStore(target.state_dir)
    base = "https://www.bilibili.com/video/BVdemo"
    feed = [{"_type": "url", "id": "BVdemo", "url": base}]
    remote = [{"_type": "url", "url": f"{base}?p={i}"} for i in (1, 2)]
    probes, downloads = [], []

    class Multipart(_FakeYDL):
        def extract_info(self, url, download=False):
            assert not download
            probes.append(url)
            if url == target.url:
                return super().extract_info(url)
            assert url == base and self.opts["extract_flat"] == "in_playlist"
            assert not self.opts["ignoreerrors"] and "playlistend" not in self.opts
            return {"entries": iter(remote)} if remote else {"id": "BVdemo"}

        def download(self, urls):
            url, = urls
            downloads.append(url)
            part = url.partition("?p=")[2] or "1"
            if part == "2" and downloads.count(url) == 1:
                raise yt_dlp.utils.DownloadError("P2 still unavailable")
            vid = f"BVdemo_p{part}"
            path = target.download_dir / f"demo [{vid}].mp4"
            assert not path.exists()
            self.finish_media(vid, path)
            self.opts["download_archive"].add(f"bilibili {vid}")
            if url == base:
                raise yt_dlp.utils.DownloadError("P2 failed")
            return 0

    engine = SyncEngine(store, ydl_factory=lambda opts: Multipart(opts, feed, set()))
    targets = {target.id: target}
    assert engine.sync_target(target, only={"videos"}).failed == 1
    assert store.load_failed()[0].url == base
    engine.retry_failed(targets, dry_run=True)
    assert probes == [target.url]
    remote.clear()
    assert engine.retry_failed(targets)[0].failed == 1
    assert store.load_failed()[0].url == base
    assert downloads == [base]
    remote.extend({"url": f"{base}?p={i}"} for i in (1, 2))
    assert engine.retry_failed(targets)[0].failed == 1
    pending, = store.load_failed()
    assert pending.url == base + "?p=2" and pending.video_id == "BVdemo_p2"
    probes.clear()
    assert engine.retry_failed(targets)[0].downloaded == 1
    assert downloads == [base, base + "?p=2", base + "?p=2"] and not store.load_failed()
    assert not probes
    downloads.clear()

    assert engine.sync_target(target, full=True, only={"videos"}).already_archived == 1
    remote.append({"url": base + "?p=3"})
    remote.pop(1)
    broken = engine.sync_target(target, full=True, only={"videos"}, dry_run=True)
    assert broken.failed == 1 and "P2" in broken.errors[0] and not store.load_failed()
    remote.insert(1, {"url": base + "?p=2"})
    preview = engine.sync_target(target, full=True, only={"videos"}, dry_run=True)
    assert preview.already_archived == 0 and preview.downloaded == 0
    assert not downloads
    assert engine.sync_target(target, full=True, only={"videos"}).downloaded == 1
    assert downloads == [base + "?p=3"]

    # Older failures may have the base ID even when the URL names one P.
    probes.clear()
    store.record_failure(target_id=target.id, platform="bilibili", url=base + "?p=4",
                         video_id="BVdemo", error="failed")
    assert engine.retry_failed(targets)[0].downloaded == 1
    assert downloads[-1] == base + "?p=4" and probes == [] and not store.load_failed()


@pytest.mark.parametrize("previous", ["playlist", "video", "failed_check"])
def test_backfill_detects_parts_with_only_base_metadata(tmp_path, previous):
    import json

    from test_media import target_for

    t = target_for(tmp_path, write_info_json=True)
    store = StateStore(t.state_dir)
    base = "https://www.bilibili.com/video/BVdemo"
    t.download_dir.mkdir(parents=True)
    info = t.download_dir / "demo [BVdemo].info.json"
    info.write_text(json.dumps({"id": "BVdemo", "_type": "playlist" if previous == "playlist" else "video"}))
    before = info.read_bytes()
    if previous == "playlist":
        store.record_failure(target_id=t.id, platform="bilibili", url=base, video_id="BVdemo", error="P1 failed")
    else:
        store.append_archive_entries(t.id, ["bilibili BVdemo"])
    downloads = []

    probes = []

    class Parts(_FakeYDL):
        def extract_info(self, url, download=False):
            if url == t.url:
                return {"entries": [{"id": "BVdemo", "url": base}]}
            assert url == base
            probes.append(url)
            if previous == "failed_check" and len(probes) <= 2:
                raise yt_dlp.utils.DownloadError("detail unavailable")
            return {"entries": [{"url": f"{base}?p={n}"} for n in (1, 2)]}

        def download(self, urls):
            url, = urls
            downloads.append(url)
            vid = "BVdemo_p" + url.split("?p=")[1]
            path = t.download_dir / f"demo [{vid}].info.json"
            path.write_text(json.dumps({"id": vid}))
            self.opts["postprocessor_hooks"][0]({
                "status": "finished", "postprocessor": "MoveFiles",
                "info_dict": {"id": vid, "filepath": str(path), "infojson_filename": str(path)},
            })
            return 0

    engine = SyncEngine(store, ydl_factory=lambda opts: Parts(opts, [], set()))
    if previous == "failed_check":
        assert engine.sync_target(t, full=True).failed == 1
        pending, = store.load_failed()
        assert pending.url == base and not downloads
        assert engine.retry_failed({t.id: t})[0].failed == 1
        pending, = store.load_failed()
        assert pending.url == base and not downloads
        result, = engine.retry_failed({t.id: t})
        assert probes == [base, base, base]
    elif previous == "playlist":
        result, = engine.retry_failed({t.id: t})
    else:
        assert engine.sync_target(t).already_archived == 1
        result = engine.sync_target(t, full=True)
    assert result.downloaded == 1 and not result.failed and not store.load_failed()
    assert {"BVdemo_p1", "BVdemo_p2"} <= store.read_archive_video_ids(t.id)
    assert engine.sync_target(t, full=True).already_archived == 1
    assert downloads == [base + "?p=1", base + "?p=2"] and info.read_bytes() == before


def test_sync_and_retry_failed_flow(tmp_path: Path) -> None:
    cfg = AppConfig.model_validate(
        {
            "paths": {"download_dir": str(tmp_path / "dl"), "state_dir": str(tmp_path / "state")},
            "filters": {"min_duration": 60},
            "targets": [{"id": "bili_demo", "source": "946974"}],
        }
    )
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    state = StateStore(target.state_dir)
    # Pre-seed archive with BV1old
    state.archive_path(target.id).write_text("bilibili BV1old\n", encoding="utf-8")

    feed = [
        {"id": "BV1old", "title": "已下载视频", "duration": 200, "url": "https://www.bilibili.com/video/BV1old"},
        {"id": "BV1short", "title": "太短跳过", "duration": 20, "url": "https://www.bilibili.com/video/BV1short"},
        {"id": "BV1ok", "title": "正常下载", "duration": 300, "url": "https://www.bilibili.com/video/BV1ok"},
        {"id": "BV1bad", "title": "网络失败", "duration": 300, "url": "https://www.bilibili.com/video/BV1bad"},
    ]
    fail_urls = {"https://www.bilibili.com/video/BV1bad"}

    engine = SyncEngine(
        state,
        ydl_factory=lambda opts: _FakeYDL(opts, feed, fail_urls),
        sleeper=lambda _: None,
    )

    # Dry-run should not download or touch failed queue
    dry_summary = engine.sync_target(target, dry_run=True)
    assert dry_summary.discovered == 4
    assert dry_summary.already_archived == 1
    assert dry_summary.filtered_out == 1
    assert dry_summary.downloaded == 0
    assert state.load_failed() == []

    # Real sync: BV1ok succeeds, BV1bad recorded in failed.jsonl
    summary = engine.sync_target(target, dry_run=False)
    assert summary.discovered == 4
    assert summary.already_archived == 1
    assert summary.filtered_out == 1
    assert summary.downloaded == 1
    assert summary.failed == 1
    failed_records = state.load_failed("bili_demo")
    assert len(failed_records) == 1
    assert failed_records[0].video_id == "BV1bad"

    # Retry after transient issue resolves
    fail_urls.clear()
    retry_summaries = engine.retry_failed({target.id: target})
    assert len(retry_summaries) == 1
    assert retry_summaries[0].downloaded == 1
    assert retry_summaries[0].failed == 0
    assert state.load_failed("bili_demo") == []


def test_cli_init_check_and_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "biliyt.doctor._cmd_version",
        lambda exe, args=None: f"{exe} mock-1.0 (/usr/bin/{exe})",
    )
    runner = CliRunner()
    cfg_path = tmp_path / "work" / "config.yaml"

    init_res = runner.invoke(app, ["init", "--config", str(cfg_path)])
    assert init_res.exit_code == 0, init_res.output
    assert cfg_path.is_file()
    assert (cfg_path.parent / "cookies").is_dir()
    assert len(load_config(cfg_path)[0].targets) == 2

    check_res = runner.invoke(app, ["check", "--config", str(cfg_path)])
    assert check_res.exit_code == 0, check_res.output
    assert "yt-dlp" in check_res.output

    status_res = runner.invoke(app, ["status", "--config", str(cfg_path)])
    assert status_res.exit_code == 0, status_res.output
    assert "bili_example" in status_res.output


def test_cli_check_fails_when_ffmpeg_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "biliyt.doctor._cmd_version",
        lambda exe, args=None: None if exe in {"ffmpeg", "ffprobe"} else f"{exe} mock-1.0",
    )
    runner = CliRunner()
    cfg_path = tmp_path / "config.yaml"
    init_res = runner.invoke(app, ["init", "--config", str(cfg_path)])
    assert init_res.exit_code == 0, init_res.output

    check_res = runner.invoke(app, ["check", "--config", str(cfg_path)])
    assert check_res.exit_code == 1
    assert "FFmpeg" in check_res.output


@pytest.mark.parametrize("workers,failed", [(3, {"BV1conc2"}), (4, set())])
def test_sync_concurrent_downloads(tmp_path: Path, workers, failed) -> None:
    cfg = AppConfig(
        paths={"temp_dir": str(tmp_path / "tmp")},
        rate_limit={"concurrency": workers, "sleep_interval": 0, "max_sleep_interval": 0},
        targets=[{"id": "bili_conc", "source": "946974"}],
    )
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    state = StateStore(target.state_dir)
    feed = [{"id": f"BV1conc{i}"} for i in range(8)]
    fail_urls = {f"https://www.bilibili.com/video/{vid}" for vid in failed}
    engine = SyncEngine(state, ydl_factory=lambda opts: _FakeYDL(opts, feed, fail_urls), sleeper=lambda _: None)
    summary = engine.sync_target(target)
    assert summary.discovered == len(feed)
    assert summary.downloaded == len(feed) - len(failed)
    assert summary.failed == len(failed)
    assert [r.video_id for r in state.load_failed(target.id)] == sorted(failed)
    assert state.read_archive_video_ids(target.id) == {item["id"] for item in feed} - failed
    assert not list(state.archives_dir.glob(".tmp_*.txt"))
    assert (tmp_path / "tmp").is_dir()


def test_probe_lazy_early_stop_does_not_consume_tail(tmp_path: Path) -> None:
    cfg = AppConfig.model_validate(
        {
            "paths": {"download_dir": str(tmp_path / "dl"), "state_dir": str(tmp_path / "state")},
            "filters": {"early_stop_after": 3},
            "targets": [{"id": "bili_lazy", "source": "946974"}],
        }
    )
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    state = StateStore(target.state_dir)
    # Pre-seed items 1..5 as archived; item 0 is new
    state.append_archive_entries(target.id, [f"bilibili BV1item{i}" for i in range(1, 6)])

    yielded_ids: list[str] = []

    class _LazyFeedYDL(_FakeYDL):
        def extract_info(self, url: str, download: bool = False) -> dict[str, Any]:
            def _gen():
                for i in range(10):
                    vid = f"BV1item{i}"
                    yielded_ids.append(vid)
                    yield {"id": vid, "title": f"视频 {i}", "url": f"https://www.bilibili.com/video/{vid}"}

            return {"entries": _gen()}

    engine = SyncEngine(
        state,
        ydl_factory=lambda opts: _LazyFeedYDL(opts, [], set()),
        sleeper=lambda _: None,
    )

    # Incremental probe must stop after 1 pending + 3 consecutive archived -> only 4 items consumed
    res = engine.probe_target(target, full=False)
    assert res.early_stopped is True
    assert len(res.pending) == 1
    assert res.archived_count == 3
    assert yielded_ids == ["BV1item0", "BV1item1", "BV1item2", "BV1item3"]

    # Full probe ignores early_stop_after and scans the complete feed
    yielded_ids.clear()
    full_res = engine.probe_target(target, full=True)
    assert full_res.early_stopped is False
    assert len(yielded_ids) == 10
    assert len(full_res.pending) == 5


def test_sync_full_with_limit_backfills_in_batches(tmp_path: Path) -> None:
    cfg = AppConfig.model_validate(
        {
            "paths": {"download_dir": str(tmp_path / "dl"), "state_dir": str(tmp_path / "state")},
            "filters": {"recent_limit": 2, "early_stop_after": 2},
            "rate_limit": {"sleep_interval": 0.0, "max_sleep_interval": 0.0},
            "targets": [{"id": "bili_batch", "source": "946974"}],
        }
    )
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    state = StateStore(target.state_dir)
    feed = [
        {"id": f"BV1hist{i}", "title": f"历史视频 {i}", "duration": 180, "url": f"https://www.bilibili.com/video/BV1hist{i}"}
        for i in range(5)
    ]

    class BatchYDL(_FakeYDL):
        def download(self, urls):
            vid = urls[0].split("/")[-1]
            (target.download_dir / f"2026-01-01 - demo [{vid}].mp4").write_bytes(b"video")
            return super().download(urls)

    target.media.write_info_json = target.media.write_subtitles = target.media.write_thumbnail = False
    engine = SyncEngine(state, ydl_factory=lambda opts: BatchYDL(opts, feed, set()), sleeper=lambda _: None)

    # Batch 1: downloads hist0, hist1
    s1 = engine.sync_target(target, full=True, limit_override=2)
    assert s1.downloaded == 2
    assert state.read_archive_video_ids(target.id) == {"BV1hist0", "BV1hist1"}

    # Batch 2: must NOT get stuck on the first 2 items; downloads hist2, hist3
    s2 = engine.sync_target(target, full=True, limit_override=2)
    assert s2.already_archived == 2
    assert s2.downloaded == 2
    assert state.read_archive_video_ids(target.id) == {"BV1hist0", "BV1hist1", "BV1hist2", "BV1hist3"}

    # Batch 3: downloads remaining hist4
    s3 = engine.sync_target(target, full=True, limit_override=2)
    assert s3.already_archived == 4
    assert s3.downloaded == 1
    assert len(state.read_archive_video_ids(target.id)) == 5


@settings(max_examples=6, deadline=None)
@example("part", 2)
@given(st.sampled_from(["part", "中文 [标题]", "episode.1"]), st.integers(1, 4))
def test_final_paths_index_custom_template_and_multipart(stem, parts):
    with TemporaryDirectory() as tmp:
        _moved_parts(Path(tmp), stem, parts)


def _moved_parts(tmp_path: Path, stem: str, parts: int) -> None:
    import json

    from biliyt.db import ArchiveDB

    cfg = AppConfig.model_validate({
        "paths": {"filename_template": "%(title)s.%(ext)s"},
        "targets": [{"id": "demo", "source": "946974", "archive": {"layout": "grouped"}}],
    })
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    state = StateStore(target.state_dir)
    feed = [{"id": "BVdemo", "url": "https://www.bilibili.com/video/BVdemo"}]

    class FinalYDL(_FakeYDL):
        def add_post_processor(self, pp, when):
            if when == "after_move":
                self.collector = pp

        def download(self, urls):
            super().download(urls)
            final = target.download_dir / "videos"
            final.mkdir(parents=True, exist_ok=True)
            for part in range(1, parts + 1):
                item_id = f"BVdemo_p{part}"
                media = final / f"{stem} {part}.mkv"
                metadata = final / f"{stem} {part}.info.json"
                sub = final / f"{stem} {part}.zh-Hans.srt"
                media.write_bytes(b"media")
                metadata.write_text(json.dumps({"id": item_id, "title": f"Part {part}"}), encoding="utf-8")
                sub.write_text("1\n00:00:01,000 --> 00:00:02,000\n测试字幕\n", encoding="utf-8")
                self.collector.run({
                    "id": item_id, "filepath": str(media),
                    "webpage_url": f"https://www.bilibili.com/video/BVdemo?p={part}",
                    "infojson_filename": str(tmp_path / "old" / metadata.name),
                    "requested_subtitles": {"zh-Hans": {"filepath": str(tmp_path / "old" / sub.name)}},
                })
            return 0

    engine = SyncEngine(state, ydl_factory=lambda opts: FinalYDL(opts, feed, set()), sleeper=lambda _: None)
    summary = engine.sync_target(target)
    assert summary.downloaded == 1
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        assert db.stats()["counts"]["videos"] == parts
        assert {hit.item_id for hit in db.search("测试字幕")} == {f"BVdemo_p{i}" for i in range(1, parts + 1)}
