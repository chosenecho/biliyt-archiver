"""Offline posts tab tests using yt-dlp's tab and continuation parsers."""

import io
import json

import pytest
from PIL import Image
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeTabIE

from biliyt.config import AppConfig, TargetConfig, resolve_target
from biliyt.db import ArchiveDB
from biliyt.downloader import SyncEngine
from biliyt.state import StateStore
from biliyt.youtube import retry_youtube, sync_youtube

CHANNEL = "UC" + "c" * 22
URL = "https://yt3.ggpht.com/example"
POST = "Ug-test"


def row(key=POST, attachment=None, author=CHANNEL):
    body = {
        "postId": key,
        "authorEndpoint": {"browseEndpoint": {"browseId": author}},
        "authorText": {"simpleText": "作者"},
        "publishedTimeText": {"simpleText": "3 days ago"},
        "contentText": {
            "runs": [
                {
                    "text": "甲",
                    "navigationEndpoint": {"watchEndpoint": {"videoId": "demoVideo01", "playlistId": "list"}},
                },
                {"text": "乙", "navigationEndpoint": {"urlEndpoint": {"url": "/redirect?q=https%3A%2F%2Fexample.org"}}},
            ]
        },
        "backstageAttachment": attachment or {},
    }
    return {
        "backstagePostThreadRenderer": {
            "post": {"backstagePostRenderer": body},
            "comments": {
                "continuationItemRenderer": {"continuationEndpoint": {"continuationCommand": {"token": "ignore"}}}
            },
        }
    }


def more():
    return {"continuationItemRenderer": {"continuationEndpoint": {"continuationCommand": {"token": "page2"}}}}


def picture(url=URL):
    return {
        "backstageImageRenderer": {
            "image": {
                "thumbnails": [{"url": URL + "-small", "width": 1, "height": 1}, {"url": url, "width": 3, "height": 4}]
            }
        }
    }


@pytest.fixture
def setup(tmp_path, monkeypatch):
    target = resolve_target(AppConfig(), TargetConfig(id="sample", source=CHANNEL), tmp_path)
    target.archive.community = True
    target.rate_limit.sleep_requests = 0
    buf = io.BytesIO()
    Image.new("RGB", (3, 4)).save(buf, format="PNG")
    case = dict(
        first=[row(), more()],
        second=[row(), row("Ug2")],
        calls=[],
        images=[],
        data=buf.getvalue(),
        channel=CHANNEL,
        tab="posts",
        events=[],
    )

    class Offline(YoutubeDL):
        def urlopen(self, url):
            assert isinstance(url, str) and url.startswith(URL)
            case["images"].append(url)
            if case.get("error"):
                raise RuntimeError(case["error"])
            return io.BytesIO(case["data"])

        def extract_info(self, *a, **k):
            pytest.fail("unexpected media extraction")

    def data(self, url, item_id):
        assert url.endswith("/posts")
        case["calls"].append("first")
        tab = {
            "selected": True,
            "tabIdentifier": case["tab"],
            "content": {"sectionListRenderer": {"contents": case["first"]}},
        }
        return {
            "metadata": {"channelMetadataRenderer": {"externalId": case["channel"]}},
            "contents": {"twoColumnBrowseResultsRenderer": {"tabs": [{"tabRenderer": tab}]}},
        }, {}

    def response(self, *, query, **kwargs):
        case["calls"].append(query["continuation"])
        return {"onResponseReceivedActions": [{"appendContinuationItemsAction": {"continuationItems": case["second"]}}]}

    monkeypatch.setattr(YoutubeTabIE, "_extract_data", data)
    monkeypatch.setattr(YoutubeTabIE, "_extract_response", response)
    engine = SyncEngine(
        StateStore(target.state_dir),
        ydl_factory=Offline,
        sleeper=lambda _: None,
        on_event=lambda event, payload: case["events"].append((event, payload)),
    )
    return engine, target, case, target.download_dir / "community" / POST


def read(root):
    return json.loads((root / "post.json").read_text(encoding="utf8"))


def test_paging_and_repair(setup):
    engine, target, case, root = setup
    assert not sync_youtube(engine, target, only={"videos"})
    assert sync_youtube(engine, target, dry_run=True)["community"].discovered == 2
    assert not root.exists() and not engine.state.load_failed()
    case["calls"].clear()
    assert sync_youtube(engine, target, limit_override=1, full=True)["community"].saved == 1
    with ArchiveDB(target.state_dir / "biliyt.db") as db:
        assert db.search("甲乙", kinds={"community"})
    assert case["calls"] == ["first"]
    doc = read(root)
    assert doc["text"] == "甲乙" and doc["runs"] == [
        dict(text="甲", video="demoVideo01", list="list"),
        dict(text="乙", url="https://example.org"),
    ]
    assert doc["channel"] == CHANNEL and doc["pictures"] == [] and doc["attached_kinds"] == []
    stats = sync_youtube(engine, target, full=True, limit_override=1)["community"]
    assert stats.already_archived == stats.saved == 1 and case["calls"][-1] == "page2"
    assert doc == read(root)
    (root / "post.md").unlink()
    assert sync_youtube(engine, target)["community"].saved == 1
    assert doc["url"] in (root / "post.md").read_text(encoding="utf8")


