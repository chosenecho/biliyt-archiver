from __future__ import annotations

import hashlib
import io
import json
import shutil
import subprocess
import wave
from contextlib import nullcontext

import pytest
from PIL import Image

from biliyt.bilibili import music
from biliyt.bilibili.archiver import BilibiliArchiver, ExtendedModuleStats
from biliyt.bilibili.client import BilibiliRiskControlError
from biliyt.config import AppConfig, TargetConfig, resolve_target
from biliyt.db import ArchiveDB
from biliyt.platform import Platform
from biliyt.state import StateStore

CDN = "https://test.hdslb.com/"
PROBE = {"format": {"duration": "3", "bit_rate": "123456"}, "streams": [{"codec_type": "audio"}]}


class Client:
    def __init__(self):
        self.pages = [[42]]
        self.assets = []
        self.requests = []
        self.comments = []
        self.detail = {"uid": 7, "title": "demo", "duration": 3, "cover": CDN + "cover.jpg",
                       "lyric": CDN + "lyrics", "extra": {"unknown": True}}
        image = io.BytesIO()
        Image.new("RGB", (2, 2)).save(image, format="PNG")
        self.data = {"sound": b"audio", "cover.jpg": image.getvalue(), "lyrics": b"[00:01]song"}
        self.high = ["sound"]

    def get_json(self, url, *, params, referer):
        self.requests.append((url, params))
        if url.endswith("/song/upper"):
            assert params["uid"] == 7
            pn = params["pn"]
            return {"pageCount": len(self.pages), "curPage": pn, "totalSize": len(set(sum(self.pages, []))),
                    "data": [{"id": i} for i in self.pages[pn - 1]]}
        assert referer.endswith(f"au{params['sid']}")
        if url.endswith("/song/info"):
            return {"id": params["sid"], **self.detail}
        assert url.endswith("/url")
        return {"size": 5, "cdns": [CDN + name for name in (self.high if "quality" in params else ["sound"])]}

    def download_asset(self, url, *, referer, max_bytes):
        assert referer.startswith("https://www.bilibili.com/audio/au")
        if not url.startswith(CDN):
            raise ValueError("invalid asset host")
        name = url.removeprefix(CDN)
        self.assets.append((name, max_bytes))
        data = self.data[name]
        if isinstance(data, Exception):
            raise data
        return data, "application/octet-stream"

    def get_replies_main_page(self, *, oid, rtype, **kwargs):
        self.comments.append((rtype, oid))
        return {"cursor": {"is_end": True, "all_count": 0}, "replies": []}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    target_cfg = TargetConfig(id="test", name="test", platform=Platform.BILIBILI,
                              source="https://space.bilibili.com/7")
    target = resolve_target(AppConfig(targets=[target_cfg]), target_cfg, tmp_path)
    target.archive.music = True
    target.archive.comments.targets = ["music"]
    client = Client()
    archiver = BilibiliArchiver(StateStore(target.state_dir), client_factory=lambda _: nullcontext(client))

    def probe(path, duration):
        assert path.read_bytes() in (b"audio", b"other") and duration == 3
        return "m4a", PROBE

    monkeypatch.setattr(music, "_probe", probe)
    return target, client, archiver, target.download_dir / "audio"


def dynamic(target, oid="42"):
    path = target.download_dir / "dynamics" / "post" / "dynamic.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"id_str": "93", "basic": {"comment_id_str": oid, "comment_type": 14}}))
    return path


