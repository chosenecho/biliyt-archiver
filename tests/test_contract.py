"""Pin upstream writer shapes and test the offline handoff without a downstream checkout."""
import json
import re
from dataclasses import replace
from pathlib import Path
from shutil import copytree

import pytest
from contract import SampleClient, generate, targets, verify

from biliyt.bilibili.archiver import BilibiliArchiver
from biliyt.bilibili.client import BilibiliApiError
from biliyt.db import ArchiveDB, extract_srt_plain_text, rebuild_target_from_disk
from biliyt.downloader import SyncEngine
from biliyt.outputs import LocalFiles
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


def test_relationships_are_in_original_files(sample):
    bili = sample / "bilibili/bili_test"
    yt = sample / "youtube/yt_test"
    song, = json.loads((bili / "audio/registry.json").read_bytes())["items"]
    dynamic = json.loads(next(bili.glob("dynamics/*/dynamic.json")).read_bytes())
    assert song["dynamic"] == dynamic["id_str"]
    assert song["comment_key"] == "14:42"
    thread = json.loads((bili / "comments/1-170002.json").read_bytes())
    for folder in ("comment_images", "card_images"):
        root = bili / folder
        refs, = json.loads((root / "links.json").read_bytes()).values()
        if folder == "comment_images":
            assert refs[0]["rpid"] == str(thread["pinned"][0]["rpid"])
        else:
            assert refs[0][0] == dynamic["id_str"]
        assert (root / json.loads((root / "images.jsonl").read_bytes())["path"]).is_file()
    post = json.loads((yt / "comments/DemoVideo01.json").read_bytes())
    assert post["comments"][1]["parent"] == post["comments"][0]["id"]
    assert json.loads((yt / "comments/status/DemoVideo01.json").read_bytes())["id"] == post["id"]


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
            assert counts["videos"] == 1 and counts["subtitles"] == 3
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
        "formats[].rows",
        "formats[].columns",
        "automatic_captions.<lang>[].impersonate",
        "major.live_rcmd.content",
        "additional.ugc",
        "content.pictures[]",
        "opus_detail.h5_content",
        "snapshot_id",
        "yt_only_backfill",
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


@pytest.mark.parametrize("field", ["html_text", "opus_detail", "view.content", "view.opus"])
def test_json_only_article_body(tmp_path, field):
    target, _ = targets(tmp_path, tmp_path)
    post = target.download_dir / "articles/legacy/article.json"
    post.parent.mkdir(parents=True)
    payload = {"cv_id": "7", "meta": {"id": 7, "summary": "SummaryOnly"}}
    value = "<p>FullBody</p>" if field in {"html_text", "view.content"} else {
        "content": {"paragraphs": [{"para_type": 1, "text": {
            "nodes": [{"node_type": 1, "word": {"words": "FullBody"}}],
        }}]},
    }
    if field.startswith("view."):
        payload["view"] = {field.split(".")[1]: value}
    else:
        payload[field] = value
    original = json.dumps(payload).encode()
    post.write_bytes(original)
    with ArchiveDB(tmp_path / "index.db") as db:
        assert rebuild_target_from_disk(db, target)["articles"] == 1
        assert db.search("FullBody")[0].item_id == "cv7"
        assert post.read_bytes() == original and not post.with_suffix(".md").exists()
        post.with_suffix(".md").write_text("EditedBody", encoding="utf-8")
        rebuild_target_from_disk(db, target)
        assert db.search("EditedBody") and not db.search("FullBody")


@pytest.mark.parametrize("response", [{"id_str": "99"}, {"type": "DYNAMIC_TYPE_WORD"}])
def test_retry_rejects_wrong_dynamic_before_writing(tmp_path, response):
    target, _ = targets(tmp_path / "downloads", tmp_path)
    state = StateStore(target.state_dir)

    class Client(SampleClient):
        def get_json(self, *args, **kwargs):
            return {"item": response}

    rec = state.record_failure(target_id=target.id, platform="bilibili", url="https://t.bilibili.com/42",
                               video_id="42", error="timeout", item_type="dynamic", extra={"dynamic_id": "42"})
    archiver = BilibiliArchiver(state, client_factory=lambda _: Client())
    assert archiver.retry_failed_item(target, rec)[0] == "failed"
    assert not target.download_dir.exists()
    assert not state.read_namespace_archive(target.id, "dynamics")
    assert state.load_failed()[0].attempts == 2


