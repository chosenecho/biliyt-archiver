"""Offline archive fixture and round-trip check. No production config or state required."""
from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from test_bilibili_archiver import _FakeBilibiliClient, _make_target

from biliyt.bilibili.archiver import BilibiliArchiver
from biliyt.db import ArchiveDB, rebuild_target_from_disk
from biliyt.platform import Platform
from biliyt.state import StateStore


class SampleClient(_FakeBilibiliClient):
    def get_videos_page(self, uid, *, pn=1, ps=30):
        return {"list": {"vlist": [{"aid": 170002, "title": "独立评论"}]}}

    def get_article_view(self, cv_id):
        return {"content": self.get_article_html(cv_id), "extension": {"id": "9007199254740993"}}


def targets(root: Path, scratch: Path):
    root = root.resolve()
    bili = replace(_make_target(scratch), download_dir=root / "bilibili/bili_test")
    yt = replace(bili, id="yt_test", platform=Platform.YOUTUBE, source="https://www.youtube.com/@test",
                 download_dir=root / "youtube/yt_test")
    return bili, yt


def generate(root: Path) -> None:
    """Only write synthetic files to a fresh directory. Never merge into an archive."""
    root.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory() as tmp:
        bili, yt = targets(root, Path(tmp))
        videos = bili.download_dir / "videos"
        videos.mkdir(parents=True)
        yt.download_dir.mkdir(parents=True)
        for part in (1, 2):
            vid = f"BV17x411w7KC_p{part}"
            info = {"id": vid, "aid": 170001, "title": f"分集样本 {part}", "view_count": 42,
                    "aspect_ratio": 1.78, "has_drm": False, "playable_in_embed": True,
                    "media_type": "video", "available_at": 1700000000,
                    "chapters": [{"start_time": 0, "end_time": 1, "title": "开场"}],
                    "extension": {"opaque": "9007199254740993"}}
            (videos / f"分集 [{vid}].info.json").write_text(json.dumps(info), encoding="utf-8")
        stem = "分集 [BV17x411w7KC_p1]"
        srt = "1\n00:00:00,000 --> 00:00:01,000\n字幕检索样本\n"
        vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nMultilingual track\n"
        (videos / f"{stem}.zh.srt").write_text(srt, encoding="utf-8")
        (videos / f"{stem}.zh.vtt").write_text(vtt.replace("Multilingual track", "同语异格式"), encoding="utf-8")
        (videos / f"{stem}.en.vtt").write_text(vtt, encoding="utf-8")
        (bili.download_dir / "独立弹幕.danmaku.xml").write_text('<i><d p="1,1,25">弹幕</d></i>', encoding="utf-8")
        # Binary payloads are sentinels for routing and byte preservation, not decoder fixtures.
        (bili.download_dir / "独立封面.avif").write_bytes(b"synthetic-cover")
        (bili.download_dir / "独立字幕.zh.ass").write_text(
            "[Events]\nFormat: Start, End, Text\nDialogue: 0:00:00.00,0:00:01.00,样本\n", encoding="utf-8"
        )
        nested = yt.download_dir / "自定义目录"
        nested.mkdir()
        (nested / "仅字幕.en.srt").write_text(srt, encoding="utf-8")
        (yt.download_dir / "仅元数据.info.json").write_text('{"id":"DemoVideo01","title":"demo"}', encoding="utf-8")
        archiver = BilibiliArchiver(StateStore(bili.state_dir), client_factory=lambda _: SampleClient())
        with patch("biliyt.bilibili.archiver._utc_now_iso", return_value="2026-01-02T03:04:05+00:00"):
            results = archiver.sync_all(bili, full=True)
        for module, stats in results.items():
            if stats.failed or not stats.saved:
                raise ValueError(f"Sample generation failed for {module}: {stats.errors}")
        _extra_sample(bili.download_dir, yt.download_dir)


