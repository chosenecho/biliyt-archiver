from __future__ import annotations

import json
from pathlib import Path

import pytest

from biliyt.artifacts import Artifact, ArtifactManifest, ArtifactStore
from biliyt.config import AppConfig, TargetConfig, resolve_target
from biliyt.db import ArchiveDB, RebuildError, rebuild_database, rebuild_target_from_disk


def saved_video(tmp_path: Path):
    target = resolve_target(AppConfig(), TargetConfig(id="demo", source="https://www.youtube.com/@demo"), tmp_path)
    store = ArtifactStore(target.download_dir, target.id)
    files = {
        "metadata/entry.info.json": json.dumps({"id": "entry", "title": "Portable archive"}),
        "media/final.mkv": "media fixture",
        "captions/english.srt": "1\n00:00:00,000 --> 00:00:01,000\nEnglish transcript\n",
        "captions/chinese.srt": "1\n00:00:00,000 --> 00:00:01,000\n归档等价验证\n",
        "images/cover.avif": "thumbnail fixture",
    }
    for relative, text in files.items():
        path = store.resolve(relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    manifest = ArtifactManifest(
        target.id, "video", "entry", artifacts=[
            Artifact("metadata", "complete", "metadata/entry.info.json"),
            Artifact("media", "complete", "media/final.mkv"),
            Artifact("subtitle", "complete", "captions/english.srt", language="en"),
            Artifact("subtitle", "complete", "captions/chinese.srt", language="zh-Hans"),
            Artifact("thumbnail", "complete", "images/cover.avif"),
        ], context={"metadata_path": "metadata/entry.info.json"},
    )
    store.save(manifest)
    return target, store, manifest


def video_fields(db: ArchiveDB):
    return tuple(db._conn.execute(
        "SELECT video_id, video_relpath, info_json_relpath, subtitle_relpath, thumbnail_relpath, subtitle_text FROM videos"
    ).fetchone())


def test_rebuild_uses_manifest_paths_and_deterministic_subtitle(tmp_path: Path) -> None:
    target, _, _ = saved_video(tmp_path)
    db_path = target.state_dir / "biliyt.db"
    for reset in (False, True, True):
        rebuild_database(db_path, [target], reset=reset)
        with ArchiveDB(db_path) as db:
            assert video_fields(db) == (
                "entry", "media/final.mkv", "metadata/entry.info.json", "captions/chinese.srt",
                "images/cover.avif", "归档等价验证",
            )
            assert len(db.search("归档等价")) == 1
            assert db.stats()["counts"]["videos"] == 1


def test_manifest_disabled_index_needs_no_metadata(tmp_path: Path) -> None:
    target, store, manifest = saved_video(tmp_path)
    manifest.item_id = "without-metadata"
    manifest.context.clear()
    manifest.artifacts = [Artifact("media", "complete", "media/final.mkv"), Artifact("metadata", "disabled")]
    manifest.index_status = "disabled"
    store.save(manifest)
    rebuild_database(target.state_dir / "biliyt.db", [target], reset=True)


def test_missing_attachments_clear_stale_paths_and_subtitle_search(tmp_path: Path) -> None:
    target, store, manifest = saved_video(tmp_path)
    db_path = target.state_dir / "biliyt.db"
    rebuild_database(db_path, [target])
    for artifact in manifest.artifacts:
        if artifact.kind in {"subtitle", "media", "thumbnail"}:
            artifact.status = "disabled"
    store.save(manifest)
    # Same-stem distractors must not override explicit disabled manifest entries.
    store.resolve("metadata/entry.mp4").write_text("distractor", encoding="utf-8")
    rebuild_database(db_path, [target])
    with ArchiveDB(db_path) as db:
        assert video_fields(db) == ("entry", None, "metadata/entry.info.json", None, None, "")
        assert not db.search("归档等价")


@pytest.mark.parametrize("change", ["version", "identity", "target", "traversal", "corrupt"])
def test_invalid_manifest_blocks_reset_and_retains_original(tmp_path: Path, change: str) -> None:
    target, store, manifest = saved_video(tmp_path)
    db_path = target.state_dir / "biliyt.db"
    rebuild_database(db_path, [target])
    path = store.path_for("video", "entry")
    data = json.loads(path.read_text(encoding="utf-8"))
    if change == "version":
        data["schema_version"] = 2
    elif change == "identity":
        store.resolve("metadata/entry.info.json").write_text(json.dumps({"id": "different"}), encoding="utf-8")
    elif change == "target":
        data["target_id"] = "other"
    elif change == "traversal":
        data["artifacts"][1]["path"] = "../outside.mkv"
    path.write_text("{broken" if change == "corrupt" else json.dumps(data), encoding="utf-8")
    with pytest.raises(RebuildError):
        rebuild_database(db_path, [target], reset=True)
    with ArchiveDB(db_path) as db:
        assert video_fields(db)[0:2] == ("entry", "media/final.mkv")


def test_restored_media_is_reconciled_without_download(tmp_path: Path) -> None:
    target, store, _ = saved_video(tmp_path)
    media = store.resolve("media/final.mkv")
    original = media.read_bytes()
    media.unlink()
    missing = store.load("video", "entry")
    assert missing is not None
    assert next(a.status for a in missing.artifacts if a.kind == "media") == "pending"
    store.save(missing)
    media.write_bytes(original)
    restored = store.load("video", "entry")
    assert restored is not None
    assert next(a.status for a in restored.artifacts if a.kind == "media") == "complete"


@pytest.mark.parametrize("kind,metadata,bundle,expected_type,expected_oid", [
    ("video", {"id": "BV17x411w7KC", "title": "Legacy"}, {}, 1, "170001"),
    ("dynamic", {"id_str": "dynamic-id", "basic": {"comment_id_str": "2002", "comment_type": 11}}, {}, 11, "2002"),
    ("article", {"cv_id": 987, "meta": {"title": "Legacy"}}, {}, 12, "987"),
])
def test_legacy_comment_carriers_and_row_counts(tmp_path: Path, kind, metadata, bundle, expected_type, expected_oid) -> None:
    target = resolve_target(AppConfig(), TargetConfig(id="demo", source="23191782"), tmp_path)
    relative = {"video": "legacy.info.json", "dynamic": "dynamics/item/dynamic.json", "article": "articles/item/article.json"}[kind]
    info = target.download_dir / relative
    info.parent.mkdir(parents=True, exist_ok=True)
    info.write_text(json.dumps(metadata), encoding="utf-8")
    comments = info.with_name("legacy.comments.json" if kind == "video" else "comments.json")
    bundle["top"] = [{"rpid": value, "content": {"message": f"legacy comment {value}"}} for value in (11, 12)]
    comments.write_text(json.dumps(bundle), encoding="utf-8")
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        counts = rebuild_target_from_disk(db, target)
        assert counts["comments"] == 2
        assert db.stats()["counts"]["comments"] == 2
        hit = db.search("legacy comment")[0]
        assert hit.kind == "comment"
        rows = db._conn.execute("SELECT DISTINCT carrier_kind, oid, rtype FROM comments").fetchall()
        assert [tuple(row) for row in rows] == [(kind, expected_oid, expected_type)]


def test_profile_manifest_missing_assets_clear_stale_paths(tmp_path: Path) -> None:
    target, store, _ = saved_video(tmp_path)
    from biliyt.indexing import index_saved_item

    metadata = store.resolve("profile/snapshots/snapshot.json")
    metadata.parent.mkdir(parents=True, exist_ok=True)
    metadata.write_text(json.dumps({"uid": "7", "snapshot_id": "snapshot", "fetched_at": "2026-01-01T00:00:00Z",
                                    "user_info": {"name": "Creator", "face": "https://example.test/avatar.jpg"},
                                    "avatar_relpath": "images/cover.avif"}), encoding="utf-8")
    item = ArtifactManifest(target.id, "profile", "snapshot", artifacts=[
        Artifact("metadata", "complete", "profile/snapshots/snapshot.json"),
        Artifact("image", "complete", "images/cover.avif", "https://example.test/avatar.jpg"),
    ], context={"metadata_path": "profile/snapshots/snapshot.json"})
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        index_saved_item(db, target, item)
        assert db._conn.execute("SELECT avatar_relpath FROM profiles").fetchone()[0] == "images/cover.avif"
        item.artifacts[1].status = "pending"
        index_saved_item(db, target, item)
        assert db._conn.execute("SELECT avatar_relpath FROM profiles").fetchone()[0] is None
        assert db.stats()["counts"]["profile_snapshots"] == 1


def test_parent_manifest_does_not_hide_legacy_comments(tmp_path: Path) -> None:
    target, store, _ = saved_video(tmp_path)
    comments = store.resolve("metadata/entry.comments.json")
    comments.write_text(json.dumps({"oid": "123", "type": 1, "top": [
        {"rpid": 11, "content": {"message": "Mixed history comment"}},
    ]}), encoding="utf-8")
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        errors = []
        counts = rebuild_target_from_disk(db, target, errors=errors)
        assert not errors
        assert counts["videos"] == 1
        assert counts["comments"] == 1
        assert len(db.search("Mixed history")) == 1


def test_archive_root_can_move_before_rebuild(tmp_path: Path) -> None:
    import shutil
    from dataclasses import replace

    target, _, _ = saved_video(tmp_path)
    moved = tmp_path / "moved-archive"
    shutil.copytree(target.download_dir, moved)
    relocated = replace(target, download_dir=moved)
    with ArchiveDB(tmp_path / "relocated.db") as db:
        errors = []
        rebuild_target_from_disk(db, relocated, errors=errors)
        assert not errors
        assert video_fields(db)[1:5] == ("media/final.mkv", "metadata/entry.info.json",
                                        "captions/chinese.srt", "images/cover.avif")


@pytest.mark.parametrize("prebuilt", [False, True])
def test_legacy_index_repair_preserves_discovered_attachments(tmp_path: Path, prebuilt: bool) -> None:
    from biliyt.recovery import build_repair_plan, execute_repair_plan
    from biliyt.state import StateStore

    target = resolve_target(AppConfig(), TargetConfig(id="demo", source="@demo"), tmp_path)
    root = target.download_dir
    root.mkdir(parents=True)
    (root / "entry.info.json").write_text(json.dumps({"id": "entry", "title": "Legacy"}), encoding="utf-8")
    (root / "entry.mp4").write_bytes(b"media")
    (root / "entry.en.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nUnique legacy transcript\n", encoding="utf-8",
    )
    (root / "entry.jpg").write_bytes(b"cover")
    state = StateStore(target.state_dir)
    store = ArtifactStore(root, target.id)
    db_path = target.state_dir / "biliyt.db"
    expected = ("entry", "entry.mp4", "entry.info.json", "entry.en.srt", "entry.jpg", "Unique legacy transcript")
    if prebuilt:
        rebuild_database(db_path, [target])
    plan = build_repair_plan(target, state, only="index")
    assert not store.directory.exists()  # Preview stays read-only.
    result = execute_repair_plan(plan, target, state)
    assert result.exit_code == 0
    with ArchiveDB(db_path) as db:
        assert video_fields(db) == expected
        assert len(db.search("Unique legacy transcript")) == 1
    manifest = store.load("video", "entry")
    assert manifest is not None
    assert {a.kind for a in manifest.artifacts if a.status == "complete"} == {
        "metadata", "media", "subtitle", "thumbnail",
    }
    assert not build_repair_plan(target, state, only="index").jobs
    for reset in (False, True, True):
        rebuild_database(db_path, [target], reset=reset)
        with ArchiveDB(db_path) as db:
            assert video_fields(db) == expected
            assert len(db.search("Unique legacy transcript")) == 1


@pytest.mark.parametrize("status", ["disabled", "unavailable", "failed", "pending", "unknown"])
def test_markdown_index_respects_manifest_attachment_status(tmp_path: Path, status: str) -> None:
    from biliyt.recovery import build_repair_plan, execute_repair_plan
    from biliyt.state import StateStore

    target = resolve_target(AppConfig(), TargetConfig(id="demo", source="23191782"), tmp_path)
    store = ArtifactStore(target.download_dir, target.id)
    folder = store.root / "articles" / "item"
    folder.mkdir(parents=True)
    (folder / "article.json").write_text(json.dumps({
        "cv_id": "123", "meta": {"title": "Current title", "summary": "Current summary"},
    }), encoding="utf-8")
    (folder / "article.md").write_text("Obsolete manuscript text", encoding="utf-8")
    manifest = ArtifactManifest(target.id, "article", "cv123", artifacts=[
        Artifact("metadata", "complete", "articles/item/article.json"),
        Artifact("markdown", "complete", "articles/item/article.md"),
    ], context={"metadata_path": "articles/item/article.json", "markdown_path": "articles/item/article.md"})
    store.save(manifest)
    db_path = target.state_dir / "biliyt.db"
    rebuild_database(db_path, [target])
    with ArchiveDB(db_path) as db:
        assert len(db.search("Obsolete manuscript")) == 1
    manifest.artifacts[1].status = status
    store.save(manifest)
    state = StateStore(target.state_dir)
    assert execute_repair_plan(build_repair_plan(target, state, only="index"), target, state).exit_code == 0
    with ArchiveDB(db_path) as db:
        assert not db.search("Obsolete manuscript")
    for reset in (False, True):
        rebuild_database(db_path, [target], reset=reset)
        with ArchiveDB(db_path) as db:
            assert not db.search("Obsolete manuscript")
            row = db._conn.execute("SELECT markdown_content, text_content FROM articles").fetchone()
            assert tuple(row) == ("", "Current summary")


def test_legacy_favorites_without_manifests_are_preserved(tmp_path: Path) -> None:
    target = resolve_target(AppConfig(), TargetConfig(id="demo", source="23191782"), tmp_path)
    folder = target.download_dir / "favorites" / "fav_77_Legacy.json"
    folder.parent.mkdir(parents=True)
    folder.write_text(json.dumps({"folder": {"id": 77, "title": "Legacy favorite"}, "medias": []}), encoding="utf-8")
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        assert rebuild_target_from_disk(db, target)["favorites"] == 1
        assert db.stats()["counts"]["favorites"] == 1
