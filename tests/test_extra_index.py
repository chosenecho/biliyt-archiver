from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from biliyt.config import AppConfig, TargetConfig, resolve_target
from biliyt.db import ArchiveDB, index_extras, rebuild_target_from_disk
from biliyt.extra_index import TABLES


def target(tmp_path: Path, youtube=False):
    cfg = AppConfig(targets=[TargetConfig(id="yt" if youtube else "bili", source="@example" if youtube else "42")])
    return resolve_target(cfg, cfg.targets[0], tmp_path)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = value if isinstance(value, bytes) else json.dumps(value).encode()
    path.write_bytes(data)
    return {"size": len(data), "sha256": sha(data)}


def sha(value):
    return hashlib.sha256(value if isinstance(value, bytes) else value.encode()).hexdigest()


def rows(db, sql):
    return list(map(tuple, db._conn.execute(sql)))


def test_music_relations_and_standalone_files(tmp_path):
    t = target(tmp_path)
    root = t.download_dir
    audio = root / "audio"
    item = audio / "au42"
    files = {
        "au42/au42.json": write(
            item / "au42.json", dict(id=42, uid=7, title="独立音乐", intro="专辑简介", extra="保留")
        ),
        "au42/au42.m4a": write(item / "au42.m4a", b"song"),
        "au42/cover.webp": write(item / "cover.webp", b"cover"),
        "au42/lyrics.lrc": write(item / "lyrics.lrc", "歌词片段".encode()),
    }
    write(
        audio / "registry.json",
        dict(total=1, items=[dict(id="au42", owner=7, comment_key="14:42", dynamic="93", files=files)]),
    )
    write(audio / "au77/au77.m4a", b"separate")
    write(root / "comments/14-42.json", dict(type=14, oid="42", top=[dict(rpid=100, content=dict(message="音乐评论"))]))
    write(root / "dynamics/93/dynamic.json", dict(id_str="93", modules={}))
    write(root / "audio/custom.info.json", dict(id="video", title="普通视频"))
    with ArchiveDB(tmp_path / "test.db") as db:
        errors = []
        counts = rebuild_target_from_disk(db, t, errors=errors)
        assert not errors
        assert counts["audio"] == 2 and counts["audio_assets"] == 5 and counts["videos"] == 1
        assert rows(
            db,
            """SELECT audio_id,uid,cover_relpath,carrier_kind,rpid FROM audio
            JOIN dynamics USING(target_id,dynamic_id) JOIN comments USING(target_id,rtype,oid)""",
        ) == [("au42", "7", "audio/au42/cover.webp", "music", "100")]
        assert rows(db, "SELECT registered,oid,dynamic_id FROM audio WHERE audio_id='au77'") == [(0, None, None)]
        for query in ("专辑简介", "歌词片段", "独立"):
            (hit,) = db.search(query, kinds={"audio"})
            assert hit.item_id == "au42" and hit.local_path == "audio/au42/au42.json"
        index_extras(db, t)
        assert len(db.search("音乐评论")) == len(db.search("普通视频")) == len(db.search("专辑简介")) == 1
        (item / "au42.m4a").write_bytes(b"xxxx")
        index_extras(db, t, errors=errors)
        assert len(errors) == 1 and "SHA-256" in errors[0]
        assert rows(db, "SELECT status FROM audio_assets WHERE relpath='audio/au42/au42.m4a'") == [("invalid",)]


