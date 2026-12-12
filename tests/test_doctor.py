from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from biliyt import doctor
from biliyt.cli import app


@pytest.fixture
def check_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(doctor, "_cmd_version", lambda *args: "installed")
    monkeypatch.setattr(doctor, "_test_proxy_tcp", lambda proxy: (True, "ok"))
    factory = MagicMock()
    monkeypatch.setattr(doctor.yt_dlp, "YoutubeDL", factory)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        """
targets:
  - {id: skipped, platform: youtube, source: '@skip', enabled: false}
  - {id: bili, platform: bilibili, source: '123'}
  - id: yt
    platform: youtube
    source: '@example'
    auth: {cookies_file: cookies.txt}
    proxy: http://localhost:3128
    filters: {max_duration: 1, date_after: '20250101'}
""",
        encoding="utf-8",
    )
    (tmp_path / "cookies.txt").write_text("sample", encoding="utf-8")
    return cfg, factory


def test_youtube_check_is_opt_in(check_env):
    cfg, factory = check_env
    args = ["check", "-c", str(cfg)]
    runner = CliRunner()
    assert runner.invoke(app, args).exit_code == 0
    factory.assert_not_called()
    extract = factory.return_value.__enter__.return_value.extract_info
    extract.return_value = {"vcodec": "avc1", "acodec": "aac"}
    result = runner.invoke(app, [*args, "--youtube-video", "aBc_123-456"])
    assert result.exit_code == 0, result.output
    extract.assert_called_once_with("https://www.youtube.com/watch?v=aBc_123-456", download=False)
    opts = factory.call_args.args[0]
    assert opts["proxy"] == "http://localhost:3128"
    assert opts["cookiefile"].read() == "sample"
    assert opts["simulate"] and "download_archive" not in opts
    assert "match_filter" not in opts and "daterange" not in opts


@pytest.mark.parametrize("video,audio", [("none", "none"), ("avc1", "none"), ("none", "aac")])
def test_youtube_check_rejects_incomplete_formats(check_env, video, audio):
    cfg, factory = check_env
    factory.return_value.__enter__.return_value.extract_info.return_value = {"vcodec": video, "acodec": audio}
    result = CliRunner().invoke(app, ["check", "-c", str(cfg), "--youtube-video", "aBc_123-456"])
    assert result.exit_code == 1
    assert "未选出完整音视频流" in result.output


def test_youtube_check_rejects_bad_input_and_redacts_errors(check_env):
    cfg, factory = check_env
    args = ["check", "-c", str(cfg), "--youtube-video"]
    runner = CliRunner()
    assert runner.invoke(app, [*args, "invalid"]).exit_code == 1
    factory.assert_not_called()
    factory.return_value.__enter__.return_value.extract_info.side_effect = RuntimeError("private-value")
    result = runner.invoke(app, [*args, "aBc_123-456"])
    assert result.exit_code == 1
    assert "视频解析失败" in result.output and "private-value" not in result.output


def test_youtube_check_requires_enabled_target(check_env):
    cfg, factory = check_env
    args = ["check", "-c", str(cfg), "--youtube-video", "aBc_123-456"]
    cfg.write_text("targets: [{id: yt, source: '@example', platform: youtube, enabled: false}]")
    runner = CliRunner()
    result = runner.invoke(app, args)
    assert result.exit_code == 1 and "没有启用" in result.output
    cfg.unlink()
    assert runner.invoke(app, args).exit_code == 1
    factory.assert_not_called()


def test_invalid_proxy_does_not_expose_credentials():
    ok, detail = doctor._test_proxy_tcp("http://user:private-value@localhost:bad")
    assert not ok and "private-value" not in detail
