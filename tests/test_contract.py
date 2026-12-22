"""Pin upstream writer shapes and test the offline handoff without a downstream checkout."""
import json
import re
from pathlib import Path
from shutil import copytree

import pytest
from contract import generate, targets, verify

from biliyt.db import ArchiveDB, rebuild_target_from_disk
from biliyt.downloader import SyncEngine
from biliyt.state import StateStore


@pytest.fixture
def sample(tmp_path):
    root = tmp_path / "original"
    generate(root)
    return root


def test_archive_contract(sample):
    root = sample / "bilibili/bili_test"
    profile = json.loads((root / "profile/profile.json").read_bytes())
    assert profile.keys() == {
        "uid", "fetched_at", "user_info", "relation_stat", "upstat", "collections", "avatar_relpath", "banner_relpath",
    }
    assert profile["collections"] == json.loads((root / "profile/collections.json").read_bytes())
    assert all((root / profile[key]).is_file() for key in ("avatar_relpath", "banner_relpath"))

    article = json.loads(next(root.glob("articles/*/article.json")).read_bytes())
    assert article.keys() == {"cv_id", "opus_id", "fetched_at", "meta", "view", "opus_detail", "html_text"}
    assert article["view"]["content"] == article["html_text"]
    assert article["view"]["extension"]["id"] == "9007199254740993"
    assert article["meta"]["stats"]["view"] == 1000
    assert next(root.glob("articles/*/images/*")).is_file()
    assert next(root.glob("dynamics/*/images/*")).is_file()
    favorite = next(root.glob("favorites/fav_777_*.json"))
    assert json.loads(favorite.read_bytes()).keys() == {"fetched_at", "folder", "medias"}
    assert favorite.with_suffix(".md").is_file() and (root / "favorites/index.md").is_file()

    bundles = [*root.rglob("*comments.json"), root / "comments/1-170002.json"]
    assert len(bundles) == 7  # Two video parts share one thread.
    for path in bundles:
        data = json.loads(path.read_bytes())
        assert data.keys() == {
            "oid", "type", "carrier_kind", "carrier_title", "source_url", "up_uid", "fetched_at",
            "total_count", "strategy", "pinned", "top", "up_replied",
        }
        assert data["strategy"].keys() == {
            "top_n", "include_pinned", "include_up_replies", "max_sub_replies_per_root",
        }
        assert isinstance(data["oid"], str) and isinstance(data["type"], int)
        assert data["pinned"][0]["like"] == 88
        assert data["top"][0] == data["up_replied"][0]
        assert data["top"][0]["replies"][0]["rpid"] == 201
        assert path.with_suffix(".md").is_file()


def test_file_only_round_trip(sample, tmp_path):
    restored = copytree(sample, tmp_path / "restored")
    assert {p.name for p in sample.iterdir()} == {"bilibili", "youtube"}
    count = sum(p.is_file() for p in sample.rglob("*"))
    assert verify(sample, restored) == count
    assert verify(sample, restored) == count
    with pytest.raises(FileExistsError):
        generate(sample)


def test_legacy_metadata_retry_restores_matching_part_without_writing(sample, tmp_path):
    bili, _ = targets(sample, tmp_path)
    vid = "BV17x411w7KC_p1"
    info = bili.download_dir / "videos" / f"分集 [{vid}].info.json"
    info.write_text(json.dumps({"display_id": vid, "title": "LegacyTitle"}), encoding="utf-8")
    original = info.read_bytes(), info.stat().st_mtime_ns
    bili.media.write_video = bili.media.write_audio = bili.media.write_thumbnail = False
    bili.media.write_danmaku = bili.media.write_subtitles = False
    bili.media.write_info_json = True
    state = StateStore(bili.state_dir)
    state.record_failure(target_id=bili.id, platform="bilibili", video_id=vid,
                         url="https://www.bilibili.com/video/BV17x411w7KC?p=1", error="interrupted")
    engine = SyncEngine(state, ydl_factory=lambda _: pytest.fail("unexpected download"))
    result, = engine.retry_failed({bili.id: bili})
    assert not result.failed and not state.load_failed()
    assert state.read_archive_video_ids(bili.id) == {vid}
    with ArchiveDB(bili.state_dir / "biliyt.db") as db:
        assert db.search("LegacyTitle")
    assert (info.read_bytes(), info.stat().st_mtime_ns) == original