def test_subtitle_cues_keep_numeric_speech(tmp_path):
    vtt = tmp_path / "track.vtt"
    vtt.write_text(
        "\ufeffWEBVTT\nKind: captions\nLanguage: en\n\nNOTE internal\nprivate\n\n"
        "STYLE\n::cue {color:red}\n\nREGION\nid:r1\n\ncue-aa\n"
        "00:01.000 --> 00:02.000 align:start\n2026\n<b>Hello</b>\n\n"
        "2\n00:00:02.000 --> 00:00:03.000\n123\n", encoding="utf-8",
    )
    assert extract_srt_plain_text(vtt) == "2026\nHello\n123"
    srt = tmp_path / "track.srt"
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n2026\n\n2\n00:00:02,000 --> 00:00:03,000\n42\n")
    assert extract_srt_plain_text(srt) == "2026\n42"


@pytest.mark.parametrize("module", ["articles", "dynamics"])
def test_rebuild_ignores_incomplete_images(sample, tmp_path, module):
    target, _ = targets(sample, tmp_path)
    images = next((target.download_dir / module).glob("*/images"))
    originals = sorted(p.relative_to(target.download_dir).as_posix() for p in images.iterdir())
    for name in ("unfinished.jpg.tmp", "file.txt", "empty.jpg", "x.png.part"):
        (images / name).write_bytes(b"" if name == "empty.jpg" else b"x")
    with ArchiveDB(tmp_path / "index.db") as db:
        rebuild_target_from_disk(db, target)
        actual = [p for row in db._conn.execute(f"SELECT images_json FROM {module}") for p in json.loads(row[0])]
        assert sorted(actual) == originals


@pytest.mark.parametrize("folder", ["profile", "articles", "dynamics", "favorites", "comments"])
def test_media_in_custom_folder_and_part_comments(tmp_path, folder):
    target, _ = targets(tmp_path / "downloads", tmp_path)
    target = replace(target, filename_template=folder + "/%(id)s.%(ext)s")
    directory = target.download_dir / folder
    directory.mkdir(parents=True)
    vid = "BV17x411w7KC_p2"
    info = {"id": vid}
    (directory / f"{vid}.info.json").write_text(json.dumps(info))
    media = directory / f"{vid}.mp4"
    media.write_bytes(b"x")
    assert LocalFiles(target, set()).files[vid].video == media
    carrier = BilibiliArchiver._comment_carrier(target.download_dir, "videos", info)
    assert carrier.oid == "170001" and carrier.source_url.endswith("BV17x411w7KC")
    with ArchiveDB(tmp_path / "index.db") as db:
        assert rebuild_target_from_disk(db, target)["videos"] == 1
        row = db._conn.execute("SELECT aid,video_relpath FROM videos").fetchone()
        assert str(row[0]) == "170001" and row[1] == f"{folder}/{vid}.mp4"


@pytest.mark.parametrize(("rtype", "kind"), [(1, "video"), (12, "article"), (11, "dynamic"), (17, "dynamic")])
def test_legacy_standalone_comment_identity_and_up_flags(tmp_path, rtype, kind):
    target, _ = targets(tmp_path, tmp_path)
    file = target.download_dir / f"comments/{rtype}-123.json"
    file.parent.mkdir(parents=True)
    up = {"mid": "23191782"}
    bundle = {"type": rtype, "oid": "123", "strategy": {"include_up_replies": False},
              "pinned": [{"rpid": 1, "member": up, "content": {"message": "PinnedRoot"}}],
              "top": [{"rpid": 2, "replies": [{"rpid": 3, "member": up}]}, {"rpid": 4}]}
    original = json.dumps(bundle).encode()
    file.write_bytes(original)
    with ArchiveDB(tmp_path / "index.db") as db:
        db.upsert_comments(target_id=target.id, carrier_kind="", oid="123", rtype=rtype,
                           carrier_title="legacy", source_url="", bundle=bundle, up_uid=23191782)
        for _ in range(2):
            rebuild_target_from_disk(db, target)
            assert [hit.item_id for hit in db.search("PinnedRoot")] == [f"{kind}:123:1"]
            rows = db._conn.execute("SELECT is_up,has_up_reply FROM comments ORDER BY rpid")
            assert [tuple(r) for r in rows] == [(1, 1), (0, 1), (1, 0), (0, 0)]
        assert file.read_bytes() == original


