from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from biliyt.bilibili.archiver import BilibiliArchiver
from biliyt.bilibili.client import BilibiliApiError, BilibiliRiskControlError
from biliyt.config import (
    AppConfig,
    BilibiliArchiveConfig,
    CommentArchiveConfig,
    PlatformConfig,
    TargetConfig,
    resolve_target,
)
from biliyt.db import ArchiveDB
from biliyt.downloader import SyncEngine
from biliyt.platform import Platform
from biliyt.state import FailedRecord, StateStore


def test_collection_members_preserve_preview_order_and_shared_videos(tmp_path: Path) -> None:
    preview = [{"aid": 2, "title": "preview"}]
    class Lists(_FakeBilibiliClient):
        def get_collections(self, uid, **kwargs):
            return {"items_lists": {
                "seasons_list": [{"meta": {"season_id": 7, "total": 3}, "archives": preview}],
                "series_list": [{"meta": {"series_id": 7, "total": 1}}],
            }}

        def get_collection_page(self, uid, kind, list_id, *, pn):
            assert list_id == 7
            if kind == "series":
                return {"page": {"num": 1, "total": 1}, "archives": [{"aid": 1, "bvid": "BV1"}]}
            ids = [2, 1] if pn == 1 else [1, 3]
            return {"page": {"page_num": pn, "total": 3},
                    "archives": [{"aid": i, "bvid": f"BV{i}", "title": str(i)} for i in ids]}

    target = _make_target(tmp_path)
    target.archive.collection_members = True
    archiver = BilibiliArchiver(StateStore(target.state_dir))
    result = archiver.sync_profile(target, Lists(), 23191782)
    assert result.saved == 1 and not result.failed
    profile = target.download_dir / "profile"
    season, series = json.loads((profile / "collections.json").read_bytes())
    assert season["archives"] == preview
    assert [r["aid"] for r in season["members"]] == [2, 1, 3]
    assert [r["aid"] for r in series["members"]] == [1]
    assert json.loads((profile / "profile.json").read_bytes())["collections"] == [season, series]


def test_incomplete_members_keep_previous_profile(tmp_path: Path) -> None:
    class Missing(_FakeBilibiliClient):
        def get_collection_page(self, uid, kind, list_id, *, pn):
            assert pn <= 2
            return {"page": {"total": 5}, "archives": [{"aid": 1, "bvid": "BV1"}]}

    target = _make_target(tmp_path)
    archiver = BilibiliArchiver(StateStore(target.state_dir))
    assert archiver.sync_profile(target, _FakeBilibiliClient(), 23191782).saved
    file = target.download_dir / "profile/collections.json"
    old = file.read_bytes()
    target.archive.collection_members = True
    result = archiver.sync_profile(target, Missing(), 23191782)
    assert result.failed and not result.saved
    assert file.read_bytes() == old


def test_profile_paginates_overlapping_collections(tmp_path: Path) -> None:
    class Pages(_FakeBilibiliClient):
        def get_collections(self, uid, *, page_num=1, page_size=20):
            assert page_num in (1, 2)
            return {"items_lists": {
                "page": {"total": 3, "page_num": page_num, "page_size": 2},
                "seasons_list": [{"meta": {"season_id": 1}}] if page_num == 1 else [],
                "series_list": [{"meta": {"series_id": i}} for i in range(1, page_num + 1)],
            }}

    target = _make_target(tmp_path)
    archiver = BilibiliArchiver(StateStore(target.state_dir))
    result = archiver.sync_profile(target, Pages(), 23191782)
    assert result.saved == 1 and not result.failed
    profile = target.download_dir / "profile"
    rows = json.loads((profile / "collections.json").read_text(encoding="utf8"))
    assert rows == json.loads((profile / "profile.json").read_text(encoding="utf8"))["collections"]
    assert [r["meta"] for r in rows] == [{"season_id": 1}, {"series_id": 1}, {"series_id": 2}]


@pytest.mark.parametrize("failure", ["404", "missing", "stalled"])
def test_broken_collections_do_not_erase_previous_profile(tmp_path: Path, failure: str) -> None:
    class Bad(_FakeBilibiliClient):
        def get_collections(self, uid, *, page_num=1, page_size=20):
            if failure == "404":
                raise BilibiliApiError("HTTP 404", http_status=404)
            if failure == "missing":
                return {}
            assert page_num <= 2
            return {"items_lists": {"page": {"total": 2, "page_size": 1},
                                    "series_list": [{"meta": {"series_id": 1}}]}}

    target = _make_target(tmp_path)
    archiver = BilibiliArchiver(StateStore(target.state_dir))
    assert archiver.sync_profile(target, _FakeBilibiliClient(), 23191782).saved == 1
    profile = target.download_dir / "profile"
    before = {p: p.read_bytes() for p in profile.glob("*.*") if p.is_file()}
    result = archiver.sync_profile(target, Bad(), 23191782)
    assert result.failed == 1 and not result.saved
    assert before and all(p.read_bytes() == raw for p, raw in before.items())