def test_registry_pagination_incremental_and_backfill(setup):
    target, client, archiver, root = setup
    client.pages = [[42], [42, 43]]
    assert archiver.sync_all(target, dry_run=True)["music"].discovered == 2
    assert not root.exists() and not client.assets
    assert archiver.sync_all(target, limit_override=1)["music"].saved == 1
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        assert db.search("song", kinds={"audio"})
    dynamic(target)
    result = archiver.sync_all(target)["music"]
    assert result.saved == 2 and not result.failed
    registry = json.loads((root / "registry.json").read_bytes())
    assert registry["total"] == 2
    one, two = registry["items"]
    assert one["dynamic"] == "93" and two["dynamic"] is None
    assert one["id"] == "au42" and one["owner"] == 7 and one["comment_key"] == "14:42"
    assert one["probe"] == PROBE
    assert set(one["files"]) == {"au42/au42.json", "au42/au42.m4a", "au42/cover.png", "au42/lyrics.lrc"}
    assert json.loads((root / "au42/au42.json").read_bytes()) == {"id": 42, **client.detail}
    for key, fingerprint in one["files"].items():
        data = (root / key).read_bytes()
        assert fingerprint == {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    assert client.assets == [("sound", 256 << 20), ("cover.jpg", 30 << 20), ("lyrics", 1 << 20)] * 2
    client.assets.clear()
    assert archiver.sync_all(target, full=True)["music"].already_archived == 2
    assert not client.assets
    (root / "au42/cover.png").unlink()
    assert archiver.sync_all(target)["music"].saved == 1
    assert client.assets == [("cover.jpg", 30 << 20)] and (root / "au42/cover.png").exists()


def test_retry_partial_and_cdn_fallback(setup):
    target, client, archiver, root = setup
    client.high = ["bad", "short"]
    client.data["short"] = b"no"
    image = client.data.pop("cover.jpg")
    assert archiver.sync_all(target)["music"].failed == 1
    assert (root / "au42/au42.m4a").exists() and not (root / "registry.json").exists()
    assert not archiver.state.read_namespace_archive(target.id, "music")
    record, = archiver.state.load_failed()
    assert record.item_type == "music" and record.video_id == "au42"
    client.data["cover.jpg"] = image
    client.requests.clear()
    client.assets.clear()
    assert archiver.retry_failed_item(target, record) == ("downloaded", "")
    assert not client.requests and not archiver.state.load_failed()
    assert [name for name, _ in client.assets] == ["cover.jpg", "lyrics"]


def test_circuit_stops_remaining_modules(setup):
    target, client, archiver, root = setup
    client.data["sound"] = BilibiliRiskControlError("stop")
    results = archiver.sync_all(target, only={"music", "comments"})
    assert list(results) == ["music", "circuit_breaker"]
    assert len(client.assets) == 1 and not (root / "registry.json").exists()


@pytest.mark.parametrize("bad", [{"uid": 8}, {"id": 9}, {"duration": 0}, {"cover": "https://example.org/a"}])
def test_invalid_details_and_assets(setup, bad):
    target, client, archiver, root = setup
    client.detail.update(bad)
    assert archiver.sync_all(target)["music"].failed == 1
    assert not (root / "registry.json").exists()
    assert all(name == "sound" for name, _ in client.assets)


def test_incomplete_pages_and_preserve_registry(setup):
    target, client, archiver, root = setup
    client.pages = [[42], [42], [43]]
    result = archiver.sync_all(target)["music"]
    assert result.failed == result.saved == 1
    registry = root / "registry.json"
    old = registry.read_bytes()
    client.pages = [[]]
    assert not archiver.sync_all(target)["music"].failed
    assert registry.read_bytes() == old
    client.pages = [[42]]
    (root / "au42/au42.m4a").write_bytes(b"other")
    assert archiver.sync_all(target)["music"].failed
    assert registry.read_bytes() == old


def test_comments_only_no_assets_and_dynamic_reuse(setup):
    target, client, archiver, root = setup
    target.archive.card_images = True
    assert list(archiver.sync_all(target, only={"comments"})) == ["comments"]
    assert not client.assets and not root.exists()
    assert client.comments == [(14, "42")]
    path = target.download_dir / "comments/14-42.json"
    assert json.loads(path.read_bytes())["carrier_kind"] == "music"
    post = dynamic(target)
    target.archive.comments.targets = ["dynamics", "music"]
    result = archiver.sync_comments(target, client, 7, full=True, synced_feeds={"dynamics"})
    assert result.already_archived == 1 and result.discovered == 1
    assert client.comments == [(14, "42")] and not post.with_name("comments.json").exists()


@pytest.mark.parametrize(("parent", "kind"), [("dynamics", "card_images"), ("comments", "comment_images")])
def test_attachments_selection_and_retry(setup, monkeypatch, parent, kind):
    from biliyt.bilibili import attachments

    target, client, archiver, _ = setup
    target.archive.card_images = target.archive.comments.download_images = True
    calls = []

    def attach(owner, t, c, name, **options):
        assert (owner, t, c) == (archiver, target, client)
        calls.append((name, options))
        return ExtendedModuleStats(saved=1)

    def sync(*args, **kwargs):
        calls.append((parent, kwargs))
        return ExtendedModuleStats()

    monkeypatch.setattr(attachments, "sync_attachments", attach)
    monkeypatch.setattr(archiver, "sync_" + parent, sync)
    archiver.sync_all(target, only={parent}, limit_override=2, full=True, dry_run=True)
    assert [k for k, _ in calls] == [parent, kind]
    assert calls[1][1] == {"full": True, "limit_override": 2, "dry_run": True}
    calls.clear()
    archiver.sync_all(target, only={kind})
    assert [k for k, _ in calls] == [kind]
    record = archiver.state.record_failure(target_id=target.id, platform="bilibili", url=CDN, error="x", item_type=kind)
    assert archiver.retry_failed_item(target, record) == ("downloaded", "")
    assert calls[-1] == (kind, {"record": record})


@pytest.mark.skipif(not shutil.which("ffprobe") or not shutil.which("ffmpeg"), reason="requires FFmpeg")
def test_real_probe_offline(tmp_path):
    wav = tmp_path / "tone.wav"
    with wave.open(str(wav), "wb") as f:
        f.setparams((1, 2, 8000, 0, "NONE", ""))
        f.writeframes(bytes(3 * 8000 * 2))
    out = tmp_path / "audio.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(wav), "-c:a", "aac", str(out)], check=True)
    ext, probe = music._probe(out, 3)
    assert ext == "m4a" and probe["streams"][0]["codec_name"] == "aac"
    with pytest.raises(ValueError):
        music._probe(out, 12)


def test_repair_refuses_changed_audio(setup):
    target, client, archiver, root = setup
    assert archiver.sync_all(target)["music"].saved == 1
    old = (root / "registry.json").read_bytes()
    path = root / "au42/au42.m4a"
    path.unlink()
    client.data["sound"] = b"other"
    assert archiver.sync_all(target)["music"].failed == 1
    assert not path.exists() and (root / "registry.json").read_bytes() == old
    client.data["sound"] = b"audio"
    assert archiver.sync_all(target)["music"].saved == 1
    assert not archiver.state.load_failed()


def test_only_direct_dynamic_evidence(setup):
    target, client, archiver, root = setup
    path = dynamic(target)
    direct = {"module_dynamic": {"major": {"music": {"id": 42}}}}
    path.write_text(json.dumps({"id_str": "93", "orig": {"modules": direct}}))
    archiver.sync_all(target)
    assert json.loads((root / "registry.json").read_bytes())["items"][0]["dynamic"] is None
    path.write_text(json.dumps({"id_str": "93", "modules": direct}))
    archiver.sync_all(target)
    assert json.loads((root / "registry.json").read_bytes())["items"][0]["dynamic"] == "93"


def test_reuse_dynamic_sidecar_for_music_only(setup):
    target, client, archiver, root = setup
    post = dynamic(target)
    target.archive.comments.targets = ["dynamics"]
    assert archiver.sync_comments(target, client, 7, synced_feeds={"dynamics"}).saved == 1
    target.archive.comments.targets = ["music"]
    assert archiver.sync_all(target, only={"comments"}, full=True)["comments"].already_archived == 1
    assert post.with_name("comments.json").exists() and not (target.download_dir / "comments").exists()
    assert client.comments == [(14, "42")]


def test_missing_optional_assets_and_no_dynamic(setup):
    target, client, archiver, root = setup
    client.detail.update(cover=None, lyric=None)
    assert archiver.sync_all(target)["music"].saved == 1
    assert client.assets == [("sound", 256 << 20)]
    entry, = json.loads((root / "registry.json").read_bytes())["items"]
    assert entry["dynamic"] is None and len(entry["files"]) == 2
