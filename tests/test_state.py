"""Tests for archive reading, failure queue persistence, and run reports."""

from pathlib import Path
from uuid import UUID

import pytest

from biliyt.state import RunReport, StateStore, SyncLockError, TargetRunSummary


@pytest.mark.parametrize("initial", [b"", b"mock A", b"mock A\n", b"mock A\r\n"])
def test_archive_append_keeps_records_separate(tmp_path: Path, initial: bytes) -> None:
    store = StateStore(tmp_path)
    path = store.archive_path("a")
    path.write_bytes(initial)

    store.append_archive_entries("a", ["mock B"])
    store.append_archive_entries("a", ["mock C"])

    expected = initial.decode().splitlines() + ["mock B", "mock C"]
    assert path.read_text(encoding="utf-8").splitlines() == expected
    assert store.read_archive_entries("a") == set(expected)
    assert StateStore(tmp_path).read_archive_entries("a") == set(expected)


def test_archive_refreshes_from_disk_and_returns_independent_sets(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.append_archive_entries("a", ["mock x", "mock x"])
    store.read_archive_entries("a").clear()
    assert store.read_archive_entries("a") == {"mock x"}
    assert store.read_archive_entries("b") == set()
    StateStore(tmp_path).append_archive_entries("a", ["mock y"])
    assert store.read_archive_video_ids("a") == {"x", "y"}
    store.archive_path("a").write_text("new\n", encoding="utf-8")
    assert store.read_archive_video_ids("a") == {"new"}
    store.archive_path("a").unlink()
    assert store.read_archive_video_ids("a") == set()


def test_archive_and_failed_queue_lifecycle(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state")
    arch = store.archive_path("bili_1")
    arch.write_text("bilibili BV1aaa\nbilibili BV1bbb_p1\n", encoding="utf-8")

    assert store.read_archive_video_ids("bili_1") == {"BV1aaa", "BV1bbb_p1"}

    rec1 = store.record_failure(
        target_id="bili_1",
        platform="bilibili",
        url="https://www.bilibili.com/video/BV1ccc",
        video_id="BV1ccc",
        title="Video C",
        error="HTTP 412",
    )
    assert rec1.attempts == 1

    rec2 = store.record_failure(
        target_id="bili_1",
        platform="bilibili",
        url="https://www.bilibili.com/video/BV1ccc",
        error="HTTP 412 again",
    )
    assert rec2.attempts == 2
    assert len(store.load_failed("bili_1")) == 1
    assert store.load_failed("bili_1")[0].title == "Video C"

    store.remove_failure("bili_1", "https://www.bilibili.com/video/BV1ccc")
    assert store.load_failed("bili_1") == []


def test_save_and_load_report(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state")
    report = RunReport(
        started_at="2026-11-23T10:00:00+00:00",
        finished_at="2026-11-23T10:01:00+00:00",
        mode="sync",
        targets=[
            TargetRunSummary(
                target_id="yt_1",
                target_name="YT 1",
                platform="youtube",
                url="https://www.youtube.com/@demo/videos",
                discovered=3,
                downloaded=2,
            )
        ],
    )
    saved = store.save_report(report)
    assert saved.exists()
    loaded = store.load_last_report()
    assert loaded is not None
    assert loaded["mode"] == "sync"
    assert loaded["targets"][0]["downloaded"] == 2
    assert loaded["run_id"] == report.run_id
    assert str(UUID(report.run_id)) == report.run_id
    assert loaded["warnings"] == []


def test_sync_lock_blocks_overlapping_writers_and_releases(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    with store.acquire_sync_lock():
        for writer in (store, StateStore(tmp_path)):
            with pytest.raises(SyncLockError), writer.acquire_sync_lock():
                pytest.fail("second writer entered")
    with store.acquire_sync_lock():
        assert store.lock_file.exists()