def test_image_identity_duplicates_and_evidence(tmp_path):
    t = target(tmp_path)
    folder = t.download_dir / "comment_images"
    card = t.download_dir / "card_images"
    url = "https://example.invalid/相册?b=2&a=1"
    other = "https://example.invalid/b"
    missing = "https://example.invalid/missing"
    ref = dict(section="14:42", rpid="98765432109876543210", position=2, width=None, height="")
    write(folder / "links.json", {url: [ref, ref], other: [dict(ref, position=3)], missing: [dict(ref, position=4)]})
    path = f"objects/{sha('x')[:2]}/{sha('x')}.webp"
    meta = write(folder / path, b"x")
    obj = dict(path=path, width=1, height=1, **meta)
    write(folder / "images.jsonl", b"\n".join(json.dumps(dict(obj, url_sha256=sha(u))).encode() for u in (url, other)))
    triple = ["93", "forwarded", "live"]
    write(card / "links.json", {url: [triple, triple, ["93", "author", "music"]], other: [triple]})
    doc = dict(key=sha(missing), reason="source_jpeg_truncated")
    for kind in ("original", "preview", "render"):
        name = f"evidence/{kind}.jpg"
        meta = write(folder / name, kind.encode())
        doc[kind] = dict(path=name, bytes=meta["size"], sha256=meta["sha256"], decoded=kind != "original")
    evidence = write(folder / "evidence/info.json", doc)
    write(
        folder / "unavailable.json",
        {sha(missing): dict(reason=doc["reason"], evidence="evidence/info.json", evidence_sha256=evidence["sha256"])},
    )
    with ArchiveDB(tmp_path / "test.db") as db:
        errors = []
        counts = index_extras(db, t, errors=errors)
        assert not errors
        assert counts["image_sources"] == 5 and counts["comment_images"] == 4 and counts["card_images"] == 4
        assert rows(db, "SELECT position FROM card_images WHERE origin='forwarded' ORDER BY position") == [
            (1,),
            (2,),
            (3,),
        ]
        assert rows(
            db,
            """SELECT position, status, width FROM
            (SELECT position, status, c.width FROM comment_images c JOIN image_sources USING(target_id,scope,url_sha256)
            WHERE rpid='98765432109876543210') ORDER BY position""",
        ) == [(2, "saved", None), (2, "saved", None), (3, "saved", None), (4, "unavailable", None)]
        assert rows(db, "SELECT kind,decoded,status FROM image_evidence ORDER BY kind") == [
            ("original", 0, "saved"),
            ("preview", 1, "saved"),
            ("render", 1, "saved"),
        ]
        assert rows(db, "SELECT count(DISTINCT relpath) FROM image_sources") == [(1,)]
        write(folder / "evidence/info.json", {})
        write(folder / path, b"y")
        index_extras(db, t, errors=errors)
        assert len(errors) == 3
        assert rows(db, "SELECT DISTINCT status FROM image_sources") == [("pending",)]
        assert not rows(db, "SELECT * FROM image_evidence")


def test_independent_and_damaged_inputs(tmp_path):
    t = target(tmp_path)
    root = t.download_dir
    write(
        root / "audio/registry.json",
        dict(
            items=[
                dict(
                    id="au7",
                    title="仅有登记",
                    files={
                        "au7/au7.m4a": {"size": 42},
                        "../escape": {},
                        "au7/C:other": {},
                        "au7/../other": {},
                        "au8/file": {},
                    },
                )
            ]
        ),
    )
    folder = root / "comment_images"
    write(folder / "links.json", {"one": [{}, dict(section="1:2", rpid="3", position=1)]})
    write(folder / "images.jsonl", b"bad\n\xff\n")
    write(
        folder / "unavailable.json", {sha("one"): dict(reason="gone", evidence="../outside", evidence_sha256=sha("x"))}
    )
    with ArchiveDB(tmp_path / "test.db") as db:
        errors = []
        counts = index_extras(db, t, errors=errors)
        assert len(errors) == 8
        assert counts["comment_images"] == counts["audio_assets"] == 1
        assert rows(db, "SELECT status FROM image_sources") == [("pending",)]
        assert rows(db, "SELECT status FROM audio_assets") == [("missing",)]
        assert db.search("仅有登记")[0].local_path == "audio/registry.json"


