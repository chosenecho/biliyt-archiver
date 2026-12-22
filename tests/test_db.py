from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from biliyt.cli import app
from biliyt.config import AppConfig, TargetConfig, resolve_target
from biliyt.db import ArchiveDB, extract_srt_plain_text, index_subtitle_file, rebuild_target_from_disk
from biliyt.outputs import LocalFiles
from biliyt.platform import Platform
from biliyt.state import StateStore


def test_scans_exclude_only_configured_temp_tree(tmp_path: Path) -> None:
    cfg = AppConfig(targets=[TargetConfig(id="demo", source="42", output_subdir="demo")])
    cfg.paths.temp_dir = str(tmp_path / "downloads/demo/parts/../staging/parts")
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    root = target.download_dir
    temp = root / "staging" / "parts"
    for folder in (temp, temp / "nested", root / "finished" / "parts"):
        folder.mkdir(parents=True)
        (folder / "A.info.json").write_text('{"id":"A","aid":42}', encoding="utf-8")
        (folder / "A.zh.srt").write_text("关联字幕", encoding="utf-8")
        (folder / "orphan.srt").write_text("独立字幕", encoding="utf-8")
        bundle = {"oid": "42", "top": [{"rpid": 1, "content": {"message": "评论内容"}}]}
        (folder / "A.comments.json").write_text(json.dumps(bundle), encoding="utf-8")
    (temp / "orphan.comments.json").write_text("{", encoding="utf-8")
    local = LocalFiles(target, set())
    assert local.files["A"].subtitle_paths == {root / "finished/parts/A.zh.srt"}
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        errors = []
        counts = rebuild_target_from_disk(db, target, errors=errors)
        assert not errors
        assert counts["videos"] == counts["comments"] == 1
        assert counts["subtitles"] == 2
        hit, = db.search("独立字幕")
        assert hit.local_path == "finished/parts/orphan.srt"


def test_rebuild_can_resume_after_interruption(tmp_path: Path, monkeypatch) -> None:
    cfg = AppConfig(targets=[TargetConfig(id="demo", source="42")])
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    folder = target.download_dir
    folder.mkdir(parents=True)
    for name in ("A", "B", "C"):
        (folder / f"{name}.info.json").write_text(json.dumps({"id": name}), encoding="utf-8")
    (folder / "A.comments.json").write_text("{", encoding="utf-8")
    (folder / "C.fr.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\n可恢复", encoding="utf-8")
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        original = db.upsert_video

        def interrupted(**kwargs):
            original(**kwargs)
            if kwargs["info"]["id"] == "C":
                raise KeyboardInterrupt

        with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
            m.setattr(db, "upsert_video", interrupted)
            rebuild_target_from_disk(db, target)
        assert not db._conn.in_transaction
        errors = []
        assert rebuild_target_from_disk(db, target, errors=errors)["videos"] == 3
        assert len(errors) == 1 and "A.comments.json" in errors[0]
        assert db.stats()["counts"]["videos"] == 3
        assert len(db.search("可恢复")) == 1


@pytest.mark.parametrize("bad_field", [{"duration": {"seconds": 12}}, {"title": "\ud800"}])
def test_rebuild_skips_unbindable_metadata_only(tmp_path: Path, bad_field: dict) -> None:
    cfg = AppConfig(targets=[TargetConfig(id="demo", source="42")])
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    root = target.download_dir
    root.mkdir(parents=True)
    for name in ("A", "B", "C"):
        info = {"id": name, "title": f"sample {name}"}
        if name == "B":
            info.update(bad_field)
        (root / f"{name}.info.json").write_text(json.dumps(info), encoding="utf-8")
    (root / "B.zh.srt").write_text("独立字幕", encoding="utf-8")
    errors = []
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        counts = rebuild_target_from_disk(db, target, errors=errors)
        assert counts["videos"] == 2 and counts["subtitles"] == 1
        assert len(errors) == 1 and "B.info.json" in errors[0]
        assert {h.item_id for h in db.search("sample")} == {"A", "C"}
        hit, = db.search("独立字幕")
        assert hit.item_id == hit.local_path == "B.zh.srt" and not hit.source_url