def test_images_and_unknown(setup):
    engine, target, case, root = setup
    case["first"] = [
        row(attachment={"postMultiImageRenderer": {"images": [picture(), picture(URL + "2")]}, "pollRenderer": {}})
    ]
    target.archive.download_images = False
    sync_youtube(engine, target)
    assert not case["images"] and len(read(root)["pictures"]) == 2
    assert any("pollRenderer" in payload["message"] for event, payload in case["events"] if event == "item_warning")
    target.archive.download_images = True
    assert sync_youtube(engine, target, dry_run=True)["community"].saved == 0 and not case["images"]
    assert sync_youtube(engine, target)["community"].saved == 1
    images = read(root)["images"]
    assert case["images"] == [URL, URL + "2"]
    assert [i["position"] for i in images] == [1, 2]
    for img in images:
        assert img["width"] == 3 and img["height"] == 4 and img["path"].endswith(".png")
        assert (root / img["path"]).read_bytes() == case["data"]
    (root / images[0]["path"]).write_bytes(b"z" * len(case["data"]))
    assert sync_youtube(engine, target)["community"].saved == 1
    assert case["images"] == [URL, URL + "2", URL]
    assert sync_youtube(engine, target)["community"].already_archived == 1


def test_image_retry(setup):
    engine, target, case, root = setup
    case.update(first=[row(attachment=picture()), row("Ug2")], error="HTTP Error 429 private")
    assert sync_youtube(engine, target)["community"].errors == ["circuit:rate_limited"]
    assert read(root)["text"] == "甲乙" and not (root.parent / "Ug2").exists()
    (rec,) = engine.state.load_failed()
    assert rec.item_type == "youtube_community" and rec.video_id == POST
    good = case["data"]
    case.update(error="", data=b"<html>")
    assert retry_youtube(engine, target, rec)[0] == "failed"
    assert not (root / "images").exists()
    case.update(data=good)
    assert retry_youtube(engine, target, rec) == ("downloaded", "")
    assert not engine.state.load_failed() and len(read(root)["images"]) == 1


@pytest.mark.parametrize(
    "patch",
    [
        {"tab": "videos"},
        {"channel": "UC" + "b" * 22},
        {"first": [row(author="UC" + "b" * 22)]},
        {"first": [row("../escape")]},
        {"first": [{"unexpected": {}}]},
        {"first": [row(attachment=picture("https://localhost/example"))]},
    ],
)
def test_reject(setup, patch):
    engine, target, case, root = setup
    case.update(patch)
    assert sync_youtube(engine, target)["community"].failed == 1
    assert not case["images"] and not (target.download_dir / "escape").exists()


def test_pagination_loop_retry(setup):
    engine, target, case, root = setup
    case["second"].append(more())
    stats = sync_youtube(engine, target)["community"]
    assert stats.failed == 1 and stats.saved == 2
    assert case["calls"] == ["first", "page2"]
    (rec,) = engine.state.load_failed()
    assert rec.video_id is None
    case["second"].pop()
    assert retry_youtube(engine, target, rec)[0] == "downloaded"
    assert not engine.state.load_failed()


def test_legacy_text_survives_age_and_md_repair(setup):
    engine, target, case, root = setup
    case["first"] = [row()]
    sync_youtube(engine, target)
    doc = read(root)
    doc["published_relative"] = "1 day ago"
    doc["extension"] = "keep"
    original = json.dumps(doc).encode()
    (root / "post.json").write_bytes(original)
    (root / "post.md").write_bytes(b"legacy text")
    assert sync_youtube(engine, target, full=True)["community"].already_archived == 1
    assert (root / "post.md").read_bytes() == b"legacy text"
    (root / "post.md").unlink()
    assert sync_youtube(engine, target, full=True)["community"].saved == 1
    assert (root / "post.json").read_bytes() == original
    assert doc["text"] in (root / "post.md").read_text(encoding="utf8")


def test_existing_text_survives_live_truncation(setup):
    engine, target, case, root = setup
    case["first"] = [row()]
    sync_youtube(engine, target)
    prior = [p.read_bytes() for p in (root / "post.json", root / "post.md")]
    case["first"][0]["backstagePostThreadRenderer"]["post"]["backstagePostRenderer"]["contentText"] = {
        "simpleText": "甲…"
    }
    assert sync_youtube(engine, target, full=True)["community"].already_archived == 1
    assert prior == [p.read_bytes() for p in (root / "post.json", root / "post.md")]
    assert any("已保留" in payload["message"] for event, payload in case["events"] if event == "item_warning")