@pytest.mark.parametrize("mixed", [False, True])
def test_retry_restores_sidecars_without_rewriting_originals(sample, tmp_path, mixed):
    bili, _ = targets(sample, tmp_path)
    vid = "BV17x411w7KC_p1"
    stem = bili.download_dir / "videos" / f"分集 [{vid}]"
    if mixed:
        Path(f"{stem}.danmaku.xml").write_bytes(b"<i/>")
    originals = {p: p.read_bytes() for p in stem.parent.iterdir()}
    bili.media.write_video = bili.media.write_audio = bili.media.write_thumbnail = False
    bili.media.write_info_json = bili.media.write_danmaku = mixed
    bili.media.write_subtitles = True
    bili.media.subtitle_langs = ["zh", "en"]
    state = StateStore(bili.state_dir)
    state.record_failure(target_id=bili.id, platform="bilibili", video_id=vid,
                         url="https://www.bilibili.com/video/BV17x411w7KC?p=1", error="Invalid data found")
    engine = SyncEngine(state, ydl_factory=lambda _: pytest.fail("unexpected download"))
    result, = engine.retry_failed({bili.id: bili})
    assert not result.failed and not state.load_failed()
    assert state.read_archive_video_ids(bili.id) == {vid}
    with ArchiveDB(bili.state_dir / "biliyt.db") as db:
        for query, suffix in (("字幕检索样本", ".zh.srt"), ("Multilingual", ".en.vtt")):
            assert [h.local_path for h in db.search(query)] == [f"videos/{stem.name}{suffix}"]
    assert {p: p.read_bytes() for p in stem.parent.iterdir()} == originals

    # A later retry cannot use conflicting metadata as evidence of completion.
    stem_info = Path(f"{stem}.info.json")
    stem_info.write_bytes(b"{")
    fresh = StateStore(tmp_path / "fresh")
    fresh.record_failure(target_id=bili.id, platform="bilibili", video_id=vid,
                         url="https://www.bilibili.com/video/BV17x411w7KC?p=1", error="interrupted")
    result, = SyncEngine(fresh, ydl_factory=lambda _: pytest.fail("unexpected download")).retry_failed({bili.id: bili})
    assert result.failed == 1 and fresh.load_failed() and not fresh.read_archive_entries(bili.id)
    assert stem_info.read_bytes() == b"{"


@pytest.mark.parametrize("metadata", [
    b'{"id":"BVdemo","duration":{"seconds":12}}',
    b'{"id":"BV\xffdemo"}',
])
def test_invalid_video_field_preserves_independent_files(sample, tmp_path, metadata):
    bili, _ = targets(sample, tmp_path)
    root = bili.download_dir
    path = next(root.glob("videos/*_p1*.info.json"))
    path.write_bytes(metadata)
    originals = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    with ArchiveDB(tmp_path / "rebuild.db") as db:
        for _ in range(2):
            errors = []
            counts = rebuild_target_from_disk(db, bili, errors=errors)
            assert len(errors) == 1 and str(path) in errors[0]
            assert counts["videos"] == 1 and counts["subtitles"] == 2
            assert db.stats()["counts"]["comments"] == counts["comments"] == 28
            for query, suffix in (("字幕检索样本", ".zh.srt"), ("Multilingual", ".en.vtt")):
                hit, = db.search(query)
                assert hit.local_path == path.relative_to(root).as_posix().removesuffix(".info.json") + suffix
                assert hit.item_id == hit.local_path and not hit.source_url
            assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == originals