def test_rebuild_rejects_invalid_utf8_before_id_collision(tmp_path: Path) -> None:
    cfg = AppConfig(targets=[TargetConfig(id="demo", source="42")])
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    root = target.download_dir
    root.mkdir(parents=True)
    (root / "A.info.json").write_bytes(b'{"id":"AB","title":"original"}')
    (root / "B.info.json").write_bytes(b'{"id":"A\xffB","title":"corrupt"}')
    (root / "B.zh.srt").write_text("独立字幕", encoding="utf-8")
    (root / "C.info.json").write_bytes(b'{"id":"C","title":"later"}')
    (root / "C.comments.json").write_bytes(
        b'{"oid":"4\xff2","top":[{"rpid":1,"content":{"message":"corrupt"}}]}'
    )
    errors = []
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        counts = rebuild_target_from_disk(db, target, errors=errors)
        assert counts["videos"] == 2 and counts["subtitles"] == 1 and counts["comments"] == 0
        assert len(errors) == 2 and "B.info.json" in errors[0] and "C.comments.json" in errors[1]
        hit, = db.search("original")
        assert hit.item_id == "AB" and hit.local_path == "A.info.json"
        assert [h.item_id for h in db.search("later")] == ["C"]
        assert not db.search("corrupt")
        hit, = db.search("独立字幕")
        assert hit.item_id == hit.local_path == "B.zh.srt" and not hit.source_url


def test_rebuild_rolls_back_only_failed_file(tmp_path: Path, monkeypatch) -> None:
    cfg = AppConfig(targets=[TargetConfig(id="demo", source="42")])
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    root = target.download_dir
    root.mkdir(parents=True)
    for name in ("A", "B", "C"):
        (root / f"{name}.info.json").write_text(json.dumps({"id": name, "title": f"sample {name}"}))
        (root / f"{name}.zh.srt").write_text("sample subtitle")
    (root / "C.en.srt").write_text("sample subtitle")
    (root / "orphan.srt").write_text("sample subtitle")
    failures = ["B.info.json", "C.zh.srt", "orphan.srt"]
    errors = []
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        original = db._upsert_fts

        def fail_after_insert(**kwargs):
            original(**kwargs)
            if kwargs["local_path"] in failures:
                raise sqlite3.IntegrityError("failed after insert")

        monkeypatch.setattr(db, "_upsert_fts", fail_after_insert)
        counts = rebuild_target_from_disk(db, target, errors=errors)
        assert errors == [f"{root / name}: failed after insert" for name in failures]
        assert not db._conn.in_transaction
        assert counts["videos"] == db.stats()["counts"]["videos"] == 2
        assert counts["subtitles"] == 3
        assert {h.local_path for h in db.search("sample")} == {
            "A.info.json", "A.zh.srt", "B.zh.srt", "C.info.json", "C.en.srt",
        }


def test_extract_srt_plain_text(tmp_path: Path) -> None:
    srt = tmp_path / "demo.ai-zh.srt"
    srt.write_text(
        "1\n00:00:01,000 --> 00:00:03,000\n大家好\n\n"
        "2\n00:00:03,000 --> 00:00:05,000\n大家好\n\n"
        "3\n00:00:05,000 --> 00:00:08,000\n<b>今天聊斯宾诺莎的人格</b>\n",
        encoding="utf-8",
    )
    assert extract_srt_plain_text(srt) == "大家好\n今天聊斯宾诺莎的人格"


