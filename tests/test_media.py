"""Exercise actual yt-dlp file output using only generated local media."""

import json
import shutil
import subprocess
from dataclasses import replace

import pytest
import yt_dlp
from typer.testing import CliRunner

from biliyt.cli import app
from biliyt.config import AppConfig, resolve_target
from biliyt.db import ArchiveDB
from biliyt.downloader import SyncEngine
from biliyt.options import build_download_opts
from biliyt.state import StateStore


def target_for(tmp_path, *, source="123", **overrides):
    cfg = AppConfig.model_validate({
        "media": {"write_video": False, "write_subtitles": False, "write_thumbnail": False,
                  "write_info_json": False, **overrides},
        "rate_limit": {"sleep_interval": 0, "max_sleep_interval": 0, "sleep_requests": 0},
        "targets": [{"id": "demo", "source": source}],
    })
    return resolve_target(cfg, cfg.targets[0], tmp_path)


def test_no_audio_stream_is_not_a_codec_failure(tmp_path, monkeypatch):
    from biliyt.media import extract_audio
    target = target_for(tmp_path, write_video=True, write_audio=True)
    target.download_dir.mkdir(parents=True, exist_ok=True)
    video = target.download_dir / "silent.mp4"
    video.write_bytes(b"video")
    calls = []

    def missing(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1, stderr=b"Stream map '0:a:0' matches no streams.")

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(RuntimeError, match="没有音轨"):
        extract_audio(video, target, "BV1xx411c7mD")
    assert len(calls) == 1 and video.read_bytes() == b"video"
    assert not video.with_suffix(".m4a").exists()


def test_options_and_inheritance(tmp_path):
    cfg = AppConfig.model_validate({
        "platforms": {"bilibili": {"media": {"write_audio": True}}},
        "targets": [{"id": "demo", "source": "123", "media": {
            "write_video": False, "write_audio": False, "write_danmaku": True, "write_subtitles": False,
        }}],
    })
    assert resolve_target(cfg, cfg.targets[0].model_copy(update={"media": None}), tmp_path).media.write_audio
    t = resolve_target(cfg, cfg.targets[0], tmp_path)
    opts = build_download_opts(t, archive_path=None)
    assert opts["skip_download"] and opts["subtitleslangs"] == ["danmaku"]
    assert not opts["writeautomaticsub"]
    t.media.write_subtitles = True
    assert "danmaku" in build_download_opts(t, archive_path=None)["subtitleslangs"]
    assert "en" in build_download_opts(t, archive_path=None)["subtitleslangs"]


def test_all_disabled(tmp_path):
    t = target_for(tmp_path)
    engine = SyncEngine(StateStore(t.state_dir), ydl_factory=lambda _: pytest.fail("unexpected probe"))
    assert engine.sync_target(t).discovered == 0


def streams(path):
    raw = subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)])
    return {s["codec_type"] for s in json.loads(raw)["streams"]}


@pytest.fixture(scope="module")
def sample_files(tmp_path_factory):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("requires ffmpeg and ffprobe")
    tmp_path = tmp_path_factory.mktemp("media")

    def ff(*args):
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", *args], check=True)

    video = tmp_path / "source.mp4"
    audio = tmp_path / "source.m4a"
    cover = tmp_path / "cover.jpg"
    ff("-f", "lavfi", "-i", "color=s=96x64:r=10", "-f", "lavfi", "-i", "sine=frequency=440",
       "-t", "0.4", "-c:v", "mpeg4", "-c:a", "aac", str(video))
    ff("-i", str(video), "-vn", "-c:a", "copy", str(audio))
    ff("-i", str(video), "-frames:v", "1", str(cover))
    return video, audio, cover


