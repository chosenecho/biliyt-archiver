"""Independent Bilibili AU submissions. The registry is committed last per song."""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from PIL import Image

from ..config import ResolvedTarget
from ..state import FailedRecord
from .archiver import BilibiliArchiver, ExtendedModuleStats, _ModuleInterrupted
from .client import BilibiliAuthError, BilibiliRiskControlError, BilibiliWebClient

_API = "https://www.bilibili.com/audio/music-service-c/web/"
_LIST = "https://api.bilibili.com/audio/music-service/web/song/upper"
_CIRCUIT = (BilibiliAuthError, BilibiliRiskControlError)
_AUDIO = {"mov": "m4a", "m4a": "m4a", "mp4": "m4a", "flac": "flac", "mp3": "mp3",
          "ogg": "ogg", "aac": "aac", "wav": "wav"}
_IMAGES = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif", "AVIF": "avif"}


def _number(value: Any) -> str:
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise ValueError("无效音乐标识")
    return str(value)


def music_items(client: BilibiliWebClient, uid: int) -> Iterator[dict[str, Any]]:
    seen: set[str] = set()
    pn = 1
    while True:
        page = client.get_json(_LIST, params={"uid": uid, "pn": pn, "ps": 30, "order": 1},
                               referer=f"https://space.bilibili.com/{uid}/audio")
        rows = page.get("data")
        try:
            pages = int(page.get("pageCount", -1))
            total = int(page["totalSize"]) if page.get("totalSize") is not None else None
            current = int(page.get("curPage", pn))
        except (ValueError, TypeError) as exc:
            raise ValueError("音乐分页数据无效") from exc
        if pn == 1:
            expected = pages, total
        if (pages, total) != expected or (current != pn and not (pages == current == 0)) or pages < 0:
            raise ValueError("音乐分页信息异常或发生变化")
        if rows is None and "data" in page and not total and pages <= 1:
            return
        if not isinstance(rows, list) or (not pages and rows):
            raise ValueError("音乐列表结构异常")
        before = len(seen)
        for row in rows:
            if not isinstance(row, dict) or str(row.get("uid", uid)) != str(uid):
                raise ValueError("音乐列表投稿人异常")
            sid = _number(row.get("id"))
            if sid not in seen:
                seen.add(sid)
                yield row
        if (pn > 1 or pn < pages) and len(seen) == before:
            raise ValueError("音乐分页没有进展")
        if pn >= pages:
            if total is not None and len(seen) != total:
                raise ValueError(f"音乐列表不完整，取得 {len(seen)}/{total}")
            return
        pn += 1