def test_archive_db_upserts_idempotency_and_chinese_search(tmp_path: Path) -> None:
    db_path = tmp_path / "state" / "biliyt.db"
    with ArchiveDB(db_path) as db:
        db.upsert_profile(
            target_id="bili_u1",
            platform="bilibili",
            uid=23191782,
            user_info={"name": "未明子", "sign": "简介", "level": 6},
            relation_stat={"follower": 600000, "following": 70},
            upstat={"archive": {"view": 1000000}, "likes": 50000},
            collections=[{"meta": {"name": "现实观察", "total": 10}}],
        )
        db.upsert_video(
            target_id="bili_u1",
            platform="bilibili",
            info={
                "id": "BV17x411w7KC",
                "title": "【实事求是】地下工运讨论",
                "description": "视频简介测试",
                "upload_date": "20260802",
                "duration": 1800,
                "view_count": 50000,
                "webpage_url": "https://www.bilibili.com/video/BV17x411w7KC",
            },
            subtitle_text="我们在字幕中重点讨论了斯宾诺莎与工运闭环要件。",
        )
        db.upsert_video(
            target_id="bili_u1",
            platform="bilibili",
            info={
                "id": "BV17x411w7KC",
                "title": "【实事求是】地下工运讨论",
                "description": "视频简介测试",
                "upload_date": "20260802",
            },
            subtitle_text="我们在字幕中重点讨论了斯宾诺莎与工运闭环要件。",
        )

        db.upsert_dynamic(
            target_id="bili_u1",
            item={
                "id_str": "1273763089596022809",
                "type": "DYNAMIC_TYPE_WORD",
                "modules": {
                    "module_author": {"name": "未明子", "pub_ts": 1700000000},
                    "module_stat": {"like": {"count": 100}, "comment": {"count": 10}, "forward": {"count": 1}},
                    "module_dynamic": {"desc": {"text": "敌言风变，我即为敌。"}},
                },
            },
        )
        db.upsert_article(
            target_id="bili_u1",
            payload={
                "cv_id": "50661719",
                "meta": {
                    "id": 50661719,
                    "title": "【旧作】喧闹",
                    "publish_time": 1700000000,
                    "words": 162,
                    "stats": {"view": 69712, "like": 236, "reply": 39},
                },
            },
            markdown_content="# 【旧作】喧闹\n\n因为达到斯宾诺莎的人格是不可能的",
        )
        cmt_n = db.upsert_comments(
            target_id="bili_u1",
            carrier_kind="video",
            oid="170001",
            rtype=1,
            carrier_title="【实事求是】地下工运讨论",
            source_url="https://www.bilibili.com/video/BV17x411w7KC",
            bundle={
                "pinned": [
                    {
                        "rpid": 1,
                        "ctime": 1700000000,
                        "like": 99,
                        "member": {"mid": 23191782, "uname": "未明子"},
                        "content": {"message": "置顶勘误：补充哲学参考书目"},
                        "replies": [
                            {
                                "rpid": 2,
                                "ctime": 1700000100,
                                "like": 12,
                                "member": {"mid": 999, "uname": "观众"},
                                "content": {"message": "感谢补充斯宾诺莎书单"},
                            }
                        ],
                    }
                ],
                "up_replied": [],
                "top": [],
            },
            up_uid=23191782,
        )
        assert cmt_n == 2

        db.upsert_favorite_folder(
            target_id="bili_u1",
            folder={"id": 777, "title": "书单"},
            medias=[{"bvid": "BV17x411w7KC", "title": "视频A", "upper": {"name": "作者"}, "duration": 60}],
        )

        st = db.stats()
        assert st["counts"]["profiles"] == 1
        assert st["counts"]["videos"] == 1
        assert st["counts"]["dynamics"] == 1
        assert st["counts"]["articles"] == 1
        assert st["counts"]["comments"] == 2
        assert st["counts"]["favorites"] == 1
        assert st["counts"]["favorite_items"] == 1

        hits_long = db.search("斯宾诺莎", target_id="bili_u1")
        assert {h.kind for h in hits_long} == {"subtitle", "article", "comment"}

        hits_short = db.search("工运", target_id="bili_u1")
        assert {"video", "subtitle"}.issubset({h.kind for h in hits_short})

        hits_phil = db.search("哲学", target_id="bili_u1", kinds={"comment"})
        assert len(hits_phil) == 1
        assert "哲学" in hits_phil[0].snippet