@pytest.fixture
def local_ydl(sample_files):
    video, audio, cover = sample_files
    url = "https://www.bilibili.com/video/BVdemo"

    class Local(yt_dlp.YoutubeDL):
        calls = []
        probes = []
        combined_only = False
        languages = ("zh", "en")
        feed = [{"id": "BVdemo", "url": url}]

        def __init__(self, opts):
            super().__init__({**opts, "enable_file_urls": True, "noprogress": True}, auto_init=False)

        def extract_info(self, source, *args, **kwargs):
            self.probes.append(source)
            if source == url:
                return {"id": "BVdemo", "title": "demo", "tags": ["sample"], "upload_date": "20260101"}
            return {"entries": self.feed}

        def download(self, urls):
            self.calls.append(self.params)
            self.process_ie_result({
                "id": "BVdemo", "title": "demo", "webpage_url": url, "upload_date": "20260101",
                "extractor_key": "Bilibili", "extractor": "bilibili",
                "thumbnail": cover.as_uri(),
                "formats": [
                    {"format_id": "audio", "url": audio.as_uri(), "ext": "m4a", "vcodec": "none", "acodec": "aac"},
                    {"format_id": "av", "url": video.as_uri(), "ext": "mp4", "vcodec": "mpeg4", "acodec": "aac"},
                ][1 if self.combined_only else 0:],
                "subtitles": {lang: [{"ext": "srt", "data": f"1\n00:00:00,000 --> 00:00:01,000\n独立字幕{lang}\n"}]
                              for lang in self.languages} | {
                    "danmaku": [{"ext": "xml", "data": "<i><d>独立弹幕</d></i>"}],
                },
            })
            return 0

    return Local


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("options,suffix", [
    ({"write_audio": True}, ".m4a"),
    ({"write_video": True}, ".mp4"),
    ({"write_thumbnail": True}, ".jpg"),
    ({"write_thumbnail": True, "convert_thumbnail": "png"}, ".png"),
    ({"write_danmaku": True}, ".danmaku.xml"),
    ({"write_subtitles": True, "subtitle_langs": ["zh"]}, ".zh.srt"),
    ({"write_subtitles": True, "subtitle_langs": ["zh"], "subtitle_format": "vtt"}, ".zh.vtt"),
])
def test_repair_selected_empty_files(tmp_path, local_ydl, grouped, options, suffix):
    target = target_for(tmp_path, **options)
    root = target.download_dir
    if grouped:
        target.archive.layout = "grouped"
        target = replace(target, temp_dir=tmp_path / "temp")
        root /= "videos"
    root.mkdir(parents=True)
    stem = "2026-01-01 - demo [BVdemo]"
    selected = root / (stem + suffix)
    other = root / ("old [BVdemo]" + suffix)
    unselected = root / (stem + ".en.srt")
    saved = root / (stem + ".fr.srt")
    saved.write_bytes(b"saved")
    for path in (selected, other, unselected):
        path.touch()
    engine = SyncEngine(StateStore(target.state_dir), ydl_factory=local_ydl)
    result = engine.sync_target(target, full=True)
    assert result.downloaded == 1, result.errors
    assert selected.stat().st_size
    assert other.read_bytes() == unselected.read_bytes() == b""
    assert saved.read_bytes() == b"saved"
    assert engine.sync_target(target, full=True).already_archived == 1
    assert len(local_ydl.calls) == 1


def test_repair_refuses_conflicting_metadata(tmp_path, local_ydl):
    target = target_for(tmp_path, write_video=True)
    target.download_dir.mkdir(parents=True)
    video = target.download_dir / "2026-01-01 - demo [BVdemo].mp4"
    video.touch()
    video.with_suffix(".info.json").write_text('{"id":"BVother"}')
    engine = SyncEngine(StateStore(target.state_dir), ydl_factory=local_ydl)
    assert engine.sync_target(target, full=True).failed == 1
    assert video.read_bytes() == b""


@pytest.mark.parametrize("existing", [None, "mp4", "m4a", "empty_m4a", "empty_mp4"])
@pytest.mark.parametrize("separate_temp", [False, True])
def test_extract_combined_audio(tmp_path, local_ydl, sample_files, existing, separate_temp):
    local_ydl.combined_only = True
    target = target_for(tmp_path, write_audio=True)
    if separate_temp:
        target = replace(target, temp_dir=tmp_path / "temp")
    target.download_dir.mkdir(parents=True)
    video = target.download_dir / "2026-01-01 - demo [BVdemo].mp4"
    audio = video.with_suffix(".m4a")
    if existing == "mp4":
        shutil.copyfile(sample_files[0], video)
    elif existing == "m4a":
        audio.write_bytes(b"existing audio")
    elif existing == "empty_m4a":
        audio.touch()
    elif existing == "empty_mp4":
        video.touch()

    engine = SyncEngine(StateStore(target.state_dir), ydl_factory=local_ydl)
    result = engine.sync_target(target, full=existing == "empty_mp4")
    assert not result.failed, result.errors
    if existing == "mp4":
        assert video.read_bytes() == sample_files[0].read_bytes()
    elif existing == "empty_mp4":
        assert video.read_bytes() == b""
    else:
        assert not video.exists()
    if existing == "m4a":
        assert audio.read_bytes() == b"existing audio"
    else:
        assert streams(audio) == {"audio"}
    if target.temp_dir:
        assert not list(target.temp_dir.rglob("*.mp4"))
    assert engine.sync_target(target).already_archived == 1


def test_incremental_repairs_empty_video_before_marking_success(tmp_path, local_ydl):
    t = target_for(tmp_path, write_video=True, embed_metadata=False, embed_chapters=False)
    t.download_dir.mkdir(parents=True)
    video = t.download_dir / "2026-01-01 - demo [BVdemo].mp4"
    video.touch()
    state = StateStore(t.state_dir)
    result = SyncEngine(state, ydl_factory=local_ydl).sync_target(t)
    assert result.downloaded == 1 and not result.failed
    assert video.stat().st_size and streams(video) == {"video", "audio"}
    assert state.read_archive_video_ids(t.id) == {"BVdemo"}


