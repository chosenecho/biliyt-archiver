"""Offline tests exercising yt-dlp's real Bilibili extraction branch."""

import json
from types import SimpleNamespace

import pytest
import test_media
from test_media import target_for
from yt_dlp import YoutubeDL
from yt_dlp.extractor.bilibili import BiliBiliIE
from yt_dlp.utils import DownloadError

from biliyt import db
from biliyt.downloader import SyncEngine
from biliyt.state import StateStore

parts_ydl = test_media.local_ydl
sample_files = test_media.sample_files

VIDEO_ID = "BV1xx411c7mD"
BASE = f"https://www.bilibili.com/video/{VIDEO_ID}"


def mock_video(monkeypatch, response):
    webpage = ('window.__INITIAL_STATE__={"videoData":{"bvid":"BV1xx411c7mD","title":"test",'
               '"cid":1,"pages":[{"cid":1},{"cid":2}]}};')
    requests = []

    def pagelist(self, url, *args, **kwargs):
        requests.append(url)
        return response

    monkeypatch.setattr(YoutubeDL, "urlopen", lambda *_: pytest.fail("unexpected network access"))
    monkeypatch.setattr(BiliBiliIE, "_download_webpage_handle",
                        lambda self, url, *a, **kw: (webpage, SimpleNamespace(url=url)))
    monkeypatch.setattr(BiliBiliIE, "_download_json", pagelist)
    monkeypatch.setattr(BiliBiliIE, "_download_playinfo", lambda *a, **kw: {"dash": True})
    monkeypatch.setattr(BiliBiliIE, "extract_formats", lambda *_: [{"url": "https://example.org/video.mp4"}])
    monkeypatch.setattr(BiliBiliIE, "_get_chapters", lambda *_: [])
    return requests


@pytest.mark.parametrize("response,count", [
    (False, 0),
    ({"code": -412}, 0),
    ({"code": 0, "data": []}, 0),
    ({"code": 0, "data": [{"page": 2}]}, 0),
    ({"code": 0, "data": [{"page": 1}]}, 1),
    ({"code": 0, "data": [{"page": 1}, {"page": 2}]}, 2),
])
def test_detail_requires_pagelist(tmp_path, monkeypatch, response, count):
    target = target_for(tmp_path, write_info_json=True)
    engine = SyncEngine(StateStore(target.state_dir))
    requests = mock_video(monkeypatch, response)
    if count == 0:
        with pytest.raises(DownloadError, match="分 P 列表"):
            engine._video_detail(target, BASE)
    else:
        detail = engine._video_detail(target, BASE)
        if count == 1:
            assert detail["id"] == "BV1xx411c7mD" and "entries" not in detail
        else:
            assert engine._multipart_total(detail) == count
    assert requests == ["https://api.bilibili.com/x/player/pagelist"]


def test_whole_video_download_and_retry_require_pagelist(tmp_path, monkeypatch):
    target = target_for(tmp_path, write_info_json=True)
    state = StateStore(target.state_dir)
    engine = SyncEngine(state)
    response = {"code": -412}
    requests = mock_video(monkeypatch, response)
    extract_info = YoutubeDL.extract_info

    def extract(self, url, *args, **kwargs):
        if url == target.url:
            return {"entries": [{"id": VIDEO_ID, "url": BASE, "playlist_count": 2}]}
        return extract_info(self, url, *args, **kwargs)

    monkeypatch.setattr(YoutubeDL, "extract_info", extract)

    def assert_pending(result):
        assert result.failed == 1 and not result.downloaded
        failure, = state.load_failed()
        assert failure.url == BASE and failure.video_id == VIDEO_ID
        assert "-412" in failure.error
        assert not state.read_archive_entries(target.id)
        assert not list(target.download_dir.glob("*.info.json"))

    assert_pending(engine.sync_target(target))
    failed_retry, = engine.retry_failed({target.id: target})
    assert_pending(failed_retry)

    response.update(code=0, data=[{"page": 1}, {"page": 2}])
    retry, = engine.retry_failed({target.id: target})
    assert retry.downloaded == 1 and not retry.failed and not state.load_failed()
    ids = {f"{VIDEO_ID}_p1", f"{VIDEO_ID}_p2"}
    assert state.read_archive_entries(target.id) == {f"bilibili {key}" for key in ids}
    infos = [json.loads(p.read_text(encoding="utf-8")) for p in target.download_dir.glob("*.info.json")]
    assert {info["id"] for info in infos if info["_type"] == "video"} == ids
    assert all(info["extractor_key"] == "BiliBili" for info in infos)

    requests.clear()
    assert engine.sync_target(target).already_archived == 1
    assert not requests


@pytest.mark.parametrize("raises", [True, False])
def test_whole_retry_keeps_new_part_pending_on_index_failure(tmp_path, parts_ydl, monkeypatch, raises):
    target = target_for(tmp_path, write_subtitles=True, subtitle_langs=["zh"])
    target.download_dir.mkdir(parents=True)
    p1 = target.download_dir / "demo [BVdemo_p1].zh.srt"
    p1.write_bytes(b"1\n00:00:00,000 --> 00:00:01,000\nFirstTrack\n")
    base = parts_ydl.feed[0]["url"]

    class Parts(parts_ydl):
        def extract_info(self, source, *args, **kwargs):
            return {"entries": [{"url": f"{base}?p={i}"} for i in (1, 2)]}

        def process_ie_result(self, result, *args, **kwargs):
            result.update(id="BVdemo_p2", webpage_url=base + "?p=2")
            return super().process_ie_result(result, *args, **kwargs)

    index = db.index_subtitle_file

    def fail_p2(database, target, path):
        if "BVdemo_p2" in path.name:
            if raises:
                raise OSError("index unavailable")
            return False
        return index(database, target, path)

    state = StateStore(target.state_dir)
    state.record_failure(target_id=target.id, platform="bilibili", url=base, video_id="BVdemo", error="interrupted")
    engine = SyncEngine(state, ydl_factory=Parts)
    with monkeypatch.context() as patch:
        patch.setattr(db, "index_subtitle_file", fail_p2)
        result, = engine.retry_failed({target.id: target})
    p2, = target.download_dir.glob("*BVdemo_p2*.zh.srt")
    assert "独立字幕zh" in p2.read_text(encoding="utf-8")
    assert result.failed == 1
    failure, = state.load_failed()
    assert failure.url == base + "?p=2" and failure.video_id == "BVdemo_p2"
    assert state.read_archive_video_ids(target.id) == {"BVdemo_p1"}
    with db.ArchiveDB(target.state_dir / "biliyt.db") as archive:
        assert archive.search("FirstTrack") and not archive.search("独立字幕zh")

    retry, = engine.retry_failed({target.id: target})
    assert not retry.failed and not state.load_failed() and len(Parts.calls) == 1
    assert state.read_archive_video_ids(target.id) == {"BVdemo_p1", "BVdemo_p2"}
    with db.ArchiveDB(target.state_dir / "biliyt.db") as archive:
        assert [hit.local_path for hit in archive.search("独立字幕zh")] == [p2.name]
