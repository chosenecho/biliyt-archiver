"""Integration checks across CLI, dispatch, transport, and a fresh downloads-only rebuild."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from contract import generate
from typer.testing import CliRunner

from biliyt import youtube
from biliyt.bilibili.client import BilibiliApiError, BilibiliWebClient
from biliyt.cli import app
from biliyt.config import AppConfig, resolve_target
from biliyt.db import ArchiveDB, rebuild_target_from_disk
from biliyt.downloader import SyncEngine
from biliyt.state import StateStore


def test_inheritance_and_platform_defaults(tmp_path):
    cfg = AppConfig.model_validate({
        "platforms": {"youtube": {"archive": {"comments": {"enabled": True, "top_n": 12}}}},
        "targets": [
            {"id": "yt", "source": "@yt", "archive": {"comments": {"max_replies_per_thread": 7}}},
            {"id": "b", "source": "42"},
        ],
    })
    yt, b = [resolve_target(cfg, t, tmp_path).archive for t in cfg.targets]
    assert yt.comments.enabled and yt.comments.strategy == "top"
    assert (yt.comments.max_replies_per_thread, yt.comments.top_n) == (7, 12)
    assert not yt.community and not b.any_extended_enabled() and b.comments.strategy == "up_and_top"
    b.comments.download_images = True
    assert b.any_extended_enabled()


def test_no_config_handoff(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    generate(tmp_path / "downloads")
    runner = CliRunner()
    out = ["--state-dir", "fresh"]
    result = runner.invoke(app, ["db", "rebuild", "--downloads", "downloads", *out])
    assert result.exit_code == 0, (result.output, result.exception)
    assert not (tmp_path / "config.yaml").exists() and not (tmp_path / "state").exists()
    assert runner.invoke(app, ["db", "stats", *out]).exit_code == 0
    for kind, term in (("community", "社区检索样本"), ("audio", "音乐检索样本"),
                       ("youtube_comment", "热门评论样本")):
        hit = runner.invoke(app, ["search", term, "-k", kind, *out])
        assert hit.exit_code == 0 and term in hit.output, (hit.output, hit.exception)
    with ArchiveDB(tmp_path / "fresh/biliyt.db") as db:
        assert db.stats()["counts"]["comment_images"] == db.stats()["counts"]["card_images"] == 1
    (tmp_path / "downloads/youtube/yt_test/comments/DemoVideo01.json").write_bytes(b"{")
    assert runner.invoke(app, ["db", "rebuild", "--downloads", "downloads", *out]).exit_code == 2


@pytest.mark.parametrize("issue", ["duplicate", "nested", "empty", "unknown"])
def test_discovery_rejects_ambiguous_inputs(tmp_path, issue):
    tree = tmp_path / "downloads"
    tree.mkdir()
    if issue != "empty":
        (tree / "youtube/demo").mkdir(parents=True)
    if issue == "duplicate":
        (tree / "bilibili/demo").mkdir(parents=True)
    out = tree / "index" if issue == "nested" else tmp_path / "state"
    args = ["db", "rebuild", "--downloads", str(tree), "--state-dir", str(out)]
    if issue == "unknown":
        args.extend(["-t", "missing"])
    assert CliRunner().invoke(app, args).exit_code == 1 and not out.exists()


@pytest.mark.parametrize(("source", "key"), [("@yt", "music"), ("42", "community"), ("@yt", "card_images")])
def test_platform_specific(source, key):
    with pytest.raises(ValueError):
        AppConfig.model_validate({"targets": [{"id": "t", "source": source, "archive": {key: True}}]})


def test_filtered_retries_and_circuit(tmp_path, monkeypatch):
    cfg = AppConfig.model_validate({"targets": [{"id": "t", "source": "@yt"}]})
    t = resolve_target(cfg, cfg.targets[0], tmp_path)
    engine = SyncEngine(StateStore(t.state_dir), sleeper=lambda _: None)
    for item in ("video", "youtube_comment", "youtube_community"):
        engine.state.record_failure(target_id=t.id, platform="youtube", url=item, item_type=item, error="offline")
    calls = []

    def retry(_, target, record):
        calls.append(record.item_type)
        return "failed", "circuit:rate_limited"

    monkeypatch.setattr(youtube, "retry_youtube", retry)
    assert engine.retry_failed({"t": t}, only={"comments"}, dry_run=True)[0].discovered == 1
    assert not calls
    result, = engine.retry_failed({"t": t}, only={"comments", "community"})
    assert len(calls) == result.failed == 1 and calls[0] != "video"
    assert len(engine.state.load_failed()) == 3


def test_cli_dry_run(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("targets:\n  - {id: yt, source: '@yt', enabled: true}\n", encoding="utf-8")
    calls = []

    def retry(self, targets, **kw):
        calls.append((kw["only"], kw["dry_run"]))
        return []

    monkeypatch.setattr(SyncEngine, "retry_failed", retry)
    only = "music,comment_images,card_images,comments,community"
    run = CliRunner().invoke(app, ["sync", "-c", str(config), "--only", only, "--retry-failed", "--dry-run"])
    assert run.exit_code == 0, (run.output, run.exception)
    assert calls == [(set(only.split(",")), True)]


def test_module_only_does_not_probe_video(tmp_path, monkeypatch):
    cfg = AppConfig.model_validate({"targets": [{"id": "t", "source": "@yt"}]})
    t = resolve_target(cfg, cfg.targets[0], tmp_path)
    engine = SyncEngine(StateStore(t.state_dir))
    monkeypatch.setattr(engine, "probe_target", lambda *a, **kw: pytest.fail("unwanted video probe"))
    calls = []

    def record(engine, target, **kw):
        calls.append(kw["only"])
        return {}

    monkeypatch.setattr(youtube, "sync_youtube", record)
    engine.sync_target(t, only={"comments", "community"}, dry_run=True)
    assert calls == [{"comments", "community"}]


def test_video_audio_and_repeat_rebuild(tmp_path):
    cfg = AppConfig.model_validate({"targets": [{"id": "t", "source": "42"}]})
    t = resolve_target(cfg, cfg.targets[0], tmp_path)
    root = t.download_dir
    root.mkdir(parents=True)
    for num in (1, 2):
        stem = f"BV17x411w7KC_p{num}"
        (root / f"{stem}.info.json").write_text('{"id":"' + stem + '"}', encoding="utf-8")
        (root / f"{stem}.m4a").write_bytes(b"a" if num == 1 else b"")
        (root / f"{stem}.zh.srt").write_text("独立字幕", encoding="utf-8")
    with ArchiveDB(tmp_path / "db") as db:
        db._conn.execute("PRAGMA cache_size=-2048")
        for _ in range(2):
            errors = []
            counts = rebuild_target_from_disk(db, t, errors=errors)
            assert not errors and counts["videos"] == 2 and counts["subtitles"] == 2
            assert db._conn.execute("PRAGMA cache_size").fetchone()[0] == -2048
            assert len(db.search("独立字幕", kinds={"subtitle"})) == 2
            assert [r[0] for r in db._conn.execute("select audio_relpath from videos order by video_id")] == [
                "BV17x411w7KC_p1.m4a", None,
            ]


def asset_client(status, headers, *chunks):
    @contextmanager
    def stream(method, url, **kwargs):
        assert method == "GET" and url.startswith("https://i0.hdslb.com/")
        assert kwargs["allow_redirects"] is False and "Cookie" not in kwargs["headers"]
        yield SimpleNamespace(status_code=status, headers=headers, iter_content=lambda: iter(chunks))
    return BilibiliWebClient(session=SimpleNamespace(stream=stream), sleeper=lambda _: None, cookies={"demo": "test"})


def test_cdn_limits_and_redirect():
    url = "http://i0.hdslb.com/demo"
    assert asset_client(200, {"content-length": "3"}, b"a", b"bc").download_image(url) == b"abc"
    for client in [
        asset_client(302, {"location": "https://i0.hdslb.com.example.org/"}),
        asset_client(200, {"content-length": "2"}, b"x"),
        asset_client(200, {}, b"ab", b"c"),
    ]:
        with pytest.raises(ValueError):
            client.download_asset(url, referer="", max_bytes=2)
    client = asset_client(403, {})
    with pytest.raises(BilibiliApiError):
        client.download_image(url)
    assert client.circuit_open