class _FakeBilibiliClient:
    """In-memory stub of BilibiliWebClient for offline archiver unit tests."""

    def __init__(self) -> None:
        self.dynamic_pages_called = 0
        self.sub_reply_calls: list[int | str] = []
        self.fail_on_comments = False

    def __enter__(self) -> _FakeBilibiliClient:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def get_user_info(self, uid: int) -> dict[str, Any]:
        return {
            "mid": uid,
            "name": "测试UP",
            "sign": "测试简介",
            "level": 6,
            "face": "https://i0.hdslb.com/bfs/face/avatar.jpg",
            "top_photo": "https://i0.hdslb.com/bfs/space/banner.jpg",
        }

    def get_relation_stat(self, uid: int) -> dict[str, Any]:
        return {"follower": 12345, "following": 10}

    def get_upstat(self, uid: int) -> dict[str, Any]:
        return {"archive": {"view": 99999}, "likes": 8888}

    def get_collections(self, uid: int) -> dict[str, Any]:
        return {
            "items_lists": {
                "seasons_list": [{"meta": {"name": "合集一", "total": 5, "season_id": 10}}]
            }
        }

    def get_videos_page(self, uid: int, *, pn: int = 1, ps: int = 30) -> dict[str, Any]:
        return {"list": {"vlist": []}}

    def get_dynamics_page(self, uid: int, *, offset: str = "") -> dict[str, Any]:
        self.dynamic_pages_called += 1
        if offset == "":
            return {
                "has_more": True,
                "offset": "page2",
                "items": [
                    {
                        "id_str": "dyn_pinned",
                        "type": "DYNAMIC_TYPE_WORD",
                        "basic": {"comment_id_str": "dyn_pinned", "comment_type": 17},
                        "modules": {
                            "module_tag": {"text": "置顶"},
                            "module_author": {"name": "测试UP", "pub_ts": 1700000000},
                            "module_stat": {"like": {"count": 10}, "comment": {"count": 2}, "forward": {"count": 1}},
                            "module_dynamic": {"desc": {"text": "置顶动态"}},
                        },
                    },
                    {
                        "id_str": "dyn_2",
                        "type": "DYNAMIC_TYPE_DRAW",
                        "basic": {"comment_id_str": "2002", "comment_type": 11},
                        "modules": {
                            "module_author": {"name": "测试UP", "pub_ts": 1700000100},
                            "module_stat": {"like": {"count": 20}, "comment": {"count": 3}, "forward": {"count": 0}},
                            "module_dynamic": {
                                "desc": {"text": "最新动态"},
                                "major": {"draw": {"items": [{"src": "https://i0.hdslb.com/bfs/dyn/img1.jpg"}]}},
                            },
                        },
                    },
                    {
                        "id_str": "dyn_1",
                        "type": "DYNAMIC_TYPE_WORD",
                        "basic": {"comment_id_str": "dyn_1", "comment_type": 17},
                        "modules": {
                            "module_author": {"name": "测试UP", "pub_ts": 1700000050},
                            "module_stat": {"like": {"count": 5}, "comment": {"count": 1}, "forward": {"count": 0}},
                            "module_dynamic": {"desc": {"text": "旧动态1"}},
                        },
                    },
                ],
            }
        return {
            "has_more": False,
            "offset": "",
            "items": [
                {
                    "id_str": "dyn_0",
                    "type": "DYNAMIC_TYPE_WORD",
                    "basic": {"comment_id_str": "dyn_0", "comment_type": 17},
                    "modules": {
                        "module_author": {"name": "测试UP", "pub_ts": 1699999000},
                        "module_stat": {"like": {"count": 1}, "comment": {"count": 0}, "forward": {"count": 0}},
                        "module_dynamic": {"desc": {"text": "更早动态"}},
                    },
                }
            ],
        }

    def get_articles_page(self, uid: int, *, pn: int = 1, ps: int = 30) -> dict[str, Any]:
        return {
            "count": 1,
            "articles": [
                {
                    "id": 987654,
                    "title": "深度长文",
                    "author": {"name": "测试UP"},
                    "publish_time": 1700000000,
                    "stats": {"view": 1000, "like": 80, "reply": 15},
                }
            ],
        }

    def get_article_html(self, cv_id: int | str) -> str:
        return '<div id="read-article-holder"><p>专栏正文内容</p><img data-src="//i0.hdslb.com/bfs/art/p1.png" /></div>'

    def get_created_favorites(self, uid: int) -> dict[str, Any]:
        return {"list": [{"id": 777, "title": "参考资料", "media_count": 1}]}

    def get_favorite_resources_page(self, media_id: int, *, pn: int = 1, ps: int = 20) -> dict[str, Any]:
        return {
            "has_more": False,
            "medias": [
                {
                    "bvid": "BV17x411w7KC",
                    "title": "收藏的视频",
                    "upper": {"name": "别人UP"},
                    "duration": 120,
                    "fav_time": 1700000000,
                }
            ],
        }

    def get_replies_main_page(
        self, *, oid: str | int, rtype: int, next_offset: str = "", mode: int = 3
    ) -> dict[str, Any]:
        if self.fail_on_comments:
            raise BilibiliRiskControlError("风控拦截 -352", code=-352)
        return {
            "cursor": {"all_count": 3, "is_end": True, "pagination_reply": {"next_offset": ""}},
            "top": {
                "upper": {
                    "rpid": 100,
                    "ctime": 1700000000,
                    "like": 88,
                    "rcount": 0,
                    "member": {"mid": 23191782, "uname": "测试UP"},
                    "content": {"message": "置顶勘误"},
                    "replies": [],
                }
            },
            "replies": [
                {
                    "rpid": 100,  # duplicate of pinned -> must be deduped from top
                    "ctime": 1700000000,
                    "like": 88,
                    "member": {"mid": 23191782, "uname": "测试UP"},
                    "content": {"message": "置顶勘误"},
                    "replies": [],
                },
                {
                    "rpid": 200,
                    "ctime": 1700000100,
                    "like": 55,
                    "rcount": 2,
                    "up_action": {"reply": True},
                    "member": {"mid": 88888, "uname": "粉丝甲"},
                    "content": {"message": "这里有个问题"},
                    "replies": [],
                },
                {
                    "rpid": 300,
                    "ctime": 1700000200,
                    "like": 20,
                    "rcount": 0,
                    "up_action": {"reply": False},
                    "member": {"mid": 99999, "uname": "粉丝乙"},
                    "content": {"message": "普通热评"},
                    "replies": [],
                },
            ],
        }

    def get_sub_replies_page(
        self, *, oid: str | int, rtype: int, root_rpid: int | str, pn: int = 1, ps: int = 20
    ) -> dict[str, Any]:
        self.sub_reply_calls.append(root_rpid)
        return {
            "replies": [
                {
                    "rpid": 201,
                    "ctime": 1700000150,
                    "like": 30,
                    "member": {"mid": 23191782, "uname": "测试UP"},
                    "content": {"message": "UP主亲自回复"},
                }
            ]
        }

    def download_binary(self, url: str, *, referer: str | None = None) -> tuple[bytes, str]:
        return b"FAKEIMAGEBYTES", "image/jpeg"


