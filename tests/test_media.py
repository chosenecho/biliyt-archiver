"""Exercise actual yt-dlp file output using only generated local media."""

import json
import shutil
import subprocess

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
        feed = [{"id": "BVdemo", "url": url}]

        def __init__(self, opts):
            super().__init__({**opts, "enable_file_urls": True, "noprogress": True}, auto_init=False)

        def extract_info(self, source, *args, **kwargs):
            self.probes.append(source)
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
                ],
                "subtitles": {lang: [{"ext": "srt", "data": f"1\n00:00:00,000 --> 00:00:01,000\n独立字幕{lang}\n"}]
                              for lang in ("zh", "en")} | {
                    "danmaku": [{"ext": "xml", "data": "<i><d>独立弹幕</d></i>"}],
                },
            })
            return 0

    return Local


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
    assert local_ydl.probes == [info_source] and len(local_ydl.calls) == 2
