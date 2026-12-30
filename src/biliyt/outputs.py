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
    subtitle_paths: set[Path] = field(default_factory=set)
    metadata_paths: list[Path] = field(default_factory=list)

    def validate_owner(self, target: ResolvedTarget, key: str, *, read_only: bool = False) -> None:
        pattern = _id_pattern(target.filename_template) if read_only else None
        for path in self.metadata_paths:
            legacy = read_only and _filename_id(_split(path)[0], pattern) == key
            ProtectOutputsPP._check_metadata(path, target.download_dir, key, allow_display_id=legacy)

    def missing(self, media: MediaConfig) -> MediaConfig:
        known = {lang.casefold() for lang in self.subtitles}
        langs = [lang for lang in media.subtitle_langs if lang.casefold() not in known]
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


def check_empty_owner(path: Path, expected: str, pattern: re.Pattern | None, item_id: str):
    stem, actual = _split(path)
    match = pattern and pattern.fullmatch(stem)
    if actual != expected or not match or match[1] != item_id:
        label = "元数据" if expected == ".info.json" else "输出"
        raise RuntimeError(f"无法确认空{label}文件归属，未修改: {path}")


class ProtectOutputsPP(PostProcessor):
    """Check the actual output paths before yt-dlp writes or converts files."""

    def __init__(self, target: ResolvedTarget, video_id: str):
        super().__init__()
        self.target = target
        self.video_id = video_id
        self._write_thumbnail = None

    @staticmethod
    def _status(path: Path, root: Path):
        if not path.resolve().is_relative_to(root.resolve()):
            raise RuntimeError(f"输出路径超出配置目录，未修改: {path}")
        try:
            status = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(status.st_mode):
            raise RuntimeError(f"输出路径不是普通文件，未修改: {path}")
        return status

    @classmethod
    def _check_metadata(cls, path, root, item_id, *, allow_display_id=False):
        status = cls._status(path, root)
        if status and status.st_size:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                data = None
            if isinstance(data, dict) and not is_playlist(data):
                if data.get("id") == item_id:
                    return
                if allow_display_id and "id" not in data and data.get("display_id") == item_id:
                    return
            raise RuntimeError(f"元数据归属冲突，未修改: {path}")

    def run(self, info):
        if self.get_param("simulate"):
            return [], info
        item_id = info.get("id")
        if item_id != self.video_id and not (
            self.target.platform == Platform.BILIBILI
            and re.fullmatch(re.escape(self.video_id) + r"_p[1-9]\d*", item_id or "")
        ):
            raise RuntimeError(f"平台结果与请求 ID 不符，未修改: {item_id}")

        media = self.target.media
        prepare = self._downloader.prepare_filename
        ext = info.get("ext")
        home = self.target.download_dir
        audio_only = media.write_audio and not media.write_video
        temp = prepare(info, "temp")
        if audio_only:
            scratch = Path(self.get_param("paths")["home"]).resolve()
            if scratch.parent != (self.target.temp_dir or home).resolve() or scratch == home.resolve():
                raise RuntimeError("音频下载需要独立临时目录")
            for source in (prepare(info), temp):
                if self._status(Path(source), scratch):
                    raise RuntimeError(f"临时源文件已存在，未修改: {source}")
            temp = None
        pattern = _id_pattern(self.target.filename_template)
        empty = {}
        checked = set()
        saved_sidecars = []

        def check(kind, formats, lang=None, alternatives=()) -> Path | None:
            # Check both paths yt-dlp may reuse, including the converter's output.
            final = prepare(info, kind)
            if not final:
                return None
            bases = [(final, home)]
            if temp and temp != final and kind != "infojson":
                bases.append((temp, self.target.temp_dir or home))
            pending = {}
            for base, root in bases:
                saved_subtitle = None
                metadata = Path(base if kind == "infojson" else replace_extension(base, "info.json", ext))
                if metadata not in checked:
                    self._check_metadata(metadata, root, item_id)
                    checked.add(metadata)
                # A different finished format also satisfies this language or
                # cover. Only selected formats are eligible for empty repair.
                for fmt in formats.union(alternatives):
                    if lang is not None:
                        path = Path(subtitles_filename(base, lang, fmt, ext))
                        expected = "sub:" + lang
                    else:
                        path = Path(base) if kind in ("", "infojson") else Path(replace_extension(base, fmt, ext))
                        expected = "." + fmt.lower()
                    if fmt not in formats and not path.is_file():
                        continue
                    status = self._status(path, root)
                    if not status:
                        continue
                    if lang is not None and path.with_suffix(".info.json").is_file():
                        # _split gives an exact metadata stem precedence over a
                        # language suffix. Never convert another item's file.
                        self._check_metadata(path.with_suffix(".info.json"), root, item_id)
                    if status.st_size:
                        if base != final:
                            raise RuntimeError(f"临时文件非空，未修改: {path}")
                        if lang is None:
                            return path
                        # Recovery must index every existing format for this language.
                        saved_sidecars.append(str(path))
                        saved_subtitle = path
                        continue
                    if fmt not in formats:
                        continue
                    check_empty_owner(path, expected, pattern, item_id)
                    pending[path] = status
                if saved_subtitle:
                    return saved_subtitle
            empty.update(pending)
            return None

        if self.get_param("writeinfojson"):
            check("infojson", {"info.json"})
        if media.write_video or audio_only:
            # yt-dlp can still embed metadata in a file it skipped downloading.
            # Skip the media pipeline entirely, but allow missing sidecars.
            saved = check("subtitle", {"m4a"}) if audio_only else check("", {ext})
            self._downloader.params["skip_download"] = bool(saved)
            self._downloader.params["force_write_download_archive"] = bool(saved)
            if saved:
                info["__biliyt_saved_media"] = str(saved)

        # Preserve thumbnail URLs in info.json. Restore the option for each
        # playlist entry so skipping one cover does not suppress later ones.
        if self._write_thumbnail is None:
            self._write_thumbnail = self.get_param("writethumbnail")
        if self._write_thumbnail:
            thumbs = info.get("thumbnails") or []
            formats = {t.get("ext") or determine_ext(t["url"], "jpg") for t in thumbs}
            if formats and media.convert_thumbnail != "none":
                formats.add(media.convert_thumbnail)
            saved = formats and check("thumbnail", formats, alternatives={f[1:] for f in IMAGES})
            self._downloader.params["writethumbnail"] = not saved
            if saved:
                saved_sidecars.append(str(saved))
        if self.get_param("writesubtitles") or self.get_param("writeautomaticsub"):
            tracks = dict(info.get("requested_subtitles") or {})
            for lang, track in list(tracks.items()):
                formats = {track["ext"]}
                if lang != "danmaku" and media.subtitle_format != "original":
                    formats.add(media.subtitle_format)
                    if track["ext"] in {"ttml", "dfxp", "tt"}:
                        formats.add("srt")
                alternatives = {f[1:] for f in SUBS} if lang != "danmaku" else set()
                if check("subtitle", formats, lang, alternatives):
                    del tracks[lang]
            info["requested_subtitles"] = tracks

        info["__biliyt_saved_sidecars"] = saved_sidecars
        for path, status in empty.items():
            if path.lstat() != status:
                raise RuntimeError(f"文件已变化，未修改: {path}")
            path.unlink()
        return [], info


