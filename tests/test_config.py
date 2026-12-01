"""Tests for YAML config loading, validation, and override layering."""

from pathlib import Path

import pytest

from biliyt.config import AppConfig, load_config, resolve_target
from biliyt.platform import Platform


def test_load_and_resolve_partial_overrides(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
paths:
  download_dir: "./out"
  state_dir: "./st"
media:
  max_height: 1080
  write_subtitles: true
filters:
  recent_limit: 20
  date_after: "20260101"
  skip_live: true
platforms:
  youtube:
    proxy: "http://127.0.0.1:7890"
    auth:
      cookies_file: "./cookies/yt.txt"
    rate_limit:
      sleep_interval: 2.0
      max_sleep_interval: 5.0
targets:
  - id: "yt_creator"
    source: "@mkbhd"
    media:
      max_height: 2160
    filters:
      recent_limit: 5
  - id: "bili_up"
    source: "946974"
    proxy: null
""",
        encoding="utf-8",
    )

    cfg, base_dir = load_config(cfg_file)
    assert base_dir == tmp_path.resolve()

    yt_target = resolve_target(cfg, cfg.targets[0], base_dir)
    assert yt_target.platform == Platform.YOUTUBE
    assert yt_target.url == "https://www.youtube.com/@mkbhd/videos"
    assert yt_target.proxy == "http://127.0.0.1:7890"
    assert yt_target.auth.cookies_file == str((tmp_path / "cookies/yt.txt").resolve())
    assert yt_target.media.max_height == 2160
    assert yt_target.filters.recent_limit == 5
    assert yt_target.media.write_subtitles is True
    assert yt_target.filters.date_after == "20260101"
    assert yt_target.filters.skip_live is True
    assert yt_target.rate_limit.sleep_interval == 2.0
    assert yt_target.download_dir == (tmp_path / "out/youtube/yt_creator").resolve()

    bili_target = resolve_target(cfg, cfg.targets[1], base_dir)
    assert bili_target.platform == Platform.BILIBILI
    assert bili_target.proxy is None
    assert bili_target.url == "https://space.bilibili.com/946974/upload/video"


def test_duplicate_target_ids_rejected() -> None:
    with pytest.raises(ValueError, match="重复"):
        AppConfig.model_validate(
            {
                "targets": [
                    {"id": "dup", "source": "946974"},
                    {"id": "dup", "source": "@mkbhd"},
                ]
            }
        )


def test_invalid_duration_and_date_bounds_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="min_duration"):
        AppConfig.model_validate({"filters": {"min_duration": 300, "max_duration": 60}})

    bad_merged = tmp_path / "bad.yaml"
    bad_merged.write_text(
        "filters:\n  min_duration: 300\ntargets:\n"
        "  - id: short_target\n    source: '@mkbhd'\n"
        "    filters:\n      max_duration: 60\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="short_target.*filters"):
        load_config(bad_merged)

    with pytest.raises(ValueError, match="date_after.*date_before"):
        AppConfig.model_validate({"filters": {"date_after": "20260102", "date_before": "20260101"}})


def test_config_example_yaml_loads_and_resolves() -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    cfg, base_dir = load_config(example)
    assert cfg.paths.temp_dir is None
    assert cfg.rate_limit.concurrency == 1
    assert cfg.filters.early_stop_after == 3
    assert cfg.platforms[Platform.BILIBILI].archive is not None
    assert cfg.platforms[Platform.BILIBILI].archive.comments.refresh_recent_days == 0
    assert [t.id for t in cfg.targets] == ["bili_example", "yt_example"]
    for t in cfg.targets:
        resolved = resolve_target(cfg, t, base_dir)
        assert resolved.url.startswith("https://")
        assert resolved.enabled is False


def test_cli_init_copies_template_and_creates_cookies_dir(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from biliyt.cli import app

    out_cfg = tmp_path / "work" / "config.yaml"
    result = CliRunner().invoke(app, ["init", "--config", str(out_cfg)])
    assert result.exit_code == 0, result.output
    assert out_cfg.is_file()
    assert (out_cfg.parent / "cookies").is_dir()
    cfg, _ = load_config(out_cfg)
    assert len(cfg.targets) == 2


def test_archive_sleep_partial_override_and_nested_inheritance(tmp_path: Path) -> None:
    cfg = AppConfig.model_validate(
        {
            "platforms": {
                "bilibili": {
                    "archive": {
                        "api_sleep_min": 0.5,
                        "api_sleep_max": 20,
                        "comments": {"enabled": True, "top_n": 25},
                    }
                }
            },
            "targets": [
                {
                    "id": "bili",
                    "source": "946974",
                    "archive": {
                        "api_sleep_max": 1,
                        "comments": {"top_n": 5},
                    },
                }
            ],
        }
    )
    resolved = resolve_target(cfg, cfg.targets[0], tmp_path)
    assert resolved.archive.api_sleep_min == 0.5
    assert resolved.archive.api_sleep_max == 1
    assert resolved.archive.comments.enabled is True
    assert resolved.archive.comments.top_n == 5


@pytest.mark.parametrize(
    "raw",
    [
        {"medai": {}},
        {"platforms": {"bilibili": {"archive": {"comments": {"topn": 5}}}}},
        {"targets": [{"id": "a", "source": "946974", "filters": {"max_duraton": 60}}]},
    ],
)
def test_unknown_config_fields_rejected(raw: dict) -> None:
    with pytest.raises(ValueError, match="extra_forbidden"):
        AppConfig.model_validate(raw)


@pytest.mark.parametrize("value", ["20260230", "2026-01-01"])
def test_invalid_date_rejected(value: str) -> None:
    with pytest.raises(ValueError, match="date_after"):
        AppConfig.model_validate({"filters": {"date_after": value}})