def _make_target(tmp_path: Path) -> Any:
    cfg = AppConfig(
        platforms={
            Platform.BILIBILI: PlatformConfig(
                js_runtime=None,
                archive=BilibiliArchiveConfig(
                    profile=True,
                    videos=True,
                    dynamics=True,
                    articles=True,
                    favorites=True,
                    dynamics_limit=50,
                    articles_limit=50,
                    api_sleep_min=0.0,
                    api_sleep_max=0.0,
                    comments=CommentArchiveConfig(enabled=True, top_n=50),
                ),
            )
        },
        targets=[
            TargetConfig(
                id="bili_test",
                name="测试UP",
                platform=Platform.BILIBILI,
                source="https://space.bilibili.com/23191782",
                enabled=True,
            )
        ],
    )
    return resolve_target(cfg, cfg.targets[0], tmp_path)


def test_closed_comment_retry_and_error_isolation(tmp_path: Path) -> None:
    class Client(_FakeBilibiliClient):
        code = 12003

        def get_replies_main_page(self, **kwargs):
            raise BilibiliApiError("评论接口返回错误", code=self.code)

    target = _make_target(tmp_path)
    target.archive.comments.targets = ["videos"]
    target.download_dir.mkdir(parents=True)
    (target.download_dir / "v.info.json").write_text('{"id":"BV17x411w7KC"}')
    state = StateStore(target.state_dir)
    client = Client()
    archiver = BilibiliArchiver(state, client_factory=lambda _: client)
    engine = SyncEngine(state, bili_archiver=archiver)
    summary = engine.sync_target(target, only={"comments"})
    assert summary.failed == 1 and len(state.load_failed()) == 1
    client.code = 12061
    [result] = engine.retry_failed({target.id: target})
    assert (result.failed, result.downloaded, result.filtered_out) == (0, 0, 1)
    assert not state.load_failed()
    summary = engine.sync_target(target, only={"comments"})
    assert summary.module_stats["comments"]["closed"] == 1
    assert summary.filtered_out == 1 and not summary.failed and not summary.errors
    assert not state.load_failed()


