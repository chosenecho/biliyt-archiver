"""Require a valid Bilibili part list during whole-video reconciliation."""

from yt_dlp.extractor.bilibili import BiliBiliIE
from yt_dlp.utils import ExtractorError
from yt_dlp.YoutubeDL import YoutubeDL


class _CheckedBiliBiliIE(BiliBiliIE):
    @classmethod
    def ie_key(cls):
        return BiliBiliIE.ie_key()

    def _download_json(self, url_or_request, *args, **kwargs):
        result = super()._download_json(url_or_request, *args, **kwargs)
        # yt-dlp uses fatal=False here and silently treats missing data as a
        # single video. Check its original response without repeating the call.
        if url_or_request == "https://api.bilibili.com/x/player/pagelist":
            pages = result.get("data") if isinstance(result, dict) else None
            if (not isinstance(pages, list) or not pages or result.get("code", 0) != 0
                    or any(not isinstance(p, dict) or p.get("page") != i for i, p in enumerate(pages, 1))):
                raise ExtractorError("分 P 列表缺失或不完整", expected=True)
        return result


def require_pagelist(ydl: YoutubeDL) -> None:
    """Replace only this probe's extractor, leaving custom factories alone."""
    if isinstance(ydl, YoutubeDL):
        ydl.add_info_extractor(_CheckedBiliBiliIE())