def test_youtube_snapshots_status_and_custom_media(tmp_path):
    t = target(tmp_path, True)
    root = t.download_dir
    folder = root / "comments"
    video = "a-B_0123456"
    path = folder / f"{video}.json"
    doc = dict(
        id=video,
        title="视频标题",
        channel="UCdemo",
        pinned=["a"],
        top=["b"],
        comments=[
            dict(id="c.d", parent="a.b", text="嵌套评论", timestamp=42, _time_text="昨天"),
            dict(id="a.b", parent="a"),
            dict(id="a", parent="root"),
            dict(id="b", parent="root"),
        ],
    )
    write(path, doc)
    write(
        folder / "status" / path.name,
        dict(id=video, status="saved", partial=True, sort_unconfirmed=False, capped=1, reported=8),
    )
    for status in ("closed", "restricted", "top_unavailable"):
        write(folder / f"status/{status}.json", dict(status=status))
    write(folder / "empty.json", dict(id="empty", comments=[]))
    write(folder / "custom.info.json", dict(id="custom", title="自定义标题"))
    write(folder / "custom.comments.json", dict(oid="42", type=1, top=[dict(rpid=1)]))
    write(folder / "custom.zh.srt", "独立字幕".encode())
    post = root / "community/Ug-test"
    write(
        post / "post.json",
        dict(
            id="Ug-test",
            channel="UCdemo",
            runs=[dict(text="社区"), dict(text="正文")],
            observed_at="now",
            published_relative="昨天",
            pictures=[{"example": True}],
        ),
    )
    write(post / "images/one.jpg", b"image")
    write(root / "community/orphan/images/story.png", b"story")
    with ArchiveDB(tmp_path / "test.db") as db:
        errors = []
        counts = rebuild_target_from_disk(db, t, errors=errors)
        assert not errors
        assert counts["comments"] == 0 and counts["subtitles"] == counts["videos"] == 1
        assert counts["youtube_comment_status"] == counts["youtube_comments"] == 4
        assert counts["youtube_comment_sections"] == counts["community_images"] == 2
        assert rows(db, "SELECT depth,parent,time_text FROM youtube_comments WHERE comment_id='c.d'") == [
            (2, "a.b", "昨天")
        ]
        assert rows(db, "SELECT is_pinned,root_position FROM youtube_comments WHERE depth=0 ORDER BY position") == [
            (1, 1),
            (0, 1),
        ]
        assert rows(
            db, "SELECT partial,sort_unconfirmed,capped,reported FROM youtube_comment_status WHERE status='saved'"
        ) == [(1, 0, 1, 8)]
        (hit,) = db.search("嵌套评论", kinds={"youtube_comment"})
        assert hit.item_id == f"{video}:c.d" and hit.local_path == f"comments/{video}.json" and not hit.published_at
        (hit,) = db.search("社区正文", kinds={"community"})
        assert hit.local_path == "community/Ug-test/post.json" and not hit.published_at
        write(path, dict(id=video, comments=[]))
        index_extras(db, t)
        assert not db.search("嵌套评论")
        assert db.search("独立字幕") and db.search("自定义标题")
        assert len(db.search("社区正文")) == 1


@pytest.mark.parametrize(
    "bad",
    [
        dict(comments=[dict(id="a", parent="b"), dict(id="b", parent="a")]),
        dict(comments=[dict(id="a", parent="missing")]),
        dict(comments=[dict(id="a", parent="root")] * 2),
        dict(comments=[dict(id="a", parent="root")], pinned=["a"], top=["a"]),
        dict(comments=[dict(id="a", parent="root", text="无效评论"), dict(id="b", parent="a", text={1: 2})]),
        dict(title="no body"),
    ],
)
def test_bad_youtube_thread_isolated(tmp_path, bad):
    t = target(tmp_path, True)
    folder = t.download_dir / "comments"
    write(folder / "bad.json", dict(id="bad", **bad))
    write(folder / "good.json", dict(id="good", comments=[dict(id="a", parent="root", text="正常评论")]))
    write(folder / "status/other.json", dict(id="wrong"))
    with ArchiveDB(tmp_path / "db") as db:
        errors = []
        stats = index_extras(db, t, errors=errors)
        assert len(errors) == 2
        assert stats["youtube_comment_sections"] == stats["youtube_comments"] == 1
        assert db.search("正常评论") and not db.search("无效评论")