def test_archive_config_three_layer_merge(tmp_path: Path) -> None:
    cfg = AppConfig(
        platforms={
            Platform.BILIBILI: PlatformConfig(
                js_runtime=None,
                archive=BilibiliArchiveConfig(
                    profile=True,
                    dynamics=True,
                    comments=CommentArchiveConfig(enabled=True, top_n=50),
                ),
            )
        },
        targets=[
            TargetConfig(
                id="bili_override",
                source="23191782",
                archive=BilibiliArchiveConfig(
                    articles=True,
                    comments=CommentArchiveConfig(top_n=25),
                ),
            )
        ],
    )
    resolved = resolve_target(cfg, cfg.targets[0], tmp_path)
    assert resolved.archive.profile is True
    assert resolved.archive.dynamics is True
    assert resolved.archive.articles is True
    # Nested comments.enabled preserved from platform while top_n overridden by target
    assert resolved.archive.comments.enabled is True
    assert resolved.archive.comments.top_n == 25


def test_full_archiver_pipeline_and_idempotency(tmp_path: Path) -> None:
    target = _make_target(tmp_path)
    state = StateStore(target.state_dir)

    # Pre-seed one downloaded video .info.json so comment discovery picks up video + dynamic + article
    target.download_dir.mkdir(parents=True, exist_ok=True)
    (target.download_dir / "2026-08-02 - 示例视频 [BV17x411w7KC].info.json").write_text(
        json.dumps({"id": "BV17x411w7KC", "title": "示例视频"}),
        encoding="utf-8",
    )

    fake_client = _FakeBilibiliClient()
    archiver = BilibiliArchiver(state, client_factory=lambda _: fake_client)

    # First full sync
    res1 = archiver.sync_all(target, full=True)
    assert res1["profile"].saved == 1
    assert res1["favorites"].saved == 1
    assert res1["articles"].saved == 1
    assert res1["dynamics"].saved == 4
    # 1 video + 4 dynamics + 1 article = 6 comment carriers
    assert res1["comments"].saved == 6

    # Check output files on disk
    assert (target.download_dir / "profile" / "profile.md").exists()
    assert (target.download_dir / "profile" / "collections.json").exists()
    assert (target.download_dir / "favorites" / "index.md").exists()
    assert list((target.download_dir / "favorites").glob("*.mp4")) == []
    article, = (target.download_dir / "articles").glob("*/article.md")
    assert "专栏正文内容" in article.read_text(encoding="utf-8")
    dynamics = (target.download_dir / "dynamics").glob("*/dynamic.md")
    assert any("最新动态" in path.read_text(encoding="utf-8") for path in dynamics)

    # Verify video comment bundle has pinned + UP reply enriched + deduped top
    v_cmt_path = target.download_dir / "2026-08-02 - 示例视频 [BV17x411w7KC].comments.json"
    assert v_cmt_path.exists()
    bundle = json.loads(v_cmt_path.read_text(encoding="utf-8"))
    assert len(bundle["pinned"]) == 1
    assert len(bundle["up_replied"]) == 1
    assert bundle["up_replied"][0]["replies"][0]["content"]["message"] == "UP主亲自回复"
    # rpid 100 was deduped from top -> 200 and 300 remain
    assert [r["rpid"] for r in bundle["top"]] == [200, 300]
    assert 200 in fake_client.sub_reply_calls

    # Second incremental sync -> must save 0 new dynamics/articles/comments and early-stop page 1
    fake_client.dynamic_pages_called = 0
    res2 = archiver.sync_all(target, only={"dynamics", "articles", "comments"}, full=False)
    assert res2["dynamics"].saved == 0
    assert fake_client.dynamic_pages_called == 1  # early stop before page 2!
    assert res2["articles"].saved == 0
    assert res2["comments"].saved == 0


def test_archiver_handles_risk_control_gracefully(tmp_path: Path) -> None:
    target = _make_target(tmp_path)
    state = StateStore(target.state_dir)
    target.download_dir.mkdir(parents=True, exist_ok=True)
    (target.download_dir / "2026-08-02 - 示例视频 [BV17x411w7KC].info.json").write_text(
        json.dumps({"id": "BV17x411w7KC", "title": "示例视频"}),
        encoding="utf-8",
    )

    fake_client = _FakeBilibiliClient()
    fake_client.fail_on_comments = True
    archiver = BilibiliArchiver(state, client_factory=lambda _: fake_client)

    res = archiver.sync_all(target, only={"profile", "comments"})
    assert res["profile"].saved == 1
    assert "circuit_breaker" in res
    assert res["circuit_breaker"].failed == 1