@pytest.mark.parametrize("module", ["dynamics", "articles", "comments"])
def test_full_recovers_missing_json_preserving_markdown(tmp_path, module):
    target, _ = targets(tmp_path / "downloads", tmp_path)
    target.archive.download_images = False
    archiver = BilibiliArchiver(StateStore(target.state_dir), client_factory=lambda _: SampleClient())

    def sync(**kwargs):
        return archiver.sync_all(target, only={module}, **kwargs)[module]

    assert sync().saved
    post = next((target.download_dir / module).rglob("*.json"))
    md = post.with_suffix(".md")
    md.write_bytes(b"custom")
    post.unlink()
    sync(full=True, dry_run=True)
    assert not post.exists()
    assert sync(full=True).saved == 1
    assert post.is_file() and md.read_bytes() == b"custom"
    assert not sync(full=True).saved


@pytest.mark.parametrize("module", ["dynamics", "articles"])
def test_initial_image_failure_retries_only_images(tmp_path, module):
    target, _ = targets(tmp_path / "downloads", tmp_path)
    state = StateStore(target.state_dir)

    class BrokenImages(SampleClient):
        def download_binary(self, *args, **kwargs):
            raise OSError("offline")

    archiver = BilibiliArchiver(state, client_factory=lambda _: BrokenImages())
    assert archiver.sync_all(target, only={module})[module].failed == 1
    rec, = state.load_failed()
    source = target.download_dir / rec.extra["image_source"]
    original = source.read_bytes()
    md = source.with_suffix(".md")
    md.write_bytes(md.read_bytes() + b"custom")
    archiver = BilibiliArchiver(state, client_factory=lambda _: SampleClient())
    assert archiver.retry_failed_item(target, rec)[0] == "downloaded"
    assert not state.load_failed() and source.read_bytes() == original
    assert md.read_bytes().endswith(b"custom") and b"(images/" in md.read_bytes()


def test_collection_without_kind_is_preserved(tmp_path):
    target, _ = targets(tmp_path / "downloads", tmp_path)
    unknown = {"meta": {"name": "untagged", "extension": 42}}

    class Client(SampleClient):
        def get_collections(self, uid):
            return {"items_lists": {"seasons_list": [unknown], "series_list": [{"series_id": 7}]}}

    archiver = BilibiliArchiver(StateStore(target.state_dir))
    assert archiver.sync_profile(target, Client(), 23191782).saved
    assert json.loads((target.download_dir / "profile/collections.json").read_bytes()) == [unknown, {"series_id": 7}]


@pytest.mark.parametrize("module", ["dynamics", "articles", "comments"])
def test_full_renders_missing_markdown_from_existing_json(tmp_path, module):
    target, _ = targets(tmp_path / "downloads", tmp_path)
    state = StateStore(target.state_dir)
    target.archive.download_images = False
    archiver = BilibiliArchiver(state, client_factory=lambda _: SampleClient())
    archiver.sync_all(target, only={module})
    post = next((target.download_dir / module).rglob("*.json"))
    if module != "comments":
        post = post.parent.rename(post.parent.with_name("old-layout")) / post.name
    md = post.with_suffix(".md")
    original = post.read_bytes(), post.stat().st_mtime_ns
    expected = md.read_bytes()
    md.unlink()

    class Local(SampleClient):
        def get_replies_main_page(self, **kwargs):
            pytest.fail("unexpected comment refresh")

        def get_article_view(self, cv_id):
            pytest.fail("unexpected article refresh")

    archiver = BilibiliArchiver(state, client_factory=lambda _: Local())
    stats = archiver.sync_all(target, only={module}, full=True)[module]
    assert stats.saved == 1 and not stats.failed
    assert md.read_text("utf-8") == expected.decode().replace("\r\n", "\n")
    assert (post.read_bytes(), post.stat().st_mtime_ns) == original


@pytest.mark.parametrize("code", [12061, 12002])
def test_closed_comment_preserves_snapshot_and_can_reopen(tmp_path, code):
    target, _ = targets(tmp_path / "downloads", tmp_path)
    target.archive.comments.targets = ["videos"]
    folder = target.download_dir
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "v.info.json").write_text('{"id":"BV17x411w7KC"}')
    state = StateStore(target.state_dir)

    class Closed(SampleClient):
        def get_replies_main_page(self, **kwargs):
            raise BilibiliApiError("closed", code=code)

    archiver = BilibiliArchiver(state)
    result = archiver.sync_comments(target, Closed(), 23191782, synced_feeds={"videos"})
    assert result.to_dict() == {
        "discovered": 1, "already_archived": 0, "saved": 0, "failed": 0, "closed": 1,
    }
    assert not state.load_failed() and not state.read_namespace_archive(target.id, "comments")
    assert not list(folder.glob("*.comments.*"))
    result = archiver.sync_comments(target, SampleClient(), 23191782, synced_feeds={"videos"})
    assert result.saved == 1
    files = {p: p.read_bytes() for p in folder.glob("*.comments.*")}
    assert len(files) == 2
    progress = state.read_namespace_archive_meta(target.id, "comments")
    result = archiver.sync_comments(target, Closed(), 23191782, refresh=True, synced_feeds={"videos"})
    assert result.closed == 1 and result.failed == 0
    assert state.read_namespace_archive_meta(target.id, "comments") == progress
    assert all(p.read_bytes() == content for p, content in files.items())


