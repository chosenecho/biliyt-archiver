"""Offline CLI probes with real yt-dlp cookie loading and writeback."""

import pytest
import yt_dlp
from typer.testing import CliRunner

from biliyt.cli import app


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("""
targets:
  - id: demo
    source: "111"
    auth: {cookies_file: cookies.txt}
""", encoding="utf-8")
    return path


@pytest.mark.parametrize("cmd", [["probe"], ["sync", "--dry-run", "--limit", "1"], ["sync", "--dry-run"]])
def test_preview_no_writes(config, cmd, monkeypatch):
    path = config.with_name("cookies.txt")
    path.write_text(
        "# Netscape HTTP Cookie File\n.example.org\tTRUE\t/\tFALSE\t0\ttest\tvalue\n",
        encoding="utf-8-sig",
    )
    before = path.read_bytes(), path.stat().st_mtime_ns
    calls = []

    def listing(self, url, download):
        assert not download and not self.cache.enabled
        assert self.cookiejar.get_cookie_header("https://example.org/") == "test=value"
        self.cookiejar.clear()
        calls.append(url)
        return {"entries": [{"id": "BVone", "title": "First"}, {"id": "BVtwo", "title": "Second"}]}

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", listing)
    result = CliRunner().invoke(app, [*cmd, "-c", str(config)])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1, result.output
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert set(config.parent.iterdir()) == {config, path}
    if "--limit" in cmd:
        output = "".join(result.output.split())
        assert "[dry-run1]First" in output and "Second" not in output
        assert "共2条候选，仅预览前1条" in output
        assert "限额按成功下载数计算，过滤或失败时会继续尝试后续候选" in output
    else:
        assert "仅预览" not in result.output


@pytest.mark.parametrize("data", [
    None, b"", b"\xffsecret", b"# Netscape HTTP Cookie File\nsecret",
    b"# Netscape HTTP Cookie File\n.example.org\tFALSE\t/\tFALSE\t0\ttest\tsecret",
])
def test_dry_run_cookie_error(config, data, monkeypatch):
    path = config.with_name("cookies.txt")
    if data is not None:
        path.write_bytes(data)
    monkeypatch.setattr(yt_dlp, "YoutubeDL", lambda opts: pytest.fail("invalid cookies"))
    result = CliRunner().invoke(app, ["sync", "--dry-run", "-c", str(config)])
    assert result.exit_code == 2, result.output
    assert "Cookie" in result.output and "secret" not in result.output
    assert path.read_bytes() == data if data is not None else not path.exists()