def test_articles_early_stop_and_full_batch_limit(tmp_path: Path) -> None:
    target = _make_target(tmp_path)
    state = StateStore(target.state_dir)

    class _PagedArticlesClient(_FakeBilibiliClient):
        def __init__(self) -> None:
            super().__init__()
            self.article_pages_called: list[int] = []

        def get_articles_page(self, uid: int, *, pn: int = 1, ps: int = 30) -> dict[str, Any]:
            self.article_pages_called.append(pn)
            all_items = [
                {
                    "id": 1000 + i,
                    "title": f"专栏 {i}",
                    "author": {"name": "测试UP"},
                    "publish_time": 1700000000 - i * 100,
                    "stats": {"view": 100, "like": 10, "reply": 1},
                }
                for i in range(4)
            ]
            # Simulate 2 items per page even though ps=30 by returning 30-like page boundary or full 2-page mock
            if pn == 1:
                return {"count": 32, "articles": all_items[:2] + [{} for _ in range(28)]}
            return {"count": 32, "articles": all_items[2:]}

    client = _PagedArticlesClient()
    archiver = BilibiliArchiver(state, client_factory=lambda _: client)

    # Batch 1: --full --limit 2 saves first 2 articles
    r1 = archiver.sync_all(target, only={"articles"}, full=True, limit_override=2)
    assert r1["articles"].saved == 2
    assert state.read_namespace_archive(target.id, "articles") == {"cv1000", "cv1001"}

    # Incremental sync now hits 2 consecutive archived items on page 1 -> early stops before page 2!
    client.article_pages_called.clear()
    r_inc = archiver.sync_all(target, only={"articles"}, full=False)
    assert r_inc["articles"].saved == 0
    assert client.article_pages_called == [1]

    # Batch 2: --full --limit 2 skips page 1's 2 archived items and saves page 2's 2 items
    client.article_pages_called.clear()
    r2 = archiver.sync_all(target, only={"articles"}, full=True, limit_override=2)
    assert r2["articles"].already_archived == 2
    assert r2["articles"].saved == 2
    assert state.read_namespace_archive(target.id, "articles") == {"cv1000", "cv1001", "cv1002", "cv1003"}


def test_dynamics_full_batch_limit(tmp_path: Path) -> None:
    target = _make_target(tmp_path)
    state = StateStore(target.state_dir)
    client = _FakeBilibiliClient()
    archiver = BilibiliArchiver(state, client_factory=lambda _: client)

    # 4 dynamics total across 2 pages -> backfill 2 at a time with full=True, limit_override=2
    r1 = archiver.sync_all(target, only={"dynamics"}, full=True, limit_override=2)
    assert r1["dynamics"].saved == 2

    r2 = archiver.sync_all(target, only={"dynamics"}, full=True, limit_override=2)
    assert r2["dynamics"].saved == 2
    assert state.count_namespace_archive(target.id, "dynamics") == 4


def test_favorites_fingerprint_skips_unchanged_and_resyncs_on_change(tmp_path: Path) -> None:
    target = _make_target(tmp_path)
    state = StateStore(target.state_dir)

    class _FavClient(_FakeBilibiliClient):
        def __init__(self) -> None:
            super().__init__()
            self.media_count = 1
            self.resource_calls = 0

        def get_created_favorites(self, uid: int) -> dict[str, Any]:
            return {"list": [{"id": 777, "title": "参考资料", "media_count": self.media_count, "mtime": 1700000000}]}

        def get_favorite_resources_page(self, media_id: int, *, pn: int = 1, ps: int = 20) -> dict[str, Any]:
            self.resource_calls += 1
            return super().get_favorite_resources_page(media_id, pn=pn, ps=ps)

    client = _FavClient()
    archiver = BilibiliArchiver(state, client_factory=lambda _: client)

    # First sync fetches folder pages
    r1 = archiver.sync_all(target, only={"favorites"}, full=False)
    assert r1["favorites"].saved == 1
    assert client.resource_calls == 1

    # Second incremental sync with unchanged count/mtime skips pagination
    r2 = archiver.sync_all(target, only={"favorites"}, full=False)
    assert r2["favorites"].saved == 0
    assert r2["favorites"].already_archived == 1
    assert client.resource_calls == 1

    # Full sync forces re-fetch even if unchanged
    r_full = archiver.sync_all(target, only={"favorites"}, full=True)
    assert r_full["favorites"].saved == 1
    assert client.resource_calls == 2

    # Changing media_count triggers incremental re-sync
    client.media_count = 2
    r3 = archiver.sync_all(target, only={"favorites"}, full=False)
    assert r3["favorites"].saved == 1
    assert client.resource_calls == 3