def test_lossy_restore_is_rejected(sample, tmp_path):
    restored = copytree(sample, tmp_path / "restored")
    root = restored / "bilibili/bili_test"
    (root / "独立封面.avif").unlink()
    (root / "独立弹幕.danmaku.xml").unlink()
    (root / "comments/1-170002.json").write_bytes(b"[]")
    profile = root / "profile/profile.json"
    data = json.loads(profile.read_bytes())
    del data["fetched_at"]
    profile.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError) as exc:
        verify(sample, restored)
    for name in ("独立封面.avif", "独立弹幕.danmaku.xml", "1-170002.json", "profile.json"):
        assert name in str(exc.value)


@pytest.mark.parametrize("damaged", [False, True])
def test_legacy_comment_bundle_without_carrier_fields(sample, tmp_path, damaged):
    # Historical sidecars rely on the adjacent post for carrier information.
    bili, _ = targets(sample, tmp_path)
    post = next(sample.rglob("article.json"))
    sidecar = post.with_name("comments.json")
    bundle = json.loads(sidecar.read_bytes())
    for key in ("carrier_kind", "carrier_title", "source_url", "up_uid"):
        del bundle[key]
    sidecar.write_text(json.dumps(bundle), encoding="utf-8")
    if damaged:
        post.write_bytes(b"{")
    original = post.read_bytes(), sidecar.read_bytes()
    with ArchiveDB(tmp_path / "legacy.db") as db:
        for _ in range(2):
            errors = []
            rebuild_target_from_disk(db, bili, errors=errors)
            if damaged:
                assert len(errors) == 1 and str(post) in errors[0]
            else:
                assert not errors
            assert (post.read_bytes(), sidecar.read_bytes()) == original
            hits = [hit for hit in db.search("UP主亲自回复") if hit.item_id == "article:987654:201"]
            assert [hit.local_path for hit in hits] == [sidecar.relative_to(bili.download_dir).as_posix()]
            assert db.stats()["counts"]["comments"] == 28


def test_contract_documents_observed_extensions_and_legacy_fields():
    contract = (Path(__file__).parents[1] / "DATA_CONTRACT.md").read_text(encoding="utf-8")
    assert ".mka" in contract
    for field in (
        "aspect_ratio",
        "available_at",
        "has_drm",
        "media_type",
        "playable_in_embed",
        "downloader_options",
        "_format_sort_fields",
    ):
        assert f"`{field}`" in contract

    legacy_rule = next(line for line in contract.splitlines() if "历史版本的评论包可能缺少" in line)
    for field in ("carrier_kind", "carrier_title", "source_url", "up_uid"):
        assert f"`{field}`" in legacy_rule
    assert "必须按可选字段读取" in legacy_rule
    assert "不应拒绝整个评论包" in legacy_rule


def test_documented_sqlite_columns(tmp_path):
    contract = (Path(__file__).parents[1] / "DATA_CONTRACT.md").read_text(encoding="utf-8")
    section = contract.split("## 11. ", 1)[1].split("## 12. ", 1)[0]
    documented = {}
    for table, body in re.findall(r"^### `(\w+)` [^\n]*\n(.*?)(?=^### |\Z)", section, re.M | re.S):
        documented[table] = re.findall(r"^\| `(\w+)` \| ([^|]+?) \|", body, re.M)

    def column(row):
        _, name, kind, required, default, primary = row
        label = kind or "FTS"
        if primary:
            label += " PK"
        elif not required:
            label += "?"
        if default is not None:
            label += f" = {default}"
        return name, label

    with ArchiveDB(tmp_path / "index.db") as db:
        names = [row[1] for row in db._conn.execute("PRAGMA table_list")
                 if row[2] in ("table", "virtual") and not row[1].startswith("sqlite_")]
        actual = {name: [column(row) for row in db._conn.execute(f'PRAGMA table_info("{name}")')] for name in names}
    assert documented == actual