@pytest.mark.parametrize("moved", [False, True])
def test_no_progress_for_missing_or_empty_final_media(tmp_path, local_ydl, moved):
    t = target_for(tmp_path, write_audio=True)
    state = StateStore(t.state_dir)

    class Incomplete(local_ydl):
        def download(self, urls):
            self.params["download_archive"].add("bilibili BVdemo")
            for hook in self.params["progress_hooks"]:
                hook({"status": "finished"})
            if moved:
                empty = t.download_dir / "demo [BVdemo].m4a"
                empty.touch()
                for hook in self.params["postprocessor_hooks"]:
                    hook({"status": "finished", "postprocessor": "MoveFiles",
                          "info_dict": {"id": "BVdemo", "filepath": str(empty)}})
            return 0

    result = SyncEngine(state, ydl_factory=Incomplete).sync_target(t)
    assert result.failed == 1 and not result.downloaded and len(state.load_failed()) == 1
    assert not state.read_archive_video_ids(t.id)


def test_audio_with_metadata_and_captions_uses_final_paths(tmp_path, local_ydl):
    t = target_for(tmp_path, write_audio=True, write_info_json=True, write_thumbnail=True,
                   write_subtitles=True, subtitle_langs=["zh"], subtitle_format="vtt")
    t.archive.layout = "grouped"
    t = replace(t, temp_dir=tmp_path / "scratch")
    local_ydl.combined_only = True
    engine = SyncEngine(StateStore(t.state_dir), ydl_factory=local_ydl)
    result = engine.sync_target(t)
    assert result.downloaded == 1, result.errors
    root = t.download_dir / "videos"
    assert {p.name.split("]")[-1] for p in root.iterdir()} == {".m4a", ".info.json", ".zh.vtt", ".jpg"}
    assert not list(t.temp_dir.iterdir())
    assert engine.sync_target(t, full=True).already_archived == 1


@pytest.mark.parametrize("grouped", [False, True])
def test_repair_empty_info_only_for_selected_output(tmp_path, local_ydl, grouped):
    t = target_for(tmp_path, write_thumbnail=True)
    root = t.download_dir
    if grouped:
        t = replace(t, temp_dir=tmp_path / "temp")
        t.archive.layout = "grouped"
        root /= "videos"
    root.mkdir(parents=True)
    metadata = root / "2026-01-01 - demo [BVdemo].info.json"
    other = root / "old title [BVdemo].info.json"
    metadata.touch()
    other.touch()
    state = StateStore(t.state_dir)
    engine = SyncEngine(state, ydl_factory=local_ydl)
    assert engine.sync_target(t, full=True).downloaded == 1
    assert metadata.read_bytes() == b""
    t.media.write_info_json = True
    engine.sync_target(t, full=True, dry_run=True)
    assert metadata.read_bytes() == b"" and len(local_ydl.calls) == 1
    result = engine.sync_target(t, full=True)
    assert result.downloaded == 1, result.errors
    assert json.loads(metadata.read_text(encoding="utf-8"))["id"] == "BVdemo"
    assert other.read_bytes() == b""
    assert engine.sync_target(t, full=True).already_archived == 1
    assert len(local_ydl.calls) == 2 and not state.load_failed()


def test_unidentified_empty_info_is_preserved_and_queued(tmp_path, local_ydl):
    t = replace(target_for(tmp_path, write_info_json=True), filename_template="%(title)s.%(ext)s")
    t.download_dir.mkdir(parents=True)
    metadata = t.download_dir / "demo.info.json"
    metadata.touch()
    state = StateStore(t.state_dir)
    engine = SyncEngine(state, ydl_factory=local_ydl)
    assert engine.sync_target(t, full=True).failed == 1
    failure, = state.load_failed()
    assert "无法确认空元数据文件归属" in failure.error
    assert metadata.read_bytes() == b""


def test_local_yt_dlp(tmp_path, local_ydl):
    t = target_for(tmp_path, write_subtitles=True, subtitle_langs=["zh"])
    state = StateStore(t.state_dir)
    engine = SyncEngine(state, ydl_factory=local_ydl)
    calls = local_ydl.calls

    def run(**options):
        summary = engine.sync_target(t, full=True, **options)
        assert not summary.errors, summary.errors
        return summary.downloaded

    assert run() == 1
    root = t.download_dir
    zh, = root.iterdir()
    assert zh.name.endswith(".zh.srt")
    with ArchiveDB(t.state_dir / "biliyt.db") as db:
        assert db.search("独立字幕")[0].local_path == zh.name
    stamp = zh.stat().st_mtime_ns
    assert run() == 0 and len(calls) == 1
    t.media.write_video = True
    assert run(dry_run=True) == 0 and len(calls) == 1
    assert run() == 1 and not calls[-1]["writesubtitles"]
    saved, = root.glob("*.mp4")
    assert streams(saved) == {"video", "audio"}
    t.media.subtitle_langs.append("en")
    assert run() == 1 and calls[-1]["subtitleslangs"] == ["en"]
    assert calls[-1]["skip_download"] and zh.stat().st_mtime_ns == stamp
    t.media.write_audio = True
    count = len(calls)
    assert run() == 1 and len(calls) == count
    assert streams(saved.with_suffix(".m4a")) == {"audio"}
    t.media.write_thumbnail = True
    assert run() == 1 and list(root.glob("*.jpg"))
    t.media.write_info_json = True
    assert run() == 1 and list(root.glob("*.info.json"))
    assert run() == 0

    # Narrowing the selection or losing a remote entry must not prune local files.
    def snapshot():
        return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in root.iterdir()}

    original = snapshot()
    progress = state.archive_path(t.id).read_bytes()
    count = len(calls)
    t.media.write_video = t.media.write_info_json = False
    assert run() == 0 and snapshot() == original
    local_ydl.feed.clear()
    assert run() == 0 and len(calls) == count
    assert snapshot() == original
    assert state.archive_path(t.id).read_bytes() == progress