def test_comments_recent_refresh_window_and_retry_writes_sqlite(tmp_path: Path) -> None:
    cfg = AppConfig(
        paths={"download_dir": str(tmp_path / "dl"), "state_dir": str(tmp_path / "state")},
        targets=[
            TargetConfig(
                id="bili_cmt",
                source="23191782",
                archive=BilibiliArchiveConfig(
                    comments=CommentArchiveConfig(
                        enabled=True,
                        targets=["videos"],
                        top_n=10,
                        refresh_recent_days=7,
                    )
                ),
            )
        ],
    )
    target = resolve_target(cfg, cfg.targets[0], tmp_path)
    state = StateStore(target.state_dir)
    target.download_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc)
    recent_ts = int((now - timedelta(days=2)).timestamp())
    old_ts = int((now - timedelta(days=30)).timestamp())

    # Two videos: BV17x411w7KC (recent) and BV1xx411c7mD (old)
    (target.download_dir / "2026-11-22 - 近期视频 [BV17x411w7KC].info.json").write_text(
        json.dumps({"id": "BV17x411w7KC", "title": "近期视频", "timestamp": recent_ts}),
        encoding="utf-8",
    )
    (target.download_dir / "2026-10-20 - 历史视频 [BV1xx411c7mD].info.json").write_text(
        json.dumps({"id": "BV1xx411c7mD", "title": "历史视频", "timestamp": old_ts}),
        encoding="utf-8",
    )

    client = _FakeBilibiliClient()
    archiver = BilibiliArchiver(state, client_factory=lambda _: client)

    # Test --full --limit 1 fetches only 1 carrier
    r_batch = archiver.sync_all(target, only={"comments"}, full=True, limit_override=1)
    assert r_batch["comments"].saved == 1

    # Fetch remaining carrier
    r_rest = archiver.sync_all(target, only={"comments"}, full=True)
    assert r_rest["comments"].saved == 1

    # Immediate re-sync: both inside 12h cooldown -> 0 saved
    r_cool = archiver.sync_all(target, only={"comments"}, full=False)
    assert r_cool["comments"].saved == 0
    assert r_cool["comments"].already_archived == 2

    # Backdate archive timestamps to 24h ago: only the recent video (2d old <= 7d) refreshes
    stale_iso = (now - timedelta(hours=24)).replace(microsecond=0).isoformat()
    for key in list(state.read_namespace_archive(target.id, "comments")):
        state.append_namespace_archive(target.id, "comments", key, meta=stale_iso, update_meta=True)

    r_win = archiver.sync_all(target, only={"comments"}, full=False)
    assert r_win["comments"].saved == 1
    assert r_win["comments"].already_archived == 1

    # Verify retry_failed_item for comment writes to SQLite as well
    with ArchiveDB(state.state_dir / "biliyt.db") as db:
        db.reset()
        assert db.stats()["counts"]["comments"] == 0

    retry_rec = FailedRecord(
        target_id=target.id,
        platform="bilibili",
        url="https://www.bilibili.com/video/BV17x411w7KC",
        video_id="video:170001",
        title="评论: 近期视频",
        error="timeout",
        item_type="comment",
        extra={
            "carrier_kind": "videos",
            "oid": "170001",
            "rtype": 1,
            "title": "近期视频",
            "json_path": str(target.download_dir / "retry.comments.json"),
            "md_path": str(target.download_dir / "retry.comments.md"),
            "archive_key": "video:170001",
        },
    )
    outcome, detail = archiver.retry_failed_item(target, retry_rec)
    assert outcome == "downloaded", detail
    with ArchiveDB(state.state_dir / "biliyt.db") as db:
        assert db.stats()["counts"]["comments"] >= 3


@pytest.mark.parametrize("banner_source", ["relative", "v2", "protocol_relative"])
def test_profile_sync_normalizes_relative_bfs_top_photo(tmp_path: Path, banner_source: str) -> None:
    downloaded: list[str] = []

    class RelativeBannerClient(_FakeBilibiliClient):
        def get_user_info(self, uid: int) -> dict[str, Any]:
            info = super().get_user_info(uid)
            info["face"] = "//i0.hdslb.com/bfs/face/avatar.jpg"
            info["top_photo"] = {
                "relative": "bfs/space/cb1c3ef50e22.png",
                "v2": "",
                "protocol_relative": "//i0.hdslb.com/bfs/space/cb1c3ef50e22.png",
            }[banner_source]
            info["top_photo_v2"] = {"l_img": "https://i0.hdslb.com/bfs/space/cb1c3ef50e22.png"}
            return info

        def download_binary(self, url: str, *, referer: str | None = None) -> tuple[bytes, str]:
            downloaded.append(url)
            return b"img", "image/png"

    target = _make_target(tmp_path)
    archiver = BilibiliArchiver(StateStore(target.state_dir))
    assert archiver.sync_profile(target, RelativeBannerClient(), 23191782).saved == 1
    assert "https://i0.hdslb.com/bfs/space/cb1c3ef50e22.png" in downloaded
    profile = json.loads((target.download_dir / "profile/profile.json").read_text(encoding="utf-8"))
    assert profile["banner_relpath"] and (target.download_dir / profile["banner_relpath"]).is_file()
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        row = tuple(db._conn.execute("SELECT avatar_relpath, banner_relpath FROM profiles").fetchone())
    assert row == (profile["avatar_relpath"], profile["banner_relpath"])


