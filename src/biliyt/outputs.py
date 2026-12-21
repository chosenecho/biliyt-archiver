"""Match finished files to one archive candidate during full scans and retries."""

from __future__ import annotations

import json
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.utils import determine_ext, replace_extension, subtitles_filename

from .config import MediaConfig, ResolvedTarget
from .platform import Platform, is_playlist

VIDEO = {".mp4", ".mkv", ".webm", ".flv", ".mov", ".avi"}
AUDIO = {".m4a", ".mp3", ".opus", ".ogg", ".mka", ".wav", ".flac", ".aac"}
SUBS = {".srt", ".vtt", ".ass", ".lrc", ".ttml", ".srv1", ".srv2", ".srv3", ".json3"}
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".avif"}


def requested(media: MediaConfig, platform: Platform) -> list[str]:
    enabled = [
        (media.write_video, "视频"), (media.write_audio, "音频"),
        (media.write_info_json, "元数据"), (media.write_thumbnail, "封面"),
        (media.write_danmaku and platform == Platform.BILIBILI, "弹幕"),
    ]
    result = [name for on, name in enabled if on]
    if media.write_subtitles:
        result.extend(f"字幕({lang})" for lang in media.subtitle_langs or ["默认"])
    return result


@dataclass
class Files:
    video: Path | None = None
    audio: bool = False
    info: Path | None = None
    thumbnail: bool = False
    subtitles: dict[str, Path] = field(default_factory=dict)

    def missing(self, media: MediaConfig) -> MediaConfig:
        langs = [lang for lang in media.subtitle_langs if lang not in self.subtitles]
        return media.model_copy(update={
            "write_video": media.write_video and not self.video,
            "write_audio": media.write_audio and not self.audio,
            "write_info_json": media.write_info_json and not self.info,
            "write_thumbnail": media.write_thumbnail and not self.thumbnail,
            "write_danmaku": media.write_danmaku and "danmaku" not in self.subtitles,
            "write_subtitles": media.write_subtitles and (
                bool(langs) if media.subtitle_langs else not (self.subtitles.keys() - {"danmaku"})
            ),
            "subtitle_langs": langs,
        })


def _split(path: Path) -> tuple[str, str]:
    if path.name.endswith(".info.json"):
        return path.name[:-10], ".info.json"
    if path.name.endswith(".danmaku.xml"):
        return path.name.removesuffix(".danmaku.xml"), "sub:danmaku"
    if path.suffix.lower() in SUBS:
        if path.with_suffix(".info.json").is_file():
            return path.stem, "sub:"
        stem, sep, lang = path.stem.rpartition(".")
        if sep:
            return stem, "sub:" + lang
    return path.stem, path.suffix.lower()


def _id_pattern(template: str) -> re.Pattern | None:
    # Metadata takes precedence. For files without it, match literal delimiters
    # around the ID, never substring matches against titles.
    name = template.replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".%(ext)s")
    if "%(id)s" not in name:
        return None
    chunks = re.split(r"(%\([^)]+\)[-+0-9.]*[a-zA-Z])", name)
    pattern = "".join(
        (r"([a-zA-Z0-9_-]+)" if chunk == "%(id)s" else ".*")
        if i % 2 else re.escape(chunk)
        for i, chunk in enumerate(chunks)
    )
    return re.compile(pattern)


def _filename_id(stem: str, pattern: re.Pattern | None) -> str | None:
    if pattern and (match := pattern.fullmatch(stem)):
        return match[1]
    if match := re.search(r"\[([a-zA-Z0-9_-]+)\]$", stem):
        return match[1]
    return None


