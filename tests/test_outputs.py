"""Cross-run acceptance for full scans and partial video failures."""

import json
from dataclasses import replace

import pytest
import yt_dlp
from test_downloader import _FakeYDL
from test_media import target_for

from biliyt.downloader import SyncEngine
from biliyt.outputs import LocalFiles, ProtectOutputsPP
from biliyt.state import StateStore


def test_recovery_keeps_all_finished_subtitle_formats(tmp_path):
    target = target_for(tmp_path, write_subtitles=True)
    base = target.download_dir / "demo [BVdemo].mp4"
    base.parent.mkdir(parents=True)
    saved = [base.with_suffix(f".en.{fmt}") for fmt in ("srt", "vtt", "ass")]
    for path in saved:
        path.write_bytes(b"original")
    base.with_suffix(".en.ttml").touch()
    pp = ProtectOutputsPP(target, "BVdemo")
    with yt_dlp.YoutubeDL({"writesubtitles": True, "outtmpl": str(base)}, auto_init=False) as ydl:
        pp.set_downloader(ydl)
        _, info = pp.run({"id": "BVdemo", "ext": "mp4", "requested_subtitles": {"en": {"ext": "vtt"}}})
    assert info["requested_subtitles"] == {}
    assert sorted(info["__biliyt_saved_sidecars"]) == sorted(map(str, saved))
    assert all(path.read_bytes() == b"original" for path in saved)


def test_playlist_metadata_does_not_identify_sibling_files(tmp_path):
    target = target_for(tmp_path)
    root = target.download_dir
    root.mkdir(parents=True)
    for vid in ("BVdemo", "BVdemo_p1", "BVdemo_p2"):
        (root / f"demo [{vid}].info.json").write_text('{"_type":"playlist","id":"BVdemo"}')
    video = root / "demo [BVdemo_p1].mp4"
    video.write_bytes(b"saved")
    local = LocalFiles(target, set())
    assert local.playlists == {"BVdemo"}
    assert local.files.keys() == {"BVdemo_p1"}
    assert local.files["BVdemo_p1"].info is None
    assert local.files["BVdemo_p1"].video == video
    assert local.parts == {"BVdemo": {1}}


def test_subtitle_prefers_exact_metadata_stem(tmp_path):
    target = target_for(tmp_path, write_subtitles=True, subtitle_langs=["en", "zh-Hans"])
    root = target.download_dir
    root.mkdir(parents=True)
    (root / "A.info.json").write_text('{"id":"BV1"}')
    (root / "A.en.info.json").write_text('{"id":"BV2"}')
    for name in ("A.en.srt", "A.zh-Hans.vtt", "A.danmaku.xml"):
        (root / name).write_bytes(b"saved")
    files = LocalFiles(target, set()).files
    assert files["BV1"].subtitles.keys() == {"zh-Hans", "danmaku"}
    assert files["BV1"].missing(target.media).subtitle_langs == ["en"]
    assert files["BV2"].missing(target.media).subtitle_langs == ["en", "zh-Hans"]
    target.media.subtitle_langs = []
    assert not files["BV2"].missing(target.media).write_subtitles