@pytest.mark.parametrize("options,expected", [
    ({"write_audio": True}, {".m4a"}),
    ({"write_video": True, "write_audio": True}, {".mp4", ".m4a"}),
    ({"write_subtitles": True, "subtitle_langs": ["fr"]}, set()),
    ({"write_danmaku": True}, {".danmaku.xml"}),
])
def test_selected_files(tmp_path, local_ydl, options, expected):
    target = target_for(tmp_path, **options)
    state = StateStore(target.state_dir)
    engine = SyncEngine(state, ydl_factory=local_ydl)
    result = engine.sync_target(target, full=True)
    assert not result.failed and result.downloaded == int(bool(expected))
    assert not state.load_failed()
    root = target.download_dir
    assert {p.name for p in root.iterdir()} == {f"2026-01-01 - demo [BVdemo]{ext}" for ext in expected}
    for path in root.iterdir():
        if path.suffix == ".xml":
            assert "独立弹幕" in path.read_text(encoding="utf-8")
        else:
            assert streams(path) == ({"audio"} if path.suffix == ".m4a" else {"audio", "video"})
    if expected:
        assert engine.sync_target(target, full=True).already_archived == 1
        assert len(local_ydl.calls) == 1
    else:
        assert not state.read_archive_video_ids(target.id)


@pytest.mark.parametrize("fmt", ["srt", "vtt", "ass", "original"])
def test_subtitles_with_danmaku(tmp_path, local_ydl, fmt):
    t = target_for(tmp_path, write_subtitles=True, write_danmaku=True, subtitle_langs=["zh"], subtitle_format=fmt)
    t = replace(t, temp_dir=tmp_path / "temp")
    state = StateStore(t.state_dir)
    engine = SyncEngine(state, ydl_factory=local_ydl)
    result = engine.sync_target(t)
    assert result.downloaded == 1 and not result.failed, result.errors
    assert not state.load_failed() and state.read_archive_video_ids(t.id) == {"BVdemo"}
    ext = "srt" if fmt == "original" else fmt
    stem = "2026-01-01 - demo [BVdemo]"
    sub = t.download_dir / f"{stem}.zh.{ext}"
    xml = t.download_dir / f"{stem}.danmaku.xml"
    assert set(t.download_dir.iterdir()) == {sub, xml}
    assert xml.read_bytes() == "<i><d>独立弹幕</d></i>".encode()
    assert "独立字幕zh" in sub.read_text(encoding="utf-8")
    if ext in {"srt", "vtt"}:
        with ArchiveDB(t.state_dir / "biliyt.db") as db:
            assert [h.local_path for h in db.search("独立字幕")] == [sub.name]
    assert engine.sync_target(t).already_archived == engine.sync_target(t, full=True).already_archived == 1
    assert len(local_ydl.calls) == 1


def test_embedding_skips_danmaku_and_keeps_default_subtitle(tmp_path, local_ydl):
    t = target_for(tmp_path, write_video=True, write_subtitles=True, subtitle_langs=[],
                   embed_subtitles=True, write_danmaku=True)
    engine = SyncEngine(StateStore(t.state_dir), ydl_factory=local_ydl)
    result = engine.sync_target(t)
    assert result.downloaded == 1 and not result.failed, result.errors
    video, = t.download_dir.glob("*.mp4")
    assert streams(video) == {"video", "audio", "subtitle"}
    assert video.with_suffix(".danmaku.xml").is_file()


def test_all_subtitles_respects_danmaku_switch(tmp_path, local_ydl):
    t = target_for(tmp_path, write_subtitles=True, subtitle_langs=["all"], write_danmaku=False)
    result = SyncEngine(StateStore(t.state_dir), ydl_factory=local_ydl).sync_target(t)
    assert result.downloaded == 1 and not result.failed, result.errors
    assert sorted(p.name.split("]")[-1] for p in t.download_dir.iterdir()) == [".en.srt", ".zh.srt"]