def test_rebuild_from_disk_and_cli_commands(tmp_path: Path) -> None:
    cfg = AppConfig(
        targets=[
            TargetConfig(
                id="bili_demo",
                name="Demo UP",
                platform=Platform.BILIBILI,
                source="https://space.bilibili.com/23191782",
                enabled=True,
            )
        ]
    )
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    root = target.download_dir
    root.mkdir(parents=True, exist_ok=True)

    (root / "profile").mkdir()
    (root / "profile" / "profile.json").write_text(
        json.dumps({"uid": 23191782, "user_info": {"name": "未明子", "level": 6}}),
        encoding="utf-8",
    )
    (root / "2026-08-02 - 测试视频 [BV17x411w7KC].info.json").write_text(
        json.dumps({"id": "BV17x411w7KC", "title": "测试视频", "upload_date": "20260802"}),
        encoding="utf-8",
    )
    (root / "2026-08-02 - 测试视频 [BV17x411w7KC].ai-zh.srt").write_text(
        "1\n00:00:00,000 --> 00:00:02,000\n闭环要件核心观点\n",
        encoding="utf-8",
    )
    (root / "2026-08-02 - 测试视频 [BV17x411w7KC].comments.json").write_text(
        json.dumps(
            {
                "oid": "170001",
                "type": 1,
                "pinned": [],
                "up_replied": [],
                "top": [
                    {
                        "rpid": 55,
                        "ctime": 1700000000,
                        "like": 5,
                        "member": {"mid": 1, "uname": "用户"},
                        "content": {"message": "非常认同闭环要件"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "targets:\n"
        "  - id: bili_demo\n"
        "    platform: bilibili\n"
        "    source: https://space.bilibili.com/23191782\n"
        "    enabled: true\n",
        encoding="utf-8",
    )

    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        rebuilt = rebuild_target_from_disk(db, target)
        assert rebuilt["profiles"] == 1
        assert rebuilt["videos"] == 1
        assert rebuilt["comments"] == 1

    state = StateStore(target.state_dir)
    state.append_archive_entries(target.id, ["bilibili BV17x411w7KC"])
    state.record_failure(target_id=target.id, platform="bilibili", url="other", error="offline")
    progress = {p: p.read_bytes() for p in (state.archive_path(target.id), state.failed_file)}
    runner = CliRunner()
    res_rebuild = runner.invoke(app, ["db", "rebuild", "-c", str(cfg_file), "--reset"])
    assert res_rebuild.exit_code == 0, res_rebuild.output
    assert all(p.read_bytes() == data for p, data in progress.items())

    res_stats = runner.invoke(app, ["db", "stats", "-c", str(cfg_file)])
    assert res_stats.exit_code == 0, res_stats.output
    assert "videos" in res_stats.output

    res_search = runner.invoke(app, ["search", "闭环要件", "-c", str(cfg_file)])
    assert res_search.exit_code == 0, res_search.output
    assert "闭环要件" in res_search.output


@pytest.mark.parametrize("info", [{}, {"_type": "playlist", "id": "PL123"}, {"entries": [], "id": "PL123"}])
def test_unusable_video_metadata_leaves_subtitle_independent(tmp_path: Path, info: dict) -> None:
    cfg = AppConfig(targets=[TargetConfig(id="demo", source="42")])
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    root = target.download_dir
    root.mkdir(parents=True)
    (root / "A.info.json").write_text(json.dumps(info), encoding="utf-8")
    (root / "A.zh.srt").write_text("独立字幕", encoding="utf-8")
    errors = []
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        counts = rebuild_target_from_disk(db, target, errors=errors)
        assert counts["videos"] == 0 and counts["subtitles"] == 1
        hit, = db.search("独立字幕", kinds={"subtitle"})
        assert hit.local_path == "A.zh.srt" and not hit.source_url
        if info:
            assert not errors
        else:
            assert len(errors) == 1 and "A.info.json" in errors[0]


@pytest.mark.parametrize(("carrier", "comment", "kind", "rtype", "valid"), [
    ("A.info.json", "A.comments.json", "video", 1, {"id": "A"}),
    ("dynamics/1/dynamic.json", "dynamics/1/comments.json", "dynamic", 17, {"id_str": "1"}),
    ("articles/1/article.json", "articles/1/comments.json", "article", 12, {"cv_id": "1"}),
])
def test_comments_indexed_once_even_with_damaged_carrier(
    tmp_path: Path, carrier: str, comment: str, kind: str, rtype: int, valid: dict,
) -> None:
    cfg = AppConfig(targets=[TargetConfig(id="demo", source="42")])
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    path = target.download_dir / carrier
    path.parent.mkdir(parents=True)
    bundle = {
        "type": rtype, "oid": "45", "carrier_kind": kind, "carrier_title": "sample",
        "source_url": "https://example.com/item", "up_uid": 42,
        "top": [{"rpid": 1, "content": {"message": "独立评论"}}],
    }
    (target.download_dir / comment).write_text(json.dumps(bundle), encoding="utf-8")
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        for data in ("{", json.dumps(valid)):
            path.write_text(data, encoding="utf-8")
            errors = []
            counts = rebuild_target_from_disk(db, target, errors=errors)
            assert counts["comments"] == 1
            hit, = db.search("独立评论", kinds={"comment"})
            assert hit.local_path == comment and hit.source_url == bundle["source_url"]
            if data == "{":
                assert len(errors) == 1 and str(path) in errors[0]
            else:
                assert not errors


def test_independent_files_survive_rebuild(tmp_path: Path) -> None:
    cfg = AppConfig(targets=[TargetConfig(id="demo", source="42")])
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    root = target.download_dir
    (root / "group").mkdir(parents=True)
    (root / "comments").mkdir()
    zh = root / "group/sample.zh.srt"
    en = root / "group/sample.en.vtt"
    zh.write_text("中文关键词", encoding="utf-8")
    en.write_text("WEBVTT\nEnglishKeyword", encoding="utf-8")
    bundle = {
        "type": 17, "oid": "45", "carrier_kind": "dynamic", "carrier_title": "sample",
        "source_url": "https://t.bilibili.com/123", "up_uid": 42,
        "top": [{"rpid": 1, "content": {"message": "评论内容"},
                 "replies": [{"rpid": 2, "content": {"message": "回复内容"}}]}],
    }
    comment = root / "comments/17-45.json"
    comment.write_text(json.dumps(bundle), encoding="utf-8")
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        for path in (zh, en, zh):
            assert index_subtitle_file(db, target, path)
        db.upsert_comments(
            target_id=target.id, carrier_kind="dynamic", oid="45", rtype=17,
            carrier_title="sample", source_url=bundle["source_url"], bundle=bundle,
            local_path="comments/17-45.json", up_uid=42,
        )

        def results():
            hits = []
            for query, path in (("关键词", zh), ("EnglishKeyword", en), ("评论", comment), ("回复", comment)):
                kind = "comment" if path == comment else "subtitle"
                hit, = db.search(query, target_id=target.id, kinds={kind})
                assert root / hit.local_path == path
                assert hit.source_url == (bundle["source_url"] if path == comment else "")
                assert not db.search(query, target_id="other")
                assert not db.search(query, kinds={"video"})
                hits.append(hit)
            return hits

        expected = results()
        assert len(db.search("sample", kinds={"subtitle"})) == 2
        db.reset()
        assert rebuild_target_from_disk(db, target)["subtitles"] == 2
        assert results() == expected
        db.upsert_video(target_id="other", platform="youtube", info={"id": "untouched"})
        assert rebuild_target_from_disk(db, target)["comments"] == 2
        assert results() == expected
        assert db.search("untouched", target_id="other")
        assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("legacy_v2", [False, True], ids=["v1", "snapshot-identities-v2"])
def test_migrate_old_search_index(tmp_path: Path, legacy_v2: bool) -> None:
    path = tmp_path / "v1.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT, description TEXT)")
        conn.execute("INSERT INTO schema_migrations VALUES (1, '', '')")
        if legacy_v2:
            conn.execute("INSERT INTO schema_migrations VALUES (2, '', 'Stable profile snapshot and sync run identities')")
        conn.execute("CREATE TABLE videos(target_id TEXT, video_id TEXT, subtitle_relpath TEXT)")
        conn.execute("INSERT INTO videos VALUES ('demo', 'id', 'legacy.en.srt')")
        conn.execute("""CREATE VIRTUAL TABLE search_fts USING fts5(
            target_id UNINDEXED, kind UNINDEXED, item_id UNINDEXED, display_title UNINDEXED,
            title, body, published_at UNINDEXED, source_url UNINDEXED, tokenize='trigram')""")
        conn.execute("INSERT INTO search_fts VALUES ('demo','video','id','test','test','legacy','','')")
        conn.execute("INSERT INTO search_fts VALUES ('demo','subtitle','id','test','test','english','','')")
    with ArchiveDB(path) as migrated:
        assert migrated.search("english")[0].local_path == "legacy.en.srt"
    with ArchiveDB(path) as db:
        old, = db.search("english")
        assert old.local_path == "legacy.en.srt"
        assert old.item_id == "id"

        cfg = AppConfig(targets=[TargetConfig(id="demo", source="42")])
        target = resolve_target(cfg, cfg.targets[0], tmp_path)
        root = target.download_dir
        root.mkdir(parents=True)
        (root / "legacy.info.json").write_text(json.dumps({"id": "id"}), encoding="utf-8")
        for lang in ("en", "fr"):
            path = root / f"legacy.{lang}.srt"
            path.write_text("updated", encoding="utf-8")
            assert index_subtitle_file(db, target, path)
        assert not db.search("english")
        assert sorted((h.item_id, h.local_path) for h in db.search("updated")) == [
            ("id", "legacy.en.srt"), ("id", "legacy.fr.srt"),
        ]
        hit, = db.search("legacy", kinds={"video"})
        assert hit.item_id == "id"
        assert hit.local_path == ""