def _dynamic_links(root: Path, uid: int) -> dict[str, str]:
    links = {}
    for path in sorted((root / "dynamics").glob("*/dynamic.json")):
        try:
            item = json.loads(path.read_bytes())
            basic = item.get("basic") or {}
            modules = item.get("modules") or {}
            author = modules.get("module_author") or {}
            if str(author.get("mid", uid)) != str(uid):
                continue
            direct = (modules.get("module_dynamic") or {}).get("major") or {}
            sid = (direct.get("music") or {}).get("id")
            if str(basic.get("comment_type")) == "14":
                oid = _number(basic.get("comment_id_str"))
                if sid and str(sid) != oid:
                    continue
                sid = oid
            sid = _number(sid)
            links.setdefault("au" + sid, _number(item.get("id_str")))
        except (OSError, ValueError, AttributeError):
            continue
    return links


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _json(path: Path, data: dict) -> None:
    _write(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


def _download(client: BilibiliWebClient, url: str, ref: str, cap: int) -> bytes:
    if url.startswith("//"):
        url = "https:" + url
    try:
        data, mime = client.download_asset(url, referer=ref, max_bytes=cap)
    except _CIRCUIT:
        raise
    except Exception as exc:
        raise ValueError(f"音乐资源下载失败 ({type(exc).__name__})") from None
    if not 0 < len(data) <= cap or mime in {"text/html", "application/json"}:
        raise ValueError("音乐资源大小或类型异常")
    return data


def _probe(path: Path, duration: float) -> tuple[str, dict]:
    raw = subprocess.check_output([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-format_whitelist",
        "mov,mp4,m4a,3gp,3g2,mj2,mp3,flac,ogg,aac,wav", "-show_entries",
        "format=duration,size,bit_rate,format_name:stream=codec_type,codec_name,sample_rate",
        "-of", "json", str(path),
    ], stderr=subprocess.PIPE, timeout=60)
    info = json.loads(raw)
    fmt = info["format"]
    actual = float(fmt["duration"])
    if not (math.isfinite(actual) and actual > 0 and abs(actual - duration) < 2
            and int(fmt["size"]) == path.stat().st_size
            and any(s.get("codec_type") == "audio" for s in info["streams"])):
        raise ValueError("音乐时长、大小或音轨校验失败")
    return _AUDIO[fmt["format_name"].split(",")[0]], info


def _check_replacement(path: Path, data: bytes, files: dict) -> None:
    name = f"{path.parent.name}/{path.name}"
    if any(Path(key).with_suffix("") == Path(name).with_suffix("") and key != name
           and not key.endswith(".json") and path.suffix != ".json" for key in files):
        raise ValueError(f"补采文件扩展名与原登记不符 {name}")
    expected = files.get(name)
    if expected and (len(data) != expected["size"] or hashlib.sha256(data).hexdigest() != expected["sha256"]):
        raise ValueError(f"补采文件与原登记不符 {name}")


def _fetch_audio(client: BilibiliWebClient, folder: Path, ref: str, duration: float, files: dict) -> tuple[Path, dict]:
    sid = int(folder.name[2:])
    last = "没有音频地址"
    for params in ({"sid": sid, "quality": 2, "privilege": 2}, {"sid": sid}):
        try:
            play = client.get_json(_API + "url", params=params, referer=ref)
            size = int(play.get("size") or 0)
            cdns = play.get("cdns")
            if not isinstance(cdns, list):
                raise ValueError("缺少 CDN 列表")
        except _CIRCUIT:
            raise
        except Exception as exc:
            last = type(exc).__name__
            continue
        for url in cdns:
            try:
                data = _download(client, url, ref, 256 << 20)
                if size and size != len(data):
                    raise ValueError("音乐字节数不符")
                with NamedTemporaryFile(dir=folder, delete=False) as out:
                    tmp = Path(out.name)
                try:
                    tmp.write_bytes(data)
                    ext, probe = _probe(tmp, duration)
                    path = folder / f"{folder.name}.{ext}"
                    _check_replacement(path, data, files)
                    tmp.replace(path)
                    return path, probe
                finally:
                    tmp.unlink(missing_ok=True)
            except _CIRCUIT:
                raise
            except FileNotFoundError:
                raise
            except Exception as exc:
                last = type(exc).__name__
    raise ValueError(f"未取得有效音频 ({last})")


def _digest(path: Path) -> dict:
    with path.open("rb") as f:
        return {"size": path.stat().st_size, "sha256": hashlib.file_digest(f, "sha256").hexdigest()}


def _existing(folder: Path, stem: str, extensions: set[str]) -> Path | None:
    paths = [folder / f"{stem}.{ext}" for ext in extensions if (folder / f"{stem}.{ext}").is_file()]
    if len(paths) > 1:
        raise ValueError(f"{stem} 有多个文件，无法确定原件")
    return paths[0] if paths else None


def _cover_ext(data: bytes) -> str:
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        return _IMAGES[image.format]


def _save(client: BilibiliWebClient, root: Path, uid: int, key: str, previous: dict,
          dynamic: str | None, dry_run: bool, full: bool) -> tuple[dict | None, bool]:
    folder = root / key
    ref = f"https://www.bilibili.com/audio/{key}"
    sid = key[2:]
    meta = folder / f"{key}.json"
    old_files = previous.get("files", {})
    repaired = False
    if meta.is_file():
        detail = json.loads(meta.read_bytes())
    elif dry_run:
        return None, True
    else:
        detail = client.get_json(_API + "song/info", params={"sid": int(sid)}, referer=ref)
    if str(detail.get("id")) != sid or str(detail.get("uid")) != str(uid):
        raise ValueError("音乐详情 ID 或投稿人不符")
    duration = float(detail["duration"])
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("音乐时长异常")
    if not meta.exists():
        data = (json.dumps(detail, ensure_ascii=False, indent=2) + "\n").encode()
        _check_replacement(meta, data, old_files)
        _write(meta, data)
        repaired = True
    paths = [meta]
    audio = _existing(folder, key, set(_AUDIO.values()))
    if not audio:
        if dry_run:
            return None, True
        audio, probe = _fetch_audio(client, folder, ref, duration, old_files)
        repaired = True
    else:
        probe = previous.get("probe")
        if full or not probe or not previous.get("files", {}).get(f"{key}/{audio.name}"):
            ext, probe = _probe(audio, duration)
            if audio.suffix != "." + ext:
                raise ValueError("音乐扩展名与实际容器不符")
    paths.append(audio)
    cover = _existing(folder, "cover", set(_IMAGES.values()))
    if detail.get("cover") and not cover:
        if dry_run:
            return None, True
        data = _download(client, detail["cover"], ref, 30 << 20)
        cover = folder / ("cover." + _cover_ext(data))
        _check_replacement(cover, data, old_files)
        _write(cover, data)
        repaired = True
    if cover:
        if full or not previous:
            if cover.suffix != "." + _cover_ext(cover.read_bytes()):
                raise ValueError("封面扩展名不符")
        paths.append(cover)
    lyric = folder / "lyrics.lrc"
    if detail.get("lyric") and not lyric.is_file():
        if dry_run:
            return None, True
        data = _download(client, detail["lyric"], ref, 1 << 20)
        if not data.decode("utf-8-sig").strip() or data.lstrip().startswith((b"<", b"{")):
            raise ValueError("歌词格式异常")
        _check_replacement(lyric, data, old_files)
        _write(lyric, data)
        repaired = True
    if lyric.is_file():
        paths.append(lyric)
    files = {p.relative_to(root).as_posix(): _digest(p) for p in paths}
    for name, fingerprint in previous.get("files", {}).items():
        if name not in files or files[name] != fingerprint:
            raise ValueError(f"音乐原件与登记不符，保留原登记 {name}")
    return {**previous, "id": key, "owner": detail["uid"], "title": detail["title"],
            "dynamic": previous.get("dynamic") or dynamic, "comment_key": f"14:{sid}",
            "probe": probe, "files": files}, repaired


def sync_music(archiver: BilibiliArchiver, target: ResolvedTarget, client: BilibiliWebClient, uid: int,
               *, full: bool = False, limit_override: int | None = None, dry_run: bool = False,
               record: FailedRecord | None = None) -> ExtendedModuleStats:
    stats = ExtendedModuleStats()
    archiver._emit("ext_module_start", target=target, module="music")
    root = target.download_dir / "audio"
    registry = root / "registry.json"
    try:
        document = json.loads(registry.read_bytes()) if registry.exists() else {"total": 0, "items": []}
        entries = {entry["id"]: entry for entry in document["items"]}
        if len(entries) != document["total"] or len(entries) != len(document["items"]):
            raise ValueError("音乐登记计数异常")
        if record:
            if record.target_id != target.id or not re.fullmatch(r"au[1-9][0-9]*", record.video_id or ""):
                raise ValueError("无效音乐重试 ID")
            if record.url != f"https://www.bilibili.com/audio/{record.video_id}":
                raise ValueError("音乐重试地址与 ID 不符")
            items = iter([{"id": record.video_id[2:]}])
        else:
            items = music_items(client, uid)
        pending = 0
        links = None
        for item in items:
            if links is None:
                links = _dynamic_links(target.download_dir, uid)
            key = "au" + _number(item["id"])
            ref = f"https://www.bilibili.com/audio/{key}"
            stats.discovered += 1
            try:
                entry, repaired = _save(client, root, uid, key, entries.get(key, {}), links.get(key), dry_run, full)
                if not repaired and entry == entries.get(key):
                    stats.already_archived += 1
                else:
                    pending += 1
                    if not dry_run:
                        updated = {**entries, key: entry}
                        _json(registry, {**document, "total": len(updated), "items": list(updated.values())})
                        entries = updated
                        stats.saved += 1
                        archiver._try_index(target, "music", key, lambda db: db.index_text_file(
                            target, root / key / f"{key}.json", "audio"
                        ))
                if not dry_run:
                    archiver.state.append_namespace_archive(target.id, "music", key)
                    archiver.state.remove_failure(target.id, ref, item_type="music")
                if limit_override is not None and pending >= limit_override:
                    break
            except Exception as exc:
                if not dry_run:
                    archiver.state.record_failure(target_id=target.id, platform=target.platform.value,
                                                  url=ref, video_id=key, title=item.get("title") or key,
                                                  error=str(exc), item_type="music")
                if isinstance(exc, _CIRCUIT):
                    raise
                stats.failed += 1
                stats.errors.append(f"{key}: {exc}")
    except _CIRCUIT as exc:
        raise _ModuleInterrupted("music", stats, exc) from exc
    except Exception as exc:
        stats.failed += 1
        stats.errors.append(f"音乐列表或登记: {exc}")
    finally:
        archiver._emit("ext_module_done", target=target, module="music", stats=stats)
    return stats