@pytest.mark.parametrize("selection", [{"subtitle_langs": ["zh-Hans"]}, {}], ids=["single", "default"])
def test_retry_existing_danmaku_and_subtitle_restores_progress(tmp_path, local_ydl, selection):
    t = target_for(tmp_path, write_subtitles=True, write_danmaku=True, **selection)
    local_ydl.languages = ("zh-Hans",)
    t.download_dir.mkdir(parents=True)
    xml = t.download_dir / "demo [BVdemo].danmaku.xml"
    xml.write_bytes(b"<i/>")
    sub = t.download_dir / "demo [BVdemo].zh-Hans.srt"
    sub.write_text("1\n00:00:00,000 --> 00:00:01,000\n已有字幕\n", encoding="utf-8")
    stamps = [p.stat().st_mtime_ns for p in (xml, sub)]
    state = StateStore(t.state_dir)
    state.record_failure(target_id=t.id, platform="bilibili", url=local_ydl.feed[0]["url"],
                         video_id="BVdemo", error="ERROR: Preprocessing: Invalid data found")
    engine = SyncEngine(state, ydl_factory=local_ydl)
    summary, = engine.retry_failed({t.id: t})
    assert not summary.failed and not summary.downloaded and not state.load_failed()
    assert state.read_archive_video_ids(t.id) == {"BVdemo"}
    with ArchiveDB(t.state_dir / "biliyt.db") as db:
        assert [h.local_path for h in db.search("已有字幕")] == [sub.name]
    if selection:
        assert not local_ydl.calls
    else:
        attempt, = local_ydl.calls
        assert attempt["subtitleslangs"] == [lang for lang in t.media.subtitle_langs if lang != "zh-Hans"]
    calls = len(local_ydl.calls)
    assert engine.sync_target(t).already_archived == 1 and len(local_ydl.calls) == calls
    assert set(t.download_dir.iterdir()) == {xml, sub}
    assert [p.stat().st_mtime_ns for p in (xml, sub)] == stamps


@pytest.mark.parametrize("source,pattern", [("123", "all"), ("@demo", "zh|en")])
def test_backfill_preserves_converted_subtitles(tmp_path, local_ydl, source, pattern):
    t = target_for(tmp_path, source=source, write_subtitles=True, subtitle_langs=[pattern], subtitle_format="vtt")
    state = StateStore(t.state_dir)
    engine = SyncEngine(state, ydl_factory=local_ydl)
    local_ydl.languages = ("zh",)
    assert engine.sync_target(t).downloaded == 1
    original, = t.download_dir.glob("*.zh.vtt")
    original.write_bytes(b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nOriginal\n")
    snapshot = original.read_bytes(), original.stat().st_mtime_ns
    local_ydl.languages = ("zh", "en")
    assert engine.sync_target(t, full=True).downloaded == 1
    en, = t.download_dir.glob("*.en.vtt")
    assert "独立字幕en" in en.read_text(encoding="utf-8")
    assert (original.read_bytes(), original.stat().st_mtime_ns) == snapshot
    result = engine.sync_target(t, full=True, limit_override=1)
    assert not result.downloaded and not result.failed
    state.record_failure(target_id=t.id, platform=t.platform.value, url=local_ydl.feed[0]["url"],
                         video_id="BVdemo", error="interrupted")
    retry, = engine.retry_failed({t.id: t})
    assert not retry.failed and not retry.downloaded and not state.load_failed()
    assert (original.read_bytes(), original.stat().st_mtime_ns) == snapshot


@pytest.mark.parametrize("with_metadata", [True, False])
def test_local_audio_backfill_respects_filters(tmp_path, local_ydl, with_metadata):
    t = target_for(tmp_path, write_video=True, write_info_json=with_metadata)
    engine = SyncEngine(StateStore(t.state_dir), ydl_factory=local_ydl)
    assert engine.sync_target(t).downloaded == 1
    video, = t.download_dir.glob("*.mp4")
    audio = video.with_suffix(".m4a")
    t.media.write_audio = True
    t.filters.include_keywords = ["not-in-title-or-tags"]
    result = engine.sync_target(t, full=True)
    assert result.filtered_out == 1 and not result.downloaded and not audio.exists()
    t.filters.include_keywords = ["demo" if with_metadata else "sample"]
    t.filters.date_after = "20260102"
    engine.state.record_failure(target_id=t.id, platform=t.platform.value, url=local_ydl.feed[0]["url"],
                                video_id="BVdemo", error="interrupted")
    retry, = engine.retry_failed({t.id: t})
    assert retry.filtered_out == 1 and not retry.failed and not audio.exists()
    t.filters.date_after = None
    assert engine.sync_target(t, full=True).downloaded == 1
    assert streams(audio) == {"audio"} and len(local_ydl.calls) == 1


@pytest.mark.parametrize("mode", ["listing", "partial", "retry"])
def test_local_audio_uses_current_title_and_tags(tmp_path, local_ydl, sample_files, mode):
    t = target_for(tmp_path, source="@demo", write_audio=True)
    t.download_dir.mkdir(parents=True)
    video = t.download_dir / "demo [BVdemo].mp4"
    shutil.copyfile(sample_files[0], video)
    video.with_suffix(".info.json").write_text('{"id":"BVdemo","title":"old","tags":["old"]}')
    local_ydl.feed[0]["title"] = "demo"
    if mode == "listing":
        local_ydl.feed[0]["tags"] = ["sample"]
    state = StateStore(t.state_dir)
    engine = SyncEngine(state, ydl_factory=local_ydl)
    t.filters.include_keywords = ["old"]
    if mode == "retry":
        state.record_failure(target_id=t.id, platform="youtube", url=local_ydl.feed[0]["url"],
                             video_id="BVdemo", error="interrupted")
        result, = engine.retry_failed({t.id: t})
    else:
        result = engine.sync_target(t, full=True)
    assert result.filtered_out == 1 and not result.failed and not video.with_suffix(".m4a").exists()
    t.filters.include_keywords = ["sample"]
    assert engine.sync_target(t, full=True).downloaded == 1
    assert streams(video.with_suffix(".m4a")) == {"audio"} and not local_ydl.calls


@pytest.mark.parametrize("kind", ["subtitle", "cover", "mixed"])
def test_incremental_recovers_saved_sidecars(tmp_path, local_ydl, kind):
    t = target_for(tmp_path, write_subtitles=kind != "cover", write_thumbnail=kind == "cover",
                   write_danmaku=kind == "mixed", subtitle_langs=["zh"])
    t.download_dir.mkdir(parents=True)
    stem = t.download_dir / "2026-01-01 - demo [BVdemo]"
    if kind == "cover":
        stem.with_suffix(".jpg").write_bytes(b"old cover")
    else:
        stem.with_suffix(".zh.srt").write_bytes(b"1\n00:00:00,000 --> 00:00:01,000\nOriginal\n")
        stem.with_suffix(".zh.vtt").write_bytes(b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nAlternate\n")
    if kind == "mixed":
        stem.with_suffix(".danmaku.xml").write_bytes(b"<i/>")
    saved = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in t.download_dir.iterdir()}
    state = StateStore(t.state_dir)
    engine = SyncEngine(state, ydl_factory=local_ydl)
    result = engine.sync_target(t)
    assert result.downloaded == 1, result.errors
    assert state.read_archive_video_ids(t.id) == {"BVdemo"}
    if kind != "cover":
        with ArchiveDB(t.state_dir / "biliyt.db") as db:
            assert [h.local_path for h in db.search("Original")] == [stem.with_suffix(".zh.srt").name]
            assert [h.local_path for h in db.search("Alternate")] == [stem.with_suffix(".zh.vtt").name]
    assert engine.sync_target(t).already_archived == 1 and len(local_ydl.calls) == 1
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in t.download_dir.iterdir()} == saved


