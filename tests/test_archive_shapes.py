"""Real capture layouts, rebuilt with fictional IDs, prose, names, timestamps and URLs."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from contract import targets

from biliyt.bilibili.render import (
    render_article_markdown,
    render_comments_markdown,
    render_dynamic_markdown,
    render_opus_body_markdown,
)
from biliyt.db import ArchiveDB, rebuild_target_from_disk
from biliyt.state import StateStore


@pytest.fixture
def shapes():
    return json.loads((Path(__file__).parent / "fixtures/archive_shapes.json").read_bytes())


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def originals(root):
    return {p.relative_to(root): (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("old_markdown", [True, False])
def test_mixed_opus_nodes_and_old_markdown(tmp_path, shapes, old_markdown):
    target, _ = targets(tmp_path, tmp_path)
    post = shapes["article"]
    op = post["opus_detail"]
    op["content"]["paragraphs"].extend([
        {"para_type": 6, "link_card": {"card": {"title": "链接卡片", "jump_url": "//example.invalid/page"}}},
        {"para_type": 99, "text": {"nodes": [{"node_type": 1, "word": {"words": "未知段落文字"}}]}},
    ])
    rendered = render_article_markdown(meta=post["meta"], opus_detail=op)
    assert "## 潮汐观测" in rendered and "1. 检查水位" in rendered
    assert "[链接卡片](https://example.invalid/page)" in rendered
    assert "未知段落文字" in rendered
    assert render_opus_body_markdown(op).count("普通段落") == 1
    source = target.download_dir / "articles/legacy/article.json"
    write(source, post)
    if old_markdown:
        source.with_suffix(".md").write_text("人工批注\n普通段落", encoding="utf-8")
    before = originals(target.download_dir)
    with ArchiveDB(tmp_path / "search.db") as db:
        rebuild_target_from_disk(db, target)
        for term in ("潮汐观测", "检查水位", "未知段落文字", "普通段落"):
            assert db.search(term)[0].item_id == "cv73"
        assert bool(db.search("人工批注")) == old_markdown
        assert db._conn.execute("SELECT opus_id FROM articles").fetchone()[0] == "9007199254740993"
    assert originals(target.download_dir) == before


@pytest.mark.parametrize("expanded", [False, True])
def test_dynamic_card_payloads_and_placeholder(tmp_path, shapes, expanded):
    target, _ = targets(tmp_path, tmp_path)
    live = shapes["dynamic"]
    card = live["modules"]["module_dynamic"]["major"]["live_rcmd"]
    if expanded:
        card["content"] = json.loads(card["content"])
    forward = shapes["forward"]
    assert "t.bilibili.com/0" not in render_dynamic_markdown(forward)
    music = {"id_str": "802", "modules": {"module_dynamic": {"major": {"music": {"title": "潮声协奏曲"}}}},
             "orig": {"id_str": "803", "modules": {"module_dynamic": {"major": {"live": {"title": "海浪直播"}}}}}}
    for post, title in [(live, "观星直播间"), (forward, "望远镜指南"), (music, "潮声协奏曲")]:
        assert title in render_dynamic_markdown(post)
        write(target.download_dir / "dynamics" / post["id_str"] / "dynamic.json", post)
    assert "海浪直播" in render_dynamic_markdown(music)
    before = originals(target.download_dir)
    with ArchiveDB(tmp_path / "search.db") as db:
        assert rebuild_target_from_disk(db, target)["dynamics"] == 3
        for term in ("观星直播间", "望远镜指南", "海浪直播", "潮声协奏曲"):
            assert db.search(term)
        row = db._conn.execute("SELECT is_forward,orig_dynamic_id FROM dynamics WHERE dynamic_id='801'").fetchone()
        assert tuple(row) == (1, None)
    assert originals(target.download_dir) == before
    card["content"] = "{"
    assert "观星直播间" not in render_dynamic_markdown(live)


def test_comment_union_and_playlist_context(tmp_path, shapes):
    target, _ = targets(tmp_path, tmp_path)
    root = target.download_dir
    write(root / "series.info.json", {"_type": "playlist", "id": "series", "aid": 52,
                                     "title": "观测系列", "webpage_url": "https://example.invalid/series"})
    comment = shapes["comment"]
    common = {"oid": "52", "type": 1, "fetched_at": "2025-02-01T00:00:00+00:00"}
    video = dict(common, top=[comment, {"rpid": 102, "content": {"message": "视频独有"}}])
    mirror = dict(common, fetched_at="2025-01-01T00:00:00+00:00", pinned=[
        {"rpid": 101, "content": {"message": "过期片段"},
         "replies": [{"rpid": 103, "content": {"message": "动态独有"}}]},
    ])
    write(root / "series.comments.json", video)
    write(root / "dynamics/800/comments.json", mirror)
    write(root / "comments/17-52.json", dict(common, type=17, top=[
        {"rpid": 101, "content": {"message": "独立话题"}},
    ]))
    text = render_comments_markdown(title="观测系列", oid="52", rtype=1, bundle=video)
    assert "评论图片" in text and "example.invalid/sea.jpg" in text
    assert "潮位变化图" in text and "[月亮]" in text and text.count("@测试伙伴") == 1
    before = originals(root)
    with ArchiveDB(tmp_path / "index.db") as db:
        for _ in range(2):
            errors = []
            counts = rebuild_target_from_disk(db, target, errors=errors)
            assert not errors and counts["videos"] == 0 and counts["comments"] == 4
            assert db.stats()["counts"]["comments"] == 4
            for term in ("潮位变化图", "评论图片", "测试伙伴", "现场笔记"):
                hit, = db.search(term)
                assert hit.local_path == "series.comments.json" and "观测系列" in hit.title
                assert hit.source_url == "https://example.invalid/series"
            assert not db.search("过期片段")
            assert all(db.search(term) for term in ("视频独有", "动态独有", "独立话题"))
            assert db._conn.execute("SELECT is_pinned FROM comments WHERE rtype=1 AND rpid='101'").fetchone()[0]
        assert originals(root) == before


def test_migrate_v2_cross_carrier_comments(tmp_path):
    path = tmp_path / "legacy.db"
    with ArchiveDB(path) as db:
        ddl = db._conn.execute("SELECT sql FROM sqlite_master WHERE name='comments'").fetchone()[0]
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("DELETE FROM schema_migrations WHERE version=3")
        conn.execute("DROP TABLE comments")
        conn.execute(ddl.replace("UNIQUE(target_id, rtype,", "UNIQUE(target_id, carrier_kind,"))
        for kind, stamp, flag, body in [("dynamic", "2025-01-02", 0, "新评论"), ("article", "2025-01-01", 1, "旧评论")]:
            conn.execute("""INSERT INTO comments(target_id,carrier_kind,oid,rtype,rpid,is_pinned,content,fetched_at)
                            VALUES('demo',?,'73',12,'88',?,?,?)""", (kind, flag, body, stamp))
            conn.execute("""INSERT INTO search_fts(target_id,kind,item_id,body,local_path)
                            VALUES('demo','comment',?,?,?)""", (kind + ":73:88", body, kind + ".json"))
    for _ in range(2):
        with ArchiveDB(path) as db:
            assert db.stats()["counts"]["comments"] == 1
            assert db._conn.execute("SELECT is_pinned FROM comments").fetchone()[0] == 1
            hit, = db.search("新评论")
            assert hit.local_path == "dynamic.json" and not db.search("旧评论")
            db.upsert_video(target_id="demo", platform="youtube", info={"id": "A", "title": "视频样本"})
            assert db.search("视频样本") and db.search("新评论")


def test_historical_profile_manifest_is_not_content(tmp_path, shapes):
    target, _ = targets(tmp_path, tmp_path)
    root = target.download_dir
    write(root / ".biliyt/manifests/profile/a.json", shapes["manifest"])
    write(root / ".biliyt/manifests/legacy.comments.json", {"oid": "52", "type": 1, "top": [shapes["comment"]]})
    write(root / "profile/collections.json", [{"series_id": 12}])
    write(root / "profile/profile.json", shapes["profile"])
    snapshot = dict(shapes["profile"], snapshot_id="s1", fetched_at="2025-01-01T00:00:00+00:00",
                    relation_stat={"follower": 2}, collections=[], avatar_relpath=None, banner_relpath=None)
    write(root / "profile/snapshots/s1.json", snapshot)
    before = originals(root)
    with ArchiveDB(tmp_path / "index.db") as db:
        for _ in range(2):
            assert rebuild_target_from_disk(db, target)["profiles"] == 1
            assert db.stats()["counts"]["comments"] == 0
            assert db.stats()["counts"]["profile_snapshots"] == 2
            row = db._conn.execute("SELECT follower,collections_json FROM profiles").fetchone()
            assert row[0] == 5 and json.loads(row[1]) == [{"series_id": 12}]
            assert db._conn.execute("SELECT follower FROM profile_snapshots WHERE snapshot_id='s1'").fetchone()[0] == 2
    assert originals(root) == before


@pytest.mark.parametrize("source", ["view", "h5_content"])
def test_partial_opus_uses_html_for_unreadable_nodes(tmp_path, shapes, source):
    target, _ = targets(tmp_path, tmp_path)
    post = shapes["article"]
    op = post["opus_detail"]
    op["content"]["paragraphs"][0] = {"para_type": 9, "text": {"nodes": [{"node_type": 90}]}}
    post["html_text"] = "<p></p>"
    html = post["view"]["content"]
    if source == "h5_content":
        op["h5_content"] = post.pop("view")["content"]
        html = None
    rendered = render_article_markdown(meta=post["meta"], opus_detail=op, html_text=html)
    for line in ("潮汐观测", "普通段落", "检查水位"):
        assert rendered.count(line) == 1
    write(target.download_dir / "articles/old/article.json", post)
    with ArchiveDB(tmp_path / "index.db") as db:
        rebuild_target_from_disk(db, target)
        assert db.search("潮汐观测")


def test_comment_refresh_preserves_source_union_and_type_isolation(tmp_path):
    with ArchiveDB(tmp_path / "index.db") as db:
        def put(kind, rtype, stamp, text):
            db.upsert_comments(
                target_id="demo", carrier_kind=kind, rtype=rtype, oid="20",
                carrier_title="测试", local_path=kind + ".json", source_url="",
                bundle={"fetched_at": stamp, "top": [{"rpid_str": "8", "content": {"message": text}}]},
            )

        put("video", 1, "2025-01-01", "旧版内容")
        put("dynamic", 1, "2025-01-02", "新版内容")
        put("dynamic", 17, "2025-01-02", "另一话题")
        put("video", 1, "2025-01-01", "旧版内容")
        assert not db.search("旧版内容")
        assert db.search("新版内容")[0].local_path == "dynamic.json"
        assert db.search("另一话题")
        assert db.stats()["counts"]["comments"] == 2
        assert db.stats()["counts"]["search_fts"] == 2


def test_legacy_profile_only_snapshots_and_no_side_effects(tmp_path, shapes):
    target, _ = targets(tmp_path, tmp_path)
    root = target.download_dir
    folder = root / "profile/snapshots"
    for number in (2, 1):
        write(folder / f"item{3-number}.json", dict(
            shapes["profile"], snapshot_id=f"entry{number}", fetched_at=f"2025-01-0{number}T00:00:00+00:00",
            relation_stat={"follower": number},
        ))
    before = originals(root)
    with ArchiveDB(tmp_path / "index.db") as db:
        for _ in range(2):
            assert rebuild_target_from_disk(db, target)["profiles"] == 1
            assert db._conn.execute("SELECT follower FROM profiles").fetchone()[0] == 2
            assert db.stats()["counts"]["profile_snapshots"] == 2
    assert originals(root) == before


def test_video_extensions_and_legacy_report(tmp_path, shapes):
    _, yt = targets(tmp_path, tmp_path)
    write(yt.download_dir / "sample.info.json", shapes["youtube"])
    state = StateStore(tmp_path / "state")
    write(state.last_run_file, shapes["report"])
    before = originals(tmp_path)
    assert state.load_last_report() == shapes["report"]
    with ArchiveDB(tmp_path / "index.db") as db:
        counts = rebuild_target_from_disk(db, yt)
        assert counts["videos"] == 1 and counts["subtitles"] == 0
        raw, = db._conn.execute("SELECT raw_json FROM videos").fetchone()
        assert json.loads(raw) == shapes["youtube"]
    after = originals(tmp_path)
    assert all(after[key] == value for key, value in before.items())


def test_migration_failure_leaves_legacy_index_intact(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    with ArchiveDB(path) as db:
        with db._conn as conn:
            conn.execute("DELETE FROM schema_migrations WHERE version=3")
            conn.execute("ALTER TABLE profile_snapshots DROP COLUMN snapshot_id")
            conn.execute("INSERT INTO comments(target_id,carrier_kind,oid,rtype,rpid,fetched_at) "
                         "VALUES('test','article','42',12,'100','2025-01-01')")
            conn.execute("INSERT INTO search_fts(target_id,kind,item_id) VALUES('test','comment','article:42:100')")
    original = ArchiveDB._migrate_comments

    def fail_after_migration(db):
        original(db)
        raise sqlite3.OperationalError("migration interrupted")

    monkeypatch.setattr(ArchiveDB, "_migrate_comments", fail_after_migration)
    with pytest.raises(sqlite3.OperationalError, match="migration interrupted"):
        ArchiveDB(path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 2
        assert "snapshot_id" not in {row[1] for row in conn.execute("PRAGMA table_info(profile_snapshots)")}
        assert conn.execute("SELECT rpid FROM comments").fetchall() == [("100",)]
        assert conn.execute("SELECT rowid FROM search_fts").fetchall() == [(1,)]
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_child_reply_with_string_ids_and_no_message(tmp_path, shapes):
    child = shapes["comment"]
    child.pop("member")
    child.pop("rpid")
    child.update(root_str="90", parent_str="91", dialog_str="91")
    child["content"]["message"] = ""
    bundle = {"top": [{"rpid_str": "90", "content": {"message": "根评论"}, "replies": [child]}]}
    rendered = render_comments_markdown(title="测试", oid="52", rtype=1, bundle=bundle, up_uid=45)
    assert "**[UP主]**" in rendered and "评论图片" in rendered
    with ArchiveDB(tmp_path / "index.db") as db:
        db.upsert_comments(target_id="demo", carrier_kind="video", oid="52", rtype=1, carrier_title="测试",
                           source_url="", bundle=bundle, up_uid=45)
        assert db.search("潮位变化图")[0].item_id == "video:52:101"
        row = db._conn.execute("SELECT root_rpid,author_mid,is_up,content FROM comments WHERE rpid='101'").fetchone()
        assert tuple(row) == ("90", "45", 1, "")
        assert db._conn.execute("SELECT has_up_reply FROM comments WHERE rpid='90'").fetchone()[0] == 1