class RepairEmptyFilesPP(PostProcessor):
    """Run after track selection, before yt-dlp skips existing outputs."""

    def __init__(self, target: ResolvedTarget, video_id: str):
        super().__init__()
        self.target = target
        self.video_id = video_id

    def _selected(self, info):
        prepare = self._downloader.prepare_filename
        ext = info.get("ext")
        temp = prepare(info, "temp")

        def bases(kind):
            final = prepare(info, kind)
            if final:
                yield final
                if temp and temp != final:
                    yield temp

        if self.get_param("writeinfojson") and (name := prepare(info, "infojson")):
            yield Path(name), ".info.json", "元数据"
        if not self.get_param("skip_download"):
            for base in bases(""):
                path = Path(base)
                if path.suffix.lower() in VIDEO | AUDIO:
                    yield path, path.suffix.lower(), "媒体"
                if self.target.media.write_audio and not self.target.media.write_video and path.suffix != ".m4a":
                    yield Path(replace_extension(base, "m4a", ext)), ".m4a", "音频"
        if self.get_param("writethumbnail"):
            for base in bases("thumbnail"):
                converted = self.target.media.convert_thumbnail
                if converted != "none" and info.get("thumbnails"):
                    yield Path(replace_extension(base, converted, ext)), "." + converted, "封面"
                for thumb in info.get("thumbnails") or []:
                    fmt = thumb.get("ext") or determine_ext(thumb["url"], "jpg")
                    if "." + fmt.lower() in IMAGES:
                        yield Path(replace_extension(base, fmt, ext)), "." + fmt.lower(), "封面"
        if self.get_param("writesubtitles") or self.get_param("writeautomaticsub"):
            for base in bases("subtitle"):
                for lang, track in (info.get("requested_subtitles") or {}).items():
                    formats = {track["ext"]}
                    if lang != "danmaku" and self.target.media.subtitle_format != "original":
                        formats.add(self.target.media.subtitle_format)
                    for fmt in formats:
                        if "." + fmt in SUBS or (lang, fmt) == ("danmaku", "xml"):
                            yield Path(subtitles_filename(base, lang, fmt, ext)), "sub:" + lang, "字幕"

    def _owned(self, path: Path, expected: str) -> bool:
        stem, kind = _split(path)
        pattern = _id_pattern(self.target.filename_template)
        match = pattern and pattern.fullmatch(stem)
        if (kind != expected or not match or match[1] != self.video_id
                or not path.resolve().is_relative_to(self.target.download_dir.resolve())):
            return False
        # Metadata takes precedence during scans. Don't discard an empty file
        # whose sibling identifies a different item, even if the title matches.
        metadata = path.with_name(stem + ".info.json")
        if metadata.is_file() and metadata.stat().st_size:
            try:
                data = json.loads(metadata.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return False
            return isinstance(data, dict) and data.get("id") == self.video_id
        return True

    def _repair(self, info, path, expected, label):
        try:
            status = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(status.st_mode):
            raise RuntimeError(f"{label}路径不是普通文件，未修改: {path}")
        if not status.st_size:
            if info.get("id") != self.video_id or not self._owned(path, expected):
                raise RuntimeError(f"无法确认空{label}文件归属，未修改: {path}")
            if path.lstat() != status:
                raise RuntimeError(f"{label}文件已变化，未修改: {path}")
            path.unlink()

    def run(self, info):
        if not self.get_param("simulate"):
            for path, expected, label in self._selected(info):
                self._repair(info, path, expected, label)
        return [], info


class LocalFiles:
    def __init__(self, target: ResolvedTarget, archived: set[str]):
        self.files: dict[str, Files] = {}
        self.parts: dict[str, set[int]] = {}
        self.playlists: set[str] = set()
        pattern = _id_pattern(target.filename_template)
        self.unmatched = 0
        groups: dict[tuple[Path, str], dict[str, Path]] = {}
        for path in target.download_dir.rglob("*"):
            if path.relative_to(target.download_dir).parts[0] in {"profile", "articles", "dynamics", "favorites", "comments"}:
                continue
            if not path.is_file() or not path.stat().st_size:
                continue
            stem, kind = _split(path)
            if kind in VIDEO | AUDIO | IMAGES or kind.startswith("sub:") or kind == ".info.json":
                groups.setdefault((path.parent, stem), {})[kind] = path
        for (_, stem), paths in groups.items():
            item_id = None
            if info := paths.get(".info.json"):
                try:
                    data = json.loads(info.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        if is_playlist(data):
                            if playlist_id := data.get("id"):
                                self.playlists.add(str(playlist_id))
                            info = None
                            if len(paths) == 1:
                                continue
                        else:
                            item_id = data.get("id")
                except (OSError, ValueError):
                    pass
            if not item_id:
                item_id = _filename_id(stem, pattern)
            if not item_id:
                if any(k in VIDEO | AUDIO or k.startswith("sub:") for k in paths):
                    self.unmatched += 1
                continue
            files = self.files.setdefault(str(item_id), Files())
            files.info = info or files.info
            for kind, path in paths.items():
                if kind in VIDEO:
                    files.video = path
                elif kind in AUDIO:
                    files.audio = True
                elif kind in IMAGES:
                    files.thumbnail = True
                elif kind.startswith("sub:"):
                    files.subtitles[kind[4:]] = path
        if target.platform == Platform.BILIBILI:
            for key in archived.union(self.files):
                if match := re.fullmatch(r"(.+)_p(\d+)", key):
                    self.parts.setdefault(match[1], set()).add(int(match[2]))

    def candidates(self, video_id: str, total: int | None):
        parts = self.parts.get(video_id, set())
        if parts or total:
            for number in sorted(parts.union(range(1, (total or max(parts)) + 1))):
                yield f"{video_id}_p{number}", number
        else:
            yield video_id, None
