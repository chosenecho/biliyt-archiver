"""Tests for yt-dlp option building and filter evaluation."""

from pathlib import Path

from biliyt.config import AppConfig, FilterConfig, MediaConfig, resolve_target
from biliyt.options import (
    build_download_opts,
    build_format_options,
    build_probe_opts,
    detect_js_runtimes,
    evaluate_video_filters,
    parse_cookies_from_browser,
)
from biliyt.platform import Platform


def test_parse_cookies_from_browser() -> None:
    assert parse_cookies_from_browser("chrome") == ("chrome", None, None, None)
    assert parse_cookies_from_browser("edge:Default") == ("edge", "Default", None, None)
    assert parse_cookies_from_browser("firefox+gnomekeyring:work::personal") == (
        "firefox",
        "work",
        "GNOMEKEYRING",
        "personal",
    )


def test_build_format_options() -> None:
    fmt, sort_order = build_format_options(MediaConfig(max_height=1080, container="mp4", prefer_codec="avc"))
    assert "height<=1080" in fmt
    assert "vcodec^=avc" in fmt
    assert "res:1080" in sort_order
    assert "vcodec:h264" in sort_order
    assert "ext:mp4:m4a" in sort_order


def test_audio_prefers_separate_stream_before_combined() -> None:
    media = MediaConfig(write_audio=True, write_video=False)
    assert build_format_options(media) == ("bestaudio/best", [])