@pytest.mark.parametrize("source", ["123", "@demo"])
@pytest.mark.parametrize("option,suffix", [
    ("video", ".mp4"), ("audio", ".m4a"), ("thumbnail", ".jpg"),
    ("subtitles", ".zh.srt"), ("info_json", ".info.json"),
])
def test_retry_restores_independent_file(tmp_path, local_ydl, source, option, suffix):
    t = target_for(tmp_path, source=source, subtitle_langs=["zh"], **{"write_" + option: True})
    t.download_dir.mkdir(parents=True)
    path = t.download_dir / ("demo [BVdemo]" + suffix)
    path.write_bytes(b'{"id":"BVdemo","title":"Recovered"}' if option == "info_json"
                     else b"1\n00:00:00,000 --> 00:00:01,000\nRecovered\n")
    saved = path.read_bytes(), path.stat().st_mtime_ns
    state = StateStore(t.state_dir)
    state.record_failure(target_id=t.id, platform=t.platform.value, url=local_ydl.feed[0]["url"],
                         video_id="BVdemo", error="interrupted")
    engine = SyncEngine(state, ydl_factory=local_ydl)
    result, = engine.retry_failed({t.id: t})
    assert not result.failed and not result.downloaded and not state.load_failed()
    assert state.read_archive_entries(t.id) == {f"{t.platform.value} BVdemo"}
    if option in {"subtitles", "info_json"}:
        with ArchiveDB(t.state_dir / "biliyt.db") as db:
            assert db.search("Recovered")
    assert engine.sync_target(t).already_archived == 1 and not local_ydl.calls
    assert (path.read_bytes(), path.stat().st_mtime_ns) == saved


@pytest.mark.parametrize("options", [{}, {"write_subtitles": True, "subtitle_langs": ["fr"]}])
def test_retry_does_not_restore_unselected_files(tmp_path, local_ydl, options):
    t = target_for(tmp_path, **options)
    t.download_dir.mkdir(parents=True)
    (t.download_dir / "demo [BVdemo].zh.srt").write_bytes(b"unselected")
    state = StateStore(t.state_dir)
    state.record_failure(target_id=t.id, platform="bilibili", url=local_ydl.feed[0]["url"],
                         video_id="BVdemo", error="interrupted")
    result, = SyncEngine(state, ydl_factory=local_ydl).retry_failed({t.id: t})
    assert not result.failed and not state.read_archive_entries(t.id)