@pytest.mark.parametrize("failed_module", ["articles", "dynamics"])
def test_full_images_preserve_body_and_retry(tmp_path: Path, failed_module: str) -> None:
    target = _make_target(tmp_path)
    target.archive.download_images = False
    state = StateStore(target.state_dir)
    calls = []

    class Client(_FakeBilibiliClient):
        def download_binary(self, url, **kwargs):
            calls.append(url)
            module = "articles" if "/art/" in url else "dynamics"
            if module == failed_module and calls.count(url) == 1:
                raise OSError("timeout")
            return b"image", "image/png"

    archiver = BilibiliArchiver(state, client_factory=lambda _: Client())
    modules = {"articles", "dynamics"}
    archiver.sync_all(target, only=modules)
    originals = {}
    for module, url in [("articles", "https://i0.hdslb.com/bfs/art/p1.png"),
                        ("dynamics", "https://i0.hdslb.com/bfs/dyn/img1.jpg")]:
        md = next(p for p in (target.download_dir / module).glob("*/*.md") if url in p.read_text("utf-8"))
        md.write_bytes(md.read_bytes() + f"手工编辑 [原图]({url})".encode())
        originals[md] = md.with_suffix(".json").read_bytes()
    target.archive.download_images = True
    archiver.sync_all(target, only=modules, full=True, dry_run=True)
    assert not calls
    assert not list(target.download_dir.rglob("images"))
    result = archiver.sync_all(target, only=modules, full=True)
    assert result[failed_module].failed == 1
    assert sum(s.saved for s in result.values()) == 1
    failure, = state.load_failed()
    assert failure.item_type == failed_module.removesuffix("s")
    engine = SyncEngine(state, bili_archiver=archiver)
    target.archive.download_images = False
    skipped, = engine.retry_failed({target.id: target})
    assert skipped.filtered_out == 1 and skipped.downloaded == 0
    assert state.load_failed() == [failure] and len(calls) == 2
    target.archive.download_images = True
    retried, = engine.retry_failed({target.id: target})
    assert retried.downloaded == 1 and retried.failed == 0
    assert not state.load_failed()
    assert engine.retry_failed({target.id: target}) == []
    assert len(calls) == 3
    for md, original in originals.items():
        assert md.with_suffix(".json").read_bytes() == original
        text = md.read_text("utf-8")
        assert "手工编辑 [原图](https://" in text
        assert "(images/" in text
        assert (md.parent / ("images/" + text.split("(images/")[1].split(")")[0])).is_file()
    assert all(v.saved == 0 for v in archiver.sync_all(target, only=modules, full=True).values())
    assert len(calls) == 3


def test_standalone_comments_dedupe_and_refresh(tmp_path: Path) -> None:
    target = _make_target(tmp_path)
    state = StateStore(target.state_dir)
    calls = []

    class Client(_FakeBilibiliClient):
        def get_videos_page(self, uid, **kwargs):
            video = {"aid": 170001, "bvid": "BV17x411w7KC", "title": "视频"}
            return {"list": {"vlist": [video, video]}}

        def get_replies_main_page(self, **kwargs):
            calls.append((kwargs["rtype"], kwargs["oid"]))
            return super().get_replies_main_page(**kwargs)

        def download_binary(self, *args, **kwargs):
            pytest.fail("unexpected download")

    archiver = BilibiliArchiver(state, client_factory=lambda _: Client())
    result = archiver.sync_all(target, only={"comments"}, full=True)
    assert result["comments"].saved == len(set(calls)) == 6
    assert [p.name for p in target.download_dir.iterdir()] == ["comments"]
    folder = target.download_dir / "comments"
    assert len(list(folder.glob("*.json"))) == len(list(folder.glob("*.md"))) == 6
    video = folder / "1-170001.json"
    bundle = json.loads(video.read_text("utf-8"))
    assert bundle["carrier_kind"] == "video"
    assert bundle["up_replied"][0]["replies"][0]["content"]["message"] == "UP主亲自回复"
    (target.download_dir / "test.info.json").write_text('{"aid":170001}', encoding="utf-8")
    target.archive.comments.targets = ["videos"]
    calls.clear()
    assert archiver.sync_all(target, only={"comments"})["comments"].saved == 0
    assert not calls
    assert archiver.sync_all(target, only={"comments"}, refresh_comments=True)["comments"].saved == 1
    assert len(calls) == 1
    assert not (target.download_dir / "test.comments.json").exists()