def test_detect_js_runtimes_prefers_deno_then_node(monkeypatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/node" if name == "node" else None)
    assert detect_js_runtimes("auto") == {"node": {"path": "/usr/bin/node"}}
    assert detect_js_runtimes("none") == {}
    assert detect_js_runtimes("deno:/opt/deno") == {"deno": {"path": "/opt/deno"}}


def test_evaluate_video_filters() -> None:
    filters = FilterConfig(
        min_duration=60,
        max_duration=600,
        min_views=1000,
        include_keywords=["python", "ai"],
        exclude_keywords=["广告"],
        skip_live=True,
        skip_shorts=True,
    )

    assert evaluate_video_filters({"live_status": "is_live"}, filters, Platform.YOUTUBE) is not None
    assert (
        evaluate_video_filters(
            {"webpage_url": "https://www.youtube.com/shorts/abc"}, filters, Platform.YOUTUBE
        )
        is not None
    )
    assert evaluate_video_filters({"title": "Python 实战", "duration": 30}, filters, Platform.YOUTUBE) is not None
    assert evaluate_video_filters({"title": "Python 实战", "duration": 900}, filters, Platform.YOUTUBE) is not None
    assert (
        evaluate_video_filters(
            {"title": "Python 实战", "duration": 180, "view_count": 500}, filters, Platform.YOUTUBE
        )
        is not None
    )
    assert (
        evaluate_video_filters(
            {"title": "Python 广告推广", "duration": 180, "view_count": 5000}, filters, Platform.YOUTUBE
        )
        is not None
    )
    # Missing include keyword fails on full metadata, deferred on incomplete listing
    assert (
        evaluate_video_filters(
            {"title": "日常 Vlog", "duration": 180, "view_count": 5000},
            filters,
            Platform.YOUTUBE,
            incomplete=False,
        )
        is not None
    )
    assert (
        evaluate_video_filters(
            {"title": "日常 Vlog", "duration": 180, "view_count": 5000},
            filters,
            Platform.YOUTUBE,
            incomplete=True,
        )
        is None
    )
    # Valid match passes
    assert (
        evaluate_video_filters(
            {"title": "AI Agent 教程", "duration": 240, "view_count": 5000},
            filters,
            Platform.YOUTUBE,
            incomplete=False,
        )
        is None
    )


def test_download_filter_reports_only_rejections(tmp_path: Path) -> None:
    cfg = AppConfig.model_validate({
        "filters": {"date_after": "20240101", "include_keywords": ["Python"], "min_duration": 30},
        "targets": [{"id": "y1", "source": "@mkbhd"}],
    })
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    reasons = []
    opts = build_download_opts(target, archive_path=None, on_filtered=reasons.append)
    assert "daterange" not in opts
    match = opts["match_filter"]
    assert match({"title": "Intro"}, incomplete=True) is None
    assert match({"tags": ["python"], "upload_date": "20240101"}) is None
    assert reasons == []

    keyword = match({"title": "Intro"})
    date = match({"upload_date": "20231231"}, incomplete=True)
    duration = match({"duration": 10}, incomplete=True)
    assert "包含关键词" in keyword
    assert "20231231" in date
    assert "时长过短" in duration
    assert reasons == [keyword, date, duration]


def test_build_download_opts_bilibili_and_youtube(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/node" if name == "node" else None)

    cfg = AppConfig.model_validate(
        {
            "media": {
                "write_danmaku": True,
                "sponsorblock_remove": ["sponsor"],
                "subtitle_format": "srt",
                "convert_thumbnail": "jpg",
            },
            "platforms": {
                "youtube": {"proxy": "http://127.0.0.1:7890", "impersonate": "chrome"},
                "bilibili": {"auth": {"cookies_from_browser": "edge"}},
            },
            "targets": [
                {"id": "b1", "source": "946974"},
                {"id": "y1", "source": "@mkbhd"},
            ],
        }
    )

    b_target = resolve_target(cfg, cfg.targets[0], tmp_path)
    b_opts = build_download_opts(b_target, archive_path=tmp_path / "b1.txt")
    assert "danmaku" in b_opts["subtitleslangs"]
    assert b_opts["cookiesfrombrowser"] == ("edge", None, None, None)
    assert "js_runtimes" not in b_opts
    assert "proxy" not in b_opts
    pp_keys = [pp["key"] for pp in b_opts["postprocessors"]]
    assert "SponsorBlock" not in pp_keys
    # Mixed tracks need the engine to detach XML before adding the converter.
    assert "FFmpegSubtitlesConvertor" not in pp_keys
    assert "FFmpegThumbnailsConvertor" in pp_keys
    assert "FFmpegMetadata" in pp_keys

    y_target = resolve_target(cfg, cfg.targets[1], tmp_path)
    y_opts = build_download_opts(y_target, archive_path=tmp_path / "y1.txt")
    assert "danmaku" not in y_opts["subtitleslangs"]
    assert y_opts["sleep_interval_subtitles"] == y_target.rate_limit.sleep_requests
    assert y_opts["proxy"] == "http://127.0.0.1:7890"
    assert y_opts["js_runtimes"] == {"node": {"path": "/usr/bin/node"}}
    assert str(y_opts["impersonate"]) == "chrome"
    y_pp_keys = [pp["key"] for pp in y_opts["postprocessors"]]
    assert "SponsorBlock" in y_pp_keys
    assert "ModifyChapters" in y_pp_keys


def test_subtitle_converter_remains_for_ordinary_downloads(tmp_path: Path) -> None:
    cfg = AppConfig.model_validate({
        "media": {
            "write_subtitles": True,
            "write_danmaku": False,
            "subtitle_langs": ["zh"],
            "subtitle_format": "vtt",
        },
        "targets": [{"id": "b1", "source": "946974"}],
    })
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    opts = build_download_opts(target, archive_path=None)

    assert {
        "key": "FFmpegSubtitlesConvertor",
        "format": "vtt",
        "when": "before_dl",
    } in opts["postprocessors"]


def test_build_download_opts_sets_temp_dir(tmp_path: Path) -> None:
    cfg = AppConfig.model_validate(
        {
            "paths": {
                "download_dir": str(tmp_path / "dl"),
                "state_dir": str(tmp_path / "state"),
                "temp_dir": str(tmp_path / "fast_tmp"),
            },
            "targets": [{"id": "b1", "source": "946974"}],
        }
    )
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    opts = build_download_opts(target, archive_path=tmp_path / "b1.txt")
    assert opts["paths"]["home"] == str((tmp_path / "dl" / "bilibili" / "b1").resolve())
    assert opts["paths"]["temp"] == str((tmp_path / "fast_tmp").resolve())


def test_build_probe_opts_lazy_playlist_and_full_mode(tmp_path: Path) -> None:
    cfg = AppConfig.model_validate(
        {
            "filters": {"recent_limit": 20, "early_stop_after": 3},
            "targets": [
                {"id": "b1", "source": "946974"},
                {"id": "b2", "source": "946974", "filters": {"early_stop_after": None}},
            ],
        }
    )
    t1 = resolve_target(cfg, cfg.targets[0], tmp_path)
    t2 = resolve_target(cfg, cfg.targets[1], tmp_path)

    inc_opts = build_probe_opts(t1, full=False)
    assert inc_opts["lazy_playlist"] is True
    assert inc_opts["playlistend"] == 20

    full_opts = build_probe_opts(t1, limit_override=5, full=True)
    assert "lazy_playlist" not in full_opts
    assert "playlistend" not in full_opts

    no_stop_opts = build_probe_opts(t2, full=False)
    assert "lazy_playlist" not in no_stop_opts
    assert no_stop_opts["playlistend"] == 20
