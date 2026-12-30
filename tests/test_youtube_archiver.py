"""Offline YouTube comment tests. Exercise yt-dlp's real comment traversal on fixture pages."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeIE

from biliyt.config import AppConfig, TargetConfig, resolve_target
from biliyt.db import ArchiveDB
from biliyt.downloader import SyncEngine
from biliyt.state import StateStore
from biliyt.youtube import retry_youtube, sync_youtube
from biliyt.youtube.comments import curate

REAL_COMMENTS = YoutubeIE._get_comments
REAL_RESPONSE = YoutubeIE._extract_response
CHANNEL = "UC" + "a" * 22
VID = "demoVideo01"
SECOND = "demoVideo02"


def entry(key, parent="root", **extra):
    return dict(id=key, parent=parent, text=key, **extra)


class Offline(YoutubeDL):
    def urlopen(self, *a, **kw):
        pytest.fail("network")

    def extract_info(self, url, download, **kwargs):
        assert self.params["extract_flat"] and not download
        return {"channel_id": CHANNEL, "entries": [{"id": VID}, {"id": VID}, {"id": SECOND}]}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    target = resolve_target(AppConfig(), TargetConfig(id="sample", source=CHANNEL), tmp_path)
    target.rate_limit.sleep_requests = 0
    target.archive.comments.enabled = True
    state = StateStore(target.state_dir)
    state.append_archive_entries(target.id, ["youtube " + VID, "bilibili " + SECOND])
    engine = SyncEngine(state, ydl_factory=Offline, sleeper=lambda _: None)
    case = dict(rows=[entry("a"), entry("b", "a")], owner=CHANNEL, reported=2, calls=[], sort="top comments")

    def response(self, *, item_id, ep, query, **kwargs):
        assert ep == "next" and query == {"videoId": item_id}
        case["calls"].append(item_id)
        if case.get("error"):
            raise RuntimeError(case["error"])
        items = [
            {"videoPrimaryInfoRenderer": {"title": {"simpleText": "标题"}}},
            {
                "videoSecondaryInfoRenderer": {
                    "owner": {
                        "videoOwnerRenderer": {"navigationEndpoint": {"browseEndpoint": {"browseId": case["owner"]}}}
                    }
                }
            },
            {
                "itemSectionRenderer": {
                    "sectionIdentifier": "comment-item-section",
                    "contents": [
                        {"commentsEntryPointHeaderRenderer": {"commentCount": {"simpleText": str(case["reported"])}}}
                    ],
                }
            },
        ]
        return {
            "currentVideoEndpoint": {"watchEndpoint": {"videoId": case.get("id", item_id)}},
            "contents": {"twoColumnWatchNextResults": {"results": {"results": {"contents": items}}}},
        }

    def comments(self, *args):
        if case["sort"]:
            self.to_screen("Sorting comments by " + case["sort"])
        if case.get("warning"):
            self.report_warning(case["warning"])
        if case["rows"] is None:
            raise self.CommentsDisabled()
        yield from case["rows"]

    monkeypatch.setattr(YoutubeIE, "_extract_response", response)
    monkeypatch.setattr(YoutubeIE, "_get_comments", comments)
    return engine, target, case, target.download_dir / "comments"


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def test_threads(setup):
    engine, target, case, root = setup
    target.archive.comments.top_n = 1
    case["rows"] = [
        entry("p"),
        entry("p", is_pinned=True),
        entry("a", private="secret"),
        entry("b", "a"),
        entry("c", "b"),
        entry("d"),
        entry("e", "d"),
    ]
    stats = sync_youtube(engine, target)["comments"]
    assert stats.saved == 1 and case["calls"] == [VID]
    doc = read(root / f"{VID}.json")
    assert doc["title"] == "标题" and doc["top"] == ["a"] and doc["pinned"] == ["p"]
    assert doc["max_depth"] == 2 and doc["reply_count"] == 2 and doc["scanned_roots"] == 3
    assert doc["received"] == 7 and doc["duplicates"] == 1 and doc["not_selected"] == 2
    assert "secret" not in str(doc)
    assert "回复 b" in (root / f"{VID}.md").read_text(encoding="utf8")
    assert not read(root / "status" / f"{VID}.json")["sort_unconfirmed"]
    assert sync_youtube(engine, target)["comments"].already_archived == 1
    (root / f"{VID}.md").unlink()
    assert sync_youtube(engine, target, full=True)["comments"].saved == 1
    assert case["calls"] == [VID]
    assert sync_youtube(engine, target, refresh_comments=True)["comments"].saved == 1
    assert case["calls"] == [VID, VID]


@pytest.mark.parametrize(
    "rows",
    [
        [entry("a", "a")],
        [entry("a", "b"), entry("b", "a")],
        [entry("a", "x")],
        [entry("a"), entry("a", "b")],
        [entry("root")],
    ],
)
def test_bad_relationships(setup, rows):
    with pytest.raises(ValueError):
        curate(rows, setup[1].archive.comments)


@pytest.mark.parametrize(
    "rows,count,warning,status",
    [
        (None, 0, "Comments are disabled for this video", "closed"),
        (None, 0, "Restricted mode", "restricted"),
        ([], 0, "", "empty"),
        ([], 5, "", "top_unavailable"),
        ([], 0, "Incomplete data", "top_unavailable"),
    ],
)
def test_coverage(setup, rows, count, warning, status):
    engine, target, case, root = setup
    case.update(rows=rows, reported=count, warning=warning)
    stats = sync_youtube(engine, target)["comments"]
    result = read(root / "status" / f"{VID}.json")
    assert result["status"] == status and result["reported"] == count
    assert set(result) == {"id", "channel", "at", "status", "partial", "sort_unconfirmed", "capped", "reported"}
    assert (root / f"{VID}.json").exists() == (status == "empty")
    assert stats.failed == int(status == "top_unavailable")
    assert stats.closed == int(rows is None)


def test_partial_and_retry(setup):
    engine, target, case, root = setup
    sync_youtube(engine, target)
    before = (root / f"{VID}.json").read_bytes()
    case.update(rows=[entry("x")], warning="Incomplete data")
    assert sync_youtube(engine, target, refresh_comments=True)["comments"].failed == 1
    assert before == (root / f"{VID}.json").read_bytes()
    (rec,) = engine.state.load_failed()
    assert rec.item_type == "youtube_comment"
    case.update(warning="", sort="")
    assert retry_youtube(engine, target, rec) == ("downloaded", "")
    assert not engine.state.load_failed()
    assert read(root / "status" / f"{VID}.json")["sort_unconfirmed"]


@pytest.mark.parametrize("change", [{"owner": "UC" + "b" * 22}, {"id": SECOND}, {"sort": "newest first"}])
def test_mismatch(setup, change):
    engine, target, case, root = setup
    case.update(change)
    assert sync_youtube(engine, target)["comments"].failed == 1
    assert not root.exists()


def test_limit_scope_dry_and_gate(setup):
    engine, target, case, root = setup
    target.archive.comments.scope = "listing"
    assert not sync_youtube(engine, target, only={"videos"})
    assert sync_youtube(engine, target, dry_run=True)["comments"].discovered == 2
    assert not root.exists() and not case["calls"]
    assert sync_youtube(engine, target, full=True, limit_override=1)["comments"].saved == 1
    case.update(error="HTTP Error 429 secret")
    target.archive.community = True
    results = sync_youtube(engine, target)
    assert list(results) == ["comments"] and results["comments"].errors == ["circuit:rate_limited"]
    assert "secret" not in engine.state.failed_file.read_text()
    (rec,) = engine.state.load_failed()
    case.update(error="HTTP Error 403")
    assert retry_youtube(engine, target, rec) == ("failed", "circuit:auth_required")
    case.update(error="")
    assert retry_youtube(engine, target, rec) == ("downloaded", "")
    assert case["calls"] == [VID, SECOND, SECOND, SECOND]


def test_local_discovery_and_recent(setup):
    engine, target, case, root = setup
    target.download_dir.mkdir(parents=True)
    today = datetime.now(timezone.utc)
    (target.download_dir / "sample.info.json").write_text(
        json.dumps(dict(id=SECOND, channel_id=CHANNEL, timestamp=today.timestamp()))
    )
    assert sync_youtube(engine, target)["comments"].saved == 2
    target.archive.comments.refresh_recent_days = 2
    assert sync_youtube(engine, target)["comments"].already_archived == 2
    status = root / "status" / f"{SECOND}.json"
    for path in [status, root / f"{SECOND}.json"]:
        doc = read(path)
        doc["at"] = (today - timedelta(hours=13)).isoformat()
        path.write_text(json.dumps(doc))
    assert sync_youtube(engine, target)["comments"].saved == 1
    assert case["calls"] == [VID, SECOND, SECOND]
    target.archive.comments.strategy = "off"
    assert not sync_youtube(engine, target, only={"comments"})


def test_recover_legacy_status_only(setup):
    engine, target, case, root = setup
    sync_youtube(engine, target)
    path = root / f"{VID}.json"
    md = root / f"{VID}.md"
    status = root / "status" / f"{VID}.json"
    doc = read(path)
    assert doc["policy"] == dict(
        sort="top", pinned=True, top_non_pinned=50, max_root_scan=51, reply_request_per_thread=20, only_available=True
    )
    md.write_bytes(b"existing human readable text")
    original = path.read_bytes()
    status.unlink()
    case["calls"].clear()
    assert sync_youtube(engine, target, full=True, dry_run=True)["comments"].failed == 0
    assert not status.exists()
    assert sync_youtube(engine, target, full=True)["comments"].saved == 1
    assert read(status) == dict(id=VID, channel=CHANNEL, at=doc["at"], status="saved", capped=0)
    assert sync_youtube(engine, target, full=True)["comments"].already_archived == 1
    assert not case["calls"] and original == path.read_bytes() and md.read_bytes() == b"existing human readable text"
    assert sync_youtube(engine, target, full=True, refresh_comments=True)["comments"].saved == 1
    assert case["calls"] == [VID]


@pytest.mark.parametrize("headers_only", [True, False])
def test_real_yt_dlp_pagination(setup, monkeypatch, headers_only):
    engine, target, case, root = setup
    initial = YoutubeIE._extract_response
    pages = []

    def api(self, ep, query, video_id, **kwargs):
        if "videoId" in query:
            return initial(self, item_id=video_id, ep=ep, query=query)
        pages.append(query["continuation"])
        assert len(pages) <= 2
        menu = [{"title": "Top comments", "serviceEndpoint": {"continuationCommand": {"token": "top-page"}}}]
        header = {
            "commentsHeaderRenderer": {
                "countText": {"simpleText": "12 comments"},
                "sortMenu": {"sortFilterSubMenuRenderer": {"subMenuItems": menu}},
            }
        }
        row = {
            "commentThreadRenderer": {
                "comment": {
                    "commentRenderer": {
                        "commentId": "A",
                        "contentText": {"simpleText": "body"},
                        "publishedTimeText": {"simpleText": "2 days ago"},
                    }
                }
            }
        }
        items = [header] if len(pages) == 1 or headers_only else [row]
        return {"onResponseReceivedEndpoints": [{"reloadContinuationItemsCommand": {"continuationItems": items}}]}

    monkeypatch.setattr(YoutubeIE, "_get_comments", REAL_COMMENTS)
    monkeypatch.setattr(YoutubeIE, "_extract_response", REAL_RESPONSE)
    monkeypatch.setattr(YoutubeIE, "_call_api", api)
    stats = sync_youtube(engine, target)["comments"]
    assert len(pages) == 2 and pages[1] == "top-page"
    status = read(root / "status" / f"{VID}.json")
    assert status["reported"] == 12 and not status["sort_unconfirmed"]
    if headers_only:
        assert status["status"] == "top_unavailable" and stats.failed == 1 and status["partial"]
        assert not (root / f"{VID}.json").exists()
    else:
        assert stats.saved == 1 and read(root / f"{VID}.json")["top"] == ["A"]


def test_policy_change_does_not_replace_historical_snapshot(setup):
    engine, target, case, root = setup
    sync_youtube(engine, target)
    (root / "status" / f"{VID}.json").unlink()
    target.archive.comments.include_pinned = False
    target.archive.comments.top_n = 0
    assert sync_youtube(engine, target, full=True)["comments"].saved == 1
    assert sync_youtube(engine, target, full=True)["comments"].already_archived == 1
    assert case["calls"] == [VID]
    assert read(root / f"{VID}.json")["top"] == ["a"]
    sync_youtube(engine, target, refresh_comments=True)
    assert not read(root / f"{VID}.json")["top"]


def test_pinned_exclusion_and_reply_request_cap(setup):
    engine, target, case, root = setup
    target.archive.comments.include_pinned = False
    target.archive.comments.max_replies_per_thread = 1
    case.update(rows=[entry("p", is_pinned=True), entry("x", "p"), entry("a"), entry("b", "a")])
    assert sync_youtube(engine, target)["comments"].saved == 1
    doc = read(root / f"{VID}.json")
    assert doc["pinned"] == [] and doc["top"] == ["a"] and doc["not_selected"] == 2
    assert read(root / "status" / f"{VID}.json")["capped"] == 1


def test_sync_and_retry_only_index_written_comment_file(setup, monkeypatch):
    engine, target, case, root = setup
    calls = []
    index = ArchiveDB.index_text_file

    def record(db, t, path, kind):
        calls.append((path, kind))
        return index(db, t, path, kind)

    monkeypatch.setattr(ArchiveDB, "index_text_file", record)
    other = target.download_dir / "community/other/post.json"
    other.parent.mkdir(parents=True)
    other.write_text(json.dumps(dict(id="other", text="历史帖子")))
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        index(db, target, other, "community")
    other.write_text(json.dumps(dict(id="other", text="未经同步")))
    case.update(rows=[entry("初始评论"), entry("历史回复", "初始评论")])
    engine.sync_target(target, only={"comments"})
    engine.sync_target(target, only={"comments"})
    assert calls == [(root / f"{VID}.json", "youtube_comment")]
    case.update(rows=[entry("新评论")], warning="Incomplete data")
    engine.sync_target(target, only={"comments"}, refresh_comments=True)
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        assert db.search("历史回复") and not db.search("新评论")
    case.update(warning="")
    engine.retry_failed({target.id: target}, only={"comments"})
    assert calls == [(root / f"{VID}.json", "youtube_comment")] * 2
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        assert db.search("新评论") and not db.search("历史回复")
        assert db.search("历史帖子") and not db.search("未经同步")