@pytest.mark.parametrize("source", ["123", "@demo"])
@pytest.mark.parametrize("languages", [["zh"], ["zh", "en"]], ids=["complete", "missing-en"])
@pytest.mark.parametrize("field,value", [("exclude_keywords", ["demo"]), ("date_after", "20260201")])
def test_filtered_retry_never_marks_complete(tmp_path, local_ydl, source, languages, field, value):
    t = target_for(tmp_path, source=source, write_subtitles=True, subtitle_langs=languages)
    t.download_dir.mkdir(parents=True)
    stem = t.download_dir / "2026-01-01 - demo [BVdemo]"
    stem.with_suffix(".zh.srt").write_bytes(b"Original")
    state = StateStore(t.state_dir)
    state.record_failure(target_id=t.id, platform=t.platform.value, url=local_ydl.feed[0]["url"],
                         video_id="BVdemo", error="interrupted")
    engine = SyncEngine(state, ydl_factory=local_ydl)
    filtered = replace(t, filters=t.filters.model_copy(update={field: value}))
    result, = engine.retry_failed({t.id: filtered})
    assert result.filtered_out == 1 and not state.read_archive_entries(t.id)
    assert not stem.with_suffix(".en.srt").exists()
    assert engine.sync_target(t).downloaded == 1
    if "en" in languages:
        assert stem.with_suffix(".en.srt").stat().st_size
    assert state.read_archive_video_ids(t.id) == {"BVdemo"}
    assert stem.with_suffix(".zh.srt").read_bytes() == b"Original"


@pytest.mark.parametrize("old", ["metadata", "subtitle"])
def test_retry_indexes_existing_and_new_files(tmp_path, local_ydl, old):
    t = target_for(tmp_path, write_subtitles=True, subtitle_langs=["zh", "en"],
                   write_video=True, write_info_json=True)
    t.download_dir.mkdir(parents=True)
    path = t.download_dir / "old [BVdemo]"
    if old == "metadata":
        path = path.with_suffix(".info.json")
        path.write_bytes(b'{"id":"BVdemo","title":"SavedOriginal"}')
    else:
        path = path.with_suffix(".zh.srt")
        path.write_bytes(b"1\n00:00:00,000 --> 00:00:01,000\nSavedOriginal\n")
    state = StateStore(t.state_dir)
    state.record_failure(target_id=t.id, platform="bilibili", url=local_ydl.feed[0]["url"],
                         video_id="BVdemo", error="interrupted")
    result, = SyncEngine(state, ydl_factory=local_ydl).retry_failed({t.id: t})
    assert result.downloaded == 1 and not state.load_failed()
    assert state.read_archive_video_ids(t.id) == {"BVdemo"}
    with ArchiveDB(t.state_dir / "biliyt.db") as db:
        assert db.search("SavedOriginal")
        assert any(h.local_path.endswith(".en.srt") for h in db.search("独立字幕en"))


@pytest.mark.parametrize("excluded", [False, True])
def test_retry_recovers_complete_part_when_sibling_fails(tmp_path, local_ydl, excluded):
    t = target_for(tmp_path, write_subtitles=True, subtitle_langs=["zh"])
    if excluded:
        t.filters.exclude_keywords = ["FirstTrack"]
    t.download_dir.mkdir(parents=True)
    p1 = t.download_dir / "demo [BVdemo_p1].zh.srt"
    p1.write_bytes(b"1\n00:00:00,000 --> 00:00:01,000\nFirstTrack\n")
    base = local_ydl.feed[0]["url"]

    class Parts(local_ydl):
        def extract_info(self, source, *args, **kwargs):
            return {"entries": [{"url": base + "?p=1", "title": "FirstTrack"},
                                {"url": base + "?p=2", "title": "SecondTrack"}]}

        def download(self, urls):
            assert urls == [base + "?p=2"]
            raise yt_dlp.utils.DownloadError("P2 unavailable")

    state = StateStore(t.state_dir)
    state.record_failure(target_id=t.id, platform="bilibili", url=base, video_id="BVdemo", error="interrupted")
    result, = SyncEngine(state, ydl_factory=Parts).retry_failed({t.id: t})
    assert result.failed == 1
    failure, = state.load_failed()
    assert failure.url == base + "?p=2"
    if excluded:
        assert not state.read_archive_video_ids(t.id)
        return
    assert state.read_archive_video_ids(t.id) == {"BVdemo_p1"}
    with ArchiveDB(t.state_dir / "biliyt.db") as db:
        assert [h.local_path for h in db.search("FirstTrack")] == [p1.name]