@pytest.mark.parametrize("source,vid,code,lang", [
    ("@demo", "abc12345678", 429, "zh-Hans"),
    ("@demo", "abc12345678", 403, "en"),
    ("123", "BVdemo", 404, "fr"),
    ("123", "BVdemo", 500, "zh"),
])
def test_retry_only_failed_subtitles(tmp_path, source, vid, code, lang):
    target = target_for(tmp_path, source=source, write_video=True, write_subtitles=True,
                        embed_subtitles=True, subtitle_langs=[lang])
    feed = [{"id": vid}]
    warnings = []
    state = StateStore(target.state_dir)
    calls = []
    video = target.download_dir / f"2026-01-01 - demo [{vid}].mp4"
    sub = video.with_suffix(f".{lang}.srt")

    class Partial(_FakeYDL):
        def download(self, urls):
            calls.append(self.opts)
            if len(calls) == 1:
                raise yt_dlp.utils.DownloadError(f"Unable to download video subtitles for '{lang}': HTTP {code}")
            if not self.opts["skip_download"]:
                video.write_bytes(b"original")
                return super().download(urls)
            assert f"mock {vid}" not in self.opts["download_archive"]
            sub.write_text("test", encoding="utf-8")
            self.opts["postprocessor_hooks"][0]({
                "status": "finished", "postprocessor": "MoveFiles",
                "info_dict": {"filepath": str(video), "__files_to_move": {str(sub): ""}},
            })
            return 0

    engine = SyncEngine(
        state, ydl_factory=lambda opts: Partial(opts, feed, set()),
        on_event=lambda name, data: warnings.append(data["message"]) if name == "item_warning" else None,
    )
    first = engine.sync_target(target)
    assert first.downloaded == 0 and first.failed == 1
    failure, = state.load_failed()
    assert failure.video_id == vid and "字幕下载失败" in failure.error
    assert any(str(code) in warning for warning in warnings)
    initial, fallback = calls
    assert initial["writesubtitles"]
    assert not fallback["writesubtitles"] and not fallback["writeautomaticsub"]
    assert all(pp["key"] not in {"FFmpegSubtitlesConvertor", "FFmpegEmbedSubtitle"}
               for pp in fallback.get("postprocessors", []))
    stamp = video.stat().st_mtime_ns
    assert engine.retry_failed({target.id: target})[0].downloaded == 1
    assert not state.load_failed()
    assert len(calls) == 3 and calls[-1]["skip_download"]
    assert calls[-1]["subtitleslangs"] == [lang] and sub.read_text() == "test"
    assert video.stat().st_mtime_ns == stamp and video.read_bytes() == b"original"
    assert engine.sync_target(target, full=True).already_archived == 1
    assert len(calls) == 3


def test_subtitle_only_failure_never_downloads_video(tmp_path):
    target = target_for(tmp_path, write_subtitles=True, subtitle_langs=["zh"])
    state = StateStore(target.state_dir)
    calls = []

    class Unavailable(_FakeYDL):
        def download(self, urls):
            calls.append(self.opts)
            raise yt_dlp.utils.DownloadError("Unable to download video subtitles: HTTP 429")

    engine = SyncEngine(state, ydl_factory=lambda opts: Unavailable(opts, [{"id": "BVdemo"}], set()))
    assert engine.sync_target(target).failed == 1
    attempt, = calls
    assert attempt["skip_download"] and attempt["writesubtitles"]
    failure, = state.load_failed()
    assert failure.video_id == "BVdemo" and "429" in failure.error
    assert not state.read_archive_video_ids(target.id)
    assert not list(target.download_dir.iterdir())


def test_multipart_full_and_dry_run(tmp_path):
    target = target_for(tmp_path, write_video=True)
    target = replace(target, filename_template="%(title)s.%(ext)s")
    target.archive.layout = "grouped"
    root = target.download_dir / "videos"
    root.mkdir(parents=True)
    state = StateStore(target.state_dir)
    state.append_archive_entries(target.id, ["mock BV1_p1", "mock BV1_p2"])
    for stem, key in [("same title", "BV1_p1"), ("same title 2", "BV1_p2"), ("similar", "BV10")]:
        (root / f"{stem}.info.json").write_text(json.dumps({"id": key}))
        (root / f"{stem}.mp4").write_bytes(b"saved")
    (root / "same title 2.mp4").unlink()
    (root / "same title 2.mp4.part").write_bytes(b"incomplete")
    feed = [{"id": "BV1", "playlist_count": 3}, {"id": "BV10"}]
    calls = []
    events = []

    class Parts(_FakeYDL):
        def download(self, urls):
            calls.extend(urls)
            part = urls[0].split("=")[1]
            archive = self.opts["download_archive"]
            assert "mock BV1_p1" in archive and f"mock BV1_p{part}" not in archive
            archive.add(f"mock BV1_p{part}")
            path = root / f"same title {part}.mp4"
            path.write_bytes(b"saved")
            self.opts["postprocessor_hooks"][0]({
                "status": "finished", "postprocessor": "MoveFiles",
                "info_dict": {"filepath": str(path)},
            })
            return 0

    engine = SyncEngine(state, ydl_factory=lambda opts: Parts(opts, feed, set()),
                        on_event=lambda name, data: events.append((name, data)))
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    engine.sync_target(target, full=True, dry_run=True)
    pending, = next(data["probe"].pending for event, data in events if event == "probe_done")
    assert "BV1_p2" in pending.reason and "BV1_p3" in pending.reason
    assert not calls and before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert engine.sync_target(target, full=True, limit_override=1).downloaded == 1
    assert calls == ["https://www.bilibili.com/video/BV1?p=2", "https://www.bilibili.com/video/BV1?p=3"]