def is_temporary(target: ResolvedTarget, path: Path) -> bool:
    temp = target.temp_dir
    return temp is not None and target.download_dir in temp.parents and path.is_relative_to(temp)


class LocalFiles:
    def __init__(self, target: ResolvedTarget, archived: set[str]):
        self.files: dict[str, Files] = {}
        self.parts: dict[str, set[int]] = {}
        self.playlists: set[str] = set()
        pattern = _id_pattern(target.filename_template)
        self.unmatched = 0
        groups: dict[tuple[Path, str], list[tuple[str, Path]]] = {}
        for path in target.download_dir.rglob("*"):
            if is_temporary(target, path):
                continue
            # Custom media templates can share a top-level folder with Bilibili exports.
            # Exclude only generated image assets, never an entire media subtree.
            parts = path.relative_to(target.download_dir).parts
            if (target.platform == Platform.BILIBILI and len(parts) == 3 and parts[0] == "audio"
                    and re.fullmatch(r"au[0-9]+", parts[1])
                    and path.stem in {parts[1], "cover", "lyrics"}
                    and path.suffix.lower() in AUDIO | SUBS | IMAGES):
                continue
            if path.suffix.lower() in IMAGES and (
                parts[:2] == ("profile", "assets")
                or (len(parts) == 4 and parts[2] == "images" and (
                    (target.platform == Platform.BILIBILI and parts[0] in {"articles", "dynamics"})
                    or (target.platform == Platform.YOUTUBE and parts[0] == "community"
                        and re.fullmatch(r"\d{3,}-[a-f0-9]{64}", path.stem))
                ))
                or (len(parts) >= 3 and parts[0] in {"comment_images", "card_images"}
                    and parts[1] in {"objects", "previews"} and re.fullmatch(r"[a-f0-9]{64}(-fullsize)?", path.stem))
            ):
                continue
            if not path.is_file() or not path.stat().st_size:
                continue
            stem, kind = _split(path)
            if kind in VIDEO | AUDIO | IMAGES or kind.startswith("sub:") or kind == ".info.json":
                groups.setdefault((path.parent, stem), []).append((kind, path))
        for (directory, stem), paths in groups.items():
            item_id = None
            if info := next((p for k, p in paths if k == ".info.json"), None):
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
                if any(k in VIDEO | AUDIO or k.startswith("sub:") for k, _ in paths):
                    self.unmatched += 1
                continue
            files = self.files.setdefault(str(item_id), Files())
            # Keep every group's sidecar path, even when a playlist was excluded above.
            files.metadata_paths.append(directory / f"{stem}.info.json")
            files.info = info or files.info
            for kind, path in paths:
                if kind in VIDEO:
                    files.video = path
                elif kind in AUDIO:
                    files.audio = True
                elif kind in IMAGES:
                    files.thumbnail = True
                elif kind.startswith("sub:"):
                    files.subtitles[kind[4:]] = path
                    files.subtitle_paths.add(path)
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
