"""Offline tests exercising yt-dlp's real Bilibili extraction branch."""

from types import SimpleNamespace

import pytest
from test_media import target_for
from yt_dlp import YoutubeDL
from yt_dlp.extractor.bilibili import BiliBiliIE
from yt_dlp.utils import DownloadError

from biliyt.downloader import SyncEngine
from biliyt.state import StateStore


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
    base = "https://www.bilibili.com/video/BV1xx411c7mD"
    webpage = 'window.__INITIAL_STATE__={"videoData":{"bvid":"BV1xx411c7mD","title":"test","cid":1}};'
    requests = []

    def pagelist(self, url, *args, **kwargs):
        requests.append(url)
        return response

    monkeypatch.setattr(YoutubeDL, "urlopen", lambda *_: pytest.fail("unexpected network access"))
    monkeypatch.setattr(BiliBiliIE, "_download_webpage_handle", lambda *a, **kw: (webpage, SimpleNamespace(url=base)))
    monkeypatch.setattr(BiliBiliIE, "_download_json", pagelist)
    monkeypatch.setattr(BiliBiliIE, "_download_playinfo", lambda *a, **kw: {"dash": True})
    monkeypatch.setattr(BiliBiliIE, "extract_formats", lambda *_: [{"url": "https://example.org/video.mp4"}])
    monkeypatch.setattr(BiliBiliIE, "_get_chapters", lambda *_: [])
    if count == 0:
        with pytest.raises(DownloadError, match="分 P 列表"):
            engine._video_detail(target, base)
    else:
        detail = engine._video_detail(target, base)
        if count == 1:
            assert detail["id"] == "BV1xx411c7mD" and "entries" not in detail
        else:
            assert engine._multipart_total(detail) == count
    assert requests == ["https://api.bilibili.com/x/player/pagelist"]
