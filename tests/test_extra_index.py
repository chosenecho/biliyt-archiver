from __future__ import annotations

import json
from pathlib import Path

from biliyt.config import AppConfig, TargetConfig, resolve_target
from biliyt.db import ArchiveDB, rebuild_target_from_disk


def target(tmp_path: Path, youtube=False):
    cfg = AppConfig(targets=[TargetConfig(id="yt" if youtube else "bili", source="@example" if youtube else "42")])
    return resolve_target(cfg, cfg.targets[0], tmp_path)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = value if isinstance(value, bytes) else json.dumps(value).encode()
    path.write_bytes(data)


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
        assert counts["comments"] == 0
        assert not db.search("临时文件") and db.search("平台分流")


def test_text_search_does_not_read_media_or_attachment_ledgers(tmp_path, monkeypatch):
    t = target(tmp_path)
    root = t.download_dir
    write(root / "audio/au42/au42.json", dict(id=42, title="歌曲名称", intro="专辑简介"))
    write(root / "audio/au42/lyrics.lrc", "歌词样本".encode())
    for name in ("audio/registry.json", "audio/au42/au42.m4a", "card_images/links.json", "comment_images/images.jsonl"):
        write(root / name, b"unrelated")
    original = Path.open

    def checked(path, *args, **kwargs):
        if path.is_relative_to(root):
            assert path.name in {"au42.json", "lyrics.lrc"}, path
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", checked)
    with ArchiveDB(tmp_path / "db") as db:
        errors = []
        for _ in range(2):
            rebuild_target_from_disk(db, t, errors=errors)
            assert not errors
            for term in ("歌曲名称", "专辑简介", "歌词样本"):
                hit, = db.search(term, kinds={"audio"})
                assert hit.local_path == "audio/au42/au42.json"


def test_invalid_refresh_preserves_search_hits(tmp_path):
    t = target(tmp_path, youtube=True)
    path = t.download_dir / "comments/video.json"
    write(path, dict(id="video", comments=[dict(id="a", text="已有评论")]))
    with ArchiveDB(tmp_path / "db") as db:
        db.index_text_file(t, path, "youtube_comment")
        write(path, dict(id="video", comments=[dict(id="b", text="新增评论"), dict(id="c", text={1: 2})]))
        errors = []
        rebuild_target_from_disk(db, t, errors=errors)
        assert errors and db.search("已有评论") and not db.search("新增评论")