def test_upgrade_reset_target_and_transaction_isolation(tmp_path):
    path = tmp_path / "db"
    b = target(tmp_path)
    y = target(tmp_path, True)
    write(b.download_dir / "audio/au1/au1.json", dict(id=1, title="原始标题"))
    write(y.download_dir / "community/a/post.json", dict(id="a", text="社区快照"))
    with ArchiveDB(path) as db:
        db.upsert_video(target_id=b.id, platform="bilibili", info={"id": "v", "title": "旧库视频"})
        with db._conn:
            for table in TABLES:
                db._conn.execute(f"DROP TABLE {table}")
    with ArchiveDB(path) as db:
        assert db.search("旧库视频")
        index_extras(db, b)
        index_extras(db, y)
        write(b.download_dir / "audio/au1/au1.json", dict(id=1, title="更新标题"))
        db._conn.execute("BEGIN")
        index_extras(db, b)
        db._conn.rollback()
        assert db.search("原始标题") and not db.search("更新标题")
        index_extras(db, b)
        assert not db.search("原始标题") and db.search("社区快照") and db.search("旧库视频")
        assert db.stats()["counts"]["audio"] == 1
        db.reset()
        assert all(db.stats()["counts"][key] == 0 for key in TABLES)
        assert rows(db, "PRAGMA integrity_check") == [("ok",)]


def test_post_image_metadata_and_incomplete_download(tmp_path):
    t = target(tmp_path, True)
    post = t.download_dir / "community/post-A"
    meta = write(post / "images/one.webp", b"one")
    write(
        post / "post.json",
        dict(
            id="post-A",
            channel="UCdemo",
            text="保留社区正文",
            images=[
                dict(position=2, path="images/one.webp", width=3, height=4, **meta),
                dict(position=3, path="images/lost.jpg", **meta),
                dict(position=1, path="../images/bad.jpg", **meta),
            ],
        ),
    )
    with ArchiveDB(tmp_path / "db") as db:
        errors = []
        stats = index_extras(db, t, errors=errors)
        assert len(errors) == 1 and stats["community_images"] == 2
        assert rows(db, "SELECT position,width,status FROM community_images ORDER BY position") == [
            (2, 3, "saved"),
            (3, None, "missing"),
        ]
        assert db.search("保留社区正文")
        write(post / "images/one.webp", b"bad")
        index_extras(db, t, errors=errors)
        assert rows(db, "SELECT status FROM community_images WHERE position=2") == [("invalid",)]


def test_temporary_subtree_and_video_like_bili_filename(tmp_path):
    cfg = AppConfig(targets=[TargetConfig(id="yt", source="@example", output_subdir="demo")])
    cfg.paths.temp_dir = str(tmp_path / "downloads/demo/community/skip")
    t = resolve_target(cfg, cfg.targets[0], tmp_path)
    write(t.download_dir / "community/skip/post.json", dict(id="skip", text="临时文件"))
    write(
        t.download_dir / "comments/14-42.json",
        dict(id="14-42", comments=[dict(id="k", parent="root", text="平台分流")]),
    )
    with ArchiveDB(tmp_path / "db") as db:
        counts = rebuild_target_from_disk(db, t)
        assert counts["comments"] == 0 and counts["youtube_comments"] == 1
        assert not db.search("临时文件") and db.search("平台分流")


def test_corrupt_evidence_and_standalone_ledger(tmp_path):
    t = target(tmp_path)
    folder = t.download_dir / "card_images"
    write(folder / "links.json", {"url": [["1", "author", "ugc"]]})
    write(
        folder / "unavailable.json",
        {sha("url"): dict(reason="gone", evidence="evidence/no.json", evidence_sha256=sha("x"))},
    )
    digest = sha("image")
    write(
        folder / "images.jsonl",
        dict(
            url_sha256=sha("other"), sha256=digest, size=5, width=1, height=1, path=f"objects/{digest[:2]}/{digest}.jpg"
        ),
    )
    with ArchiveDB(tmp_path / "db") as db:
        stats = index_extras(db, t)
        assert stats["image_sources"] == 2 and stats["card_images"] == 1
        assert rows(db, "SELECT status,reason FROM image_sources ORDER BY status") == [
            ("missing", None),
            ("pending", "gone"),
        ]