def _extra_sample(bili: Path, yt: Path) -> None:
    def put(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        path.write_bytes(data)
        return dict(size=len(data), sha256=hashlib.sha256(data).hexdigest())

    dynamic = json.loads(next(bili.glob("dynamics/*/dynamic.json")).read_bytes())["id_str"]
    thread = json.loads((bili / "comments/1-170002.json").read_bytes())
    song = put(bili / "audio/au42/au42.json", dict(id=42, uid=7, title="音乐检索样本"))
    put(bili / "audio/registry.json", dict(total=1, items=[
        dict(id="au42", owner=7, dynamic=dynamic, comment_key="14:42", files={"au42/au42.json": song})
    ]))
    for folder, ref in [
        ("comment_images", dict(section="1:170002", rpid=str(thread["pinned"][0]["rpid"]), position=1)),
        ("card_images", [dynamic, "author", "music"]),
    ]:
        base = bili / folder
        url = "https://example.invalid/fixture.png"
        payload = b"synthetic-picture"
        digest = hashlib.sha256(payload).hexdigest()
        path = f"objects/{digest[:2]}/{digest}.png"
        asset = put(base / path, payload)
        put(base / "links.json", {url: [ref]})
        put(base / "images.jsonl", dict(url_sha256=hashlib.sha256(url.encode()).hexdigest(),
                                        path=path, width=1, height=1, **asset))
    identity = dict(id="DemoVideo01", channel="UCdemo", at="2026-01-02T03:04:05+00:00")
    put(yt / "comments/DemoVideo01.json", dict(**identity, top=["r"], pinned=[], comments=[
        dict(id="r", parent="root", text="热门评论样本"), dict(id="c", parent="r", text="回复")
    ]))
    put(yt / "comments/status/DemoVideo01.json", dict(**identity, status="saved"))
    put(yt / "community/Ug-demo/post.json", dict(id="Ug-demo", channel="UCdemo", text="社区检索样本"))


def _inventory(root: Path) -> dict[str, Path]:
    root = root.resolve()
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"Unsafe sample path: {path}")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = path
    return files


def verify(original: Path, restored: Path) -> int:
    """Compare the original fixture with a clean restore, then rebuild without upstream state."""
    expected, actual = _inventory(original), _inventory(restored)
    if "bilibili/bili_test/comments/1-170002.json" not in expected:
        raise ValueError("Expected a generated contract sample")
    problems = [f"missing {name}" for name in sorted(expected.keys() - actual.keys())]
    problems += [f"unexpected {name}" for name in sorted(actual.keys() - expected.keys())]
    problems += [f"changed {name}" for name in sorted(expected.keys() & actual.keys())
                 if expected[name].read_bytes() != actual[name].read_bytes()]
    if problems:
        raise ValueError("\n".join(problems))

    with TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        with ArchiveDB(scratch / "index.db") as db:
            errors = []
            for target in targets(restored, scratch):
                rebuild_target_from_disk(db, target, errors=errors)
            if errors:
                raise ValueError("\n".join(errors))
            counts = db.stats()["counts"]
            for table, count in {"profiles": 1, "videos": 3, "dynamics": 4, "articles": 1,
                                 "comments": 28, "favorites": 1, "favorite_items": 1,
                                 "audio": 1, "audio_assets": 1, "comment_images": 1, "card_images": 1,
                                 "image_sources": 2, "community_posts": 1, "youtube_comments": 2,
                                 "youtube_comment_status": 1, "youtube_comment_sections": 1}.items():
                if counts[table] != count:
                    raise ValueError(f"{table}: expected {count} rows, got {counts[table]}")
            for query, suffix in (("字幕检索样本", ".zh.srt"), ("Multilingual", ".en.vtt"),
                                  ("热门评论样本", "DemoVideo01.json"), ("社区检索样本", "post.json"),
                                  ("音乐检索样本", "au42.json"),
                                  ("同语异格式", ".zh.vtt"),
                                  ("字幕检索样本", "仅字幕.en.srt"), ("UP主亲自回复", "comments/1-170002.json"),
                                  ("最新动态", "dynamic.json"), ("专栏正文内容", "article.json")):
                if not any(hit.local_path.endswith(suffix) for hit in db.search(query)):
                    raise ValueError(f"Missing search result for {suffix}")
    return len(expected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("generate").add_argument("original", type=Path)
    check = commands.add_parser("verify")
    check.add_argument("original", type=Path)
    check.add_argument("restored", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "generate":
            generate(args.original)
            print(f"Created offline sample in {args.original}")
        else:
            print(f"Verified {verify(args.original, args.restored)} files and offline search.")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