def test_retry_indexes_every_format_of_same_language(tmp_path, local_ydl):
    t = target_for(tmp_path, write_subtitles=True, subtitle_langs=["zh"], write_danmaku=True)
    t.download_dir.mkdir(parents=True)
    stem = t.download_dir / "demo [BVdemo]"
    stem.with_suffix(".danmaku.xml").write_bytes(b"<i/>")
    stem.with_suffix(".zh.srt").write_bytes(b"1\n00:00:00,000 --> 00:00:01,000\nOriginal\n")
    stem.with_suffix(".zh.vtt").write_bytes(b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nAlternate\n")
    state = StateStore(t.state_dir)
    state.record_failure(target_id=t.id, platform="bilibili", url=local_ydl.feed[0]["url"],
                         video_id="BVdemo", error="Invalid data found")
    result, = SyncEngine(state, ydl_factory=local_ydl).retry_failed({t.id: t})
    assert not result.failed and not state.load_failed() and not local_ydl.calls
    with ArchiveDB(t.state_dir / "biliyt.db") as db:
        for word, ext in (("Original", ".zh.srt"), ("Alternate", ".zh.vtt")):
            assert [h.local_path for h in db.search(word)] == [stem.with_suffix(ext).name]


def test_local_audio_ignores_stale_live_flag(tmp_path, local_ydl, sample_files):
    t = target_for(tmp_path, source="@demo", write_audio=True)
    t.download_dir.mkdir(parents=True)
    video = t.download_dir / "demo [BVdemo].mp4"
    shutil.copyfile(sample_files[0], video)
    video.with_suffix(".info.json").write_bytes(b'{"id":"BVdemo","is_live":true}')
    local_ydl.feed[0]["live_status"] = "was_live"
    result = SyncEngine(StateStore(t.state_dir), ydl_factory=local_ydl).sync_target(t, full=True)
    assert result.downloaded == 1 and not local_ydl.calls
    assert streams(video.with_suffix(".m4a")) == {"audio"}


def test_retry_mixed_tracks_keeps_failure_if_indexing_fails(tmp_path, local_ydl, monkeypatch):
    t = target_for(tmp_path, write_subtitles=True, write_danmaku=True)
    local_ydl.languages = ("zh-Hans",)
    t.download_dir.mkdir(parents=True)
    (t.download_dir / "demo [BVdemo].danmaku.xml").write_bytes(b"<i/>")
    (t.download_dir / "demo [BVdemo].zh-Hans.srt").write_bytes(b"existing")
    state = StateStore(t.state_dir)
    state.record_failure(target_id=t.id, platform="bilibili", url=local_ydl.feed[0]["url"],
                         video_id="BVdemo", error="Invalid data found")
    monkeypatch.setattr("biliyt.db.index_subtitle_file", lambda *args: False)
    summary, = SyncEngine(state, ydl_factory=local_ydl).retry_failed({t.id: t})
    assert summary.failed == 1 and not state.read_archive_video_ids(t.id)
    failure, = state.load_failed()
    assert failure.video_id == "BVdemo" and failure.attempts == 2
    assert "无法恢复字幕索引" in failure.error


def test_cli_dry_run_then_sync_independent_targets(tmp_path, local_ydl, monkeypatch):
    monkeypatch.setattr(yt_dlp, "YoutubeDL", local_ydl)
    config = tmp_path / "config.yaml"
    config.write_text("""
media: {write_video: false, write_subtitles: false, write_thumbnail: false, write_info_json: false}
platforms:
  bilibili:
    media: {write_thumbnail: true}
targets:
  - {id: info, source: "111", media: {write_thumbnail: false, write_info_json: true}}
  - {id: cover, source: "222"}
  - {id: disabled, source: "333", enabled: false}
""", encoding="utf-8")
    runner = CliRunner()
    cmd = ["sync", "-c", str(config), "--full"]
    dry = runner.invoke(app, [*cmd, "--dry-run"])
    assert dry.exit_code == 0, dry.output
    info_source = "https://space.bilibili.com/111/upload/video"
    assert set(local_ydl.probes) == {info_source, "https://space.bilibili.com/222/upload/video"}
    assert not local_ydl.calls
    assert list(tmp_path.iterdir()) == [config]

    real = runner.invoke(app, cmd)
    assert real.exit_code == 0, real.output
    root = tmp_path / "downloads/bilibili"
    assert {p.name for p in root.iterdir()} == {"cover", "info"}
    info, = (root / "info").iterdir()
    cover, = (root / "cover").iterdir()
    assert info.name.endswith(".info.json") and json.loads(info.read_text(encoding="utf-8"))["id"] == "BVdemo"
    assert cover.suffix == ".jpg" and streams(cover) == {"video"}
    state = StateStore(tmp_path / "state")
    assert state.read_archive_video_ids("cover") == state.read_archive_video_ids("info") == {"BVdemo"}
    local_ydl.probes.clear()
    repeat = runner.invoke(app, [*cmd, "-t", "info"])
    assert repeat.exit_code == 0, repeat.output
    assert local_ydl.probes == [info_source, "https://www.bilibili.com/video/BVdemo"]
    assert len(local_ydl.calls) == 2