def test_existing_part_comment_sidecar_wins(tmp_path):
    target, _ = targets(tmp_path / "downloads", tmp_path)
    target.archive.comments.targets = ["videos"]
    folder = target.download_dir / "videos"
    folder.mkdir(parents=True)
    for part in (1, 2):
        path = folder / f"demo_p{part}.info.json"
        path.write_text(json.dumps({"id": f"BV17x411w7KC_p{part}"}))
    existing = folder / "demo_p1.comments.json"
    existing.write_bytes(b'{"type":1,"oid":"170001","top":[]}')
    archiver = BilibiliArchiver(StateStore(target.state_dir))
    result = archiver.sync_comments(target, SampleClient(), 23191782, full=True)
    assert not result.failed and existing.with_suffix(".md").exists()
    assert existing.read_bytes() == b'{"type":1,"oid":"170001","top":[]}'
    assert not (folder / "demo_p2.comments.json").exists()


@pytest.mark.parametrize("module", ["dynamics", "articles"])
def test_existing_post_without_progress_is_not_overwritten(tmp_path, module):
    target, _ = targets(tmp_path / "downloads", tmp_path)
    target.archive.download_images = False
    archiver = BilibiliArchiver(StateStore(target.state_dir), client_factory=lambda _: SampleClient())
    archiver.sync_all(target, only={module})
    post = next((target.download_dir / module).rglob("*.json"))
    payload = json.loads(post.read_bytes())
    payload["unknown_legacy_field"] = True
    original = json.dumps(payload).encode()
    post.write_bytes(original)
    post.with_suffix(".md").write_bytes(b"custom")
    state = StateStore(tmp_path / "new-state")
    fresh = BilibiliArchiver(state, client_factory=lambda _: SampleClient())
    assert not fresh.sync_all(target, only={module})[module].failed
    assert state.read_namespace_archive(target.id, module)
    assert post.read_bytes() == original and post.with_suffix(".md").read_bytes() == b"custom"


def test_legacy_article_retry_id_fallback_and_conflict(tmp_path):
    target, _ = targets(tmp_path / "downloads", tmp_path)
    state = StateStore(target.state_dir)
    archiver = BilibiliArchiver(state, client_factory=lambda _: SampleClient())
    rec = state.record_failure(target_id=target.id, platform="bilibili", item_type="article",
                               url="https://www.bilibili.com/read/cv42", video_id="cv42", error="timeout")
    rec.extra = {"meta": {"id": 99}}
    assert archiver.retry_failed_item(target, rec)[0] == "failed"
    assert not target.download_dir.exists()
    rec.extra = {}
    assert archiver.retry_failed_item(target, rec)[0] == "downloaded"
    assert state.read_namespace_archive(target.id, "articles") == {"cv42"}
    assert not state.load_failed()


def test_explicit_refresh_updates_only_matching_parts(sample, tmp_path):
    bili, _ = targets(sample, tmp_path)
    root = bili.download_dir
    temp = root / "scratch"
    temp.mkdir()
    bili = replace(bili, temp_dir=temp)
    key = "BV17x411w7KC"
    (temp / "work.info.json").write_text(json.dumps({"id": key}))
    (root / "list.info.json").write_text(json.dumps({"id": key, "_type": "playlist"}))
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    class Client(SampleClient):
        def get_videos_page(self, uid, *, pn=1, ps=30):
            return {"list": {"vlist": [{"bvid": key}]}}

        def get_video_view(self, bvid):
            return {"bvid": bvid, "title": "整集标题", "desc": "  ", "stat": {"view": 91, "like": -1, "reply": 0}}

    archiver = BilibiliArchiver(StateStore(bili.state_dir), client_factory=lambda _: Client())
    result = archiver.sync_all(bili, only={"videos"}, refresh_existing=True)
    assert result["video_metadata"].saved == 1
    changed = [p for p, data in before.items() if p.read_bytes() != data]
    assert len(changed) == 2
    for path in changed:
        old = json.loads(before[path])
        assert old["id"] in {key + "_p1", key + "_p2"}
        assert json.loads(path.read_bytes()) == {**old, "view_count": 91, "comment_count": 0}