def test_comment_feed_failure_keeps_other_sources(tmp_path: Path) -> None:
    target = _make_target(tmp_path)
    target.archive.comments.targets = ["videos", "articles"]
    target.archive.comments.max_sub_replies_per_root = 0

    class Client(_FakeBilibiliClient):
        def get_videos_page(self, uid, **kwargs):
            raise OSError("timeout")

        def get_dynamics_page(self, uid, **kwargs):
            pytest.fail("unselected feed")

    archiver = BilibiliArchiver(StateStore(target.state_dir), client_factory=lambda _: Client())
    stats = archiver.sync_all(target, only={"comments"})["comments"]
    assert stats.saved == stats.failed == 1
    assert "timeout" in stats.errors[0]
    bundle = json.loads((target.download_dir / "comments/12-987654.json").read_text("utf-8"))
    assert not any(r.get("replies") for r in bundle["top"] + bundle["pinned"])


def test_refresh_existing_feeds(tmp_path: Path) -> None:
    target = _make_target(tmp_path)
    state = StateStore(target.state_dir)
    client = _FakeBilibiliClient()
    archiver = BilibiliArchiver(state, client_factory=lambda _: client)
    only = {"articles", "dynamics"}
    archiver.sync_all(target, only=only)
    article = next(target.download_dir.glob("articles/*/article.md"))
    comments = article.with_name("comments.json")
    comments.write_bytes(b"[]")
    images = list(article.parent.glob("images/*"))
    original = client.get_articles_page(1)
    original["articles"][0]["title"] = "newtitle"
    client.get_articles_page = lambda *args, **kwargs: original
    client.get_article_html = lambda _: "<p>newbody</p>"
    target.archive.download_images = False
    for _ in range(2):
        result = archiver.sync_all(target, only=only, refresh_existing=True)
        assert result["articles"].saved == 1
        assert result["dynamics"].saved == 4
        assert list(target.download_dir.glob("articles/*/article.md")) == [article]
        assert "newbody" in article.read_text(encoding="utf8")
        assert comments.read_bytes() == b"[]"
        assert images and all(path.is_file() for path in images)
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        assert db.search("newbody")
    old = {p: p.read_bytes() for p in (article, article.with_suffix(".json"))}
    client.get_article_html = lambda _: "risk-captcha"
    assert archiver.sync_articles(target, client, 1, refresh_existing=True).failed == 1
    assert all(path.read_bytes() == data for path, data in old.items())
    assert not state.load_failed()


def test_refresh_video_metadata_without_downloads(tmp_path: Path) -> None:
    from biliyt.downloader import SyncEngine

    target = _make_target(tmp_path)
    target.archive.videos = False
    target.filters.recent_limit = 3
    target.download_dir.mkdir(parents=True)
    path = target.download_dir / "old.info.json"
    path.write_text('{"id":"BV1","title":"old","tags":["kept"]}', encoding="utf8")
    untouched = path.with_name("other.info.json")
    untouched.write_bytes(b'{"id":"BV2"}')
    state = StateStore(target.state_dir)
    client = _FakeBilibiliClient()
    client.get_videos_page = lambda *args, **kwargs: {
        "list": {"vlist": [{"bvid": v} for v in ("BV3", "BV1", "BV1", "BV2")]}
    }
    view = {"bvid": "BV1", "title": "newvideo", "stat": {"view": 42}}
    client.get_video_view = lambda _: view
    engine = SyncEngine(state, ydl_factory=lambda _: pytest.fail("unexpected yt-dlp"),
                        bili_archiver=BilibiliArchiver(state, client_factory=lambda _: client))
    options = {"only": {"videos"}, "refresh_existing": True}
    assert not engine.sync_target(target, dry_run=True, **options).downloaded
    assert json.loads(path.read_bytes())["title"] == "old"
    for _ in range(2):
        result = engine.sync_target(target, **options)
        assert result.downloaded == 1 and not result.failed
        assert json.loads(path.read_bytes()) == {
            "id": "BV1", "title": "newvideo", "tags": ["kept"], "view_count": 42,
        }
        assert untouched.read_bytes() == b'{"id":"BV2"}'
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        assert db.search("newvideo")
    old = path.read_bytes()
    view.clear()
    assert engine.sync_target(target, **options).failed == 1
    assert old == path.read_bytes()
    assert not state.read_archive_entries(target.id)


def test_refresh_rolls_back_pair_on_replace_failure(tmp_path, monkeypatch):
    from biliyt.bilibili.archiver import _refresh_files

    md, raw = tmp_path / "article.md", tmp_path / "article.json"
    md.write_bytes(b"old")
    raw.write_bytes(b"{}")
    replace = Path.replace

    def fail_second(path, dest):
        if dest == raw:
            raise OSError("write failed")
        return replace(path, dest)

    monkeypatch.setattr(Path, "replace", fail_second)
    with pytest.raises(OSError):
        _refresh_files({md: "new", raw: '{"id": 1}'})
    assert md.read_bytes() == b"old" and raw.read_bytes() == b"{}"
    assert set(tmp_path.iterdir()) == {md, raw}
