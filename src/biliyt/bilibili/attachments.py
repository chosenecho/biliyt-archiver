"""Bilibili comment pictures and dynamic card covers (DATA_CONTRACT §13.3)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from PIL import Image, ImageSequence

from .client import BilibiliApiError, BilibiliAuthError, BilibiliRiskControlError, BilibiliWebClient
from .render import (
    ImageLocalizer,
    extract_dynamic_image_urls,
    normalize_url,
    render_comments_markdown,
    render_dynamic_markdown,
)

if TYPE_CHECKING:
    from ..config import ResolvedTarget
    from ..state import FailedRecord
    from .archiver import BilibiliArchiver, ExtendedModuleStats

_EXT = {
    "JPEG": "jpg",
    "PNG": "png",
    "WEBP": "webp",
    "GIF": "gif",
    "AVIF": "avif",
    "BMP": "bmp",
    "MPO": "mpo",
    "TIFF": "tiff",
    "ICO": "ico",
    "JPEG2000": "jp2",
}
_FORMATS = [fmt for fmt in _EXT if fmt != "MPO"]  # Pillow detects MPO via JPEG.
_MAX_BYTES = 64 << 20


class _AttachmentError(ValueError):
    """Local diagnostic safe for reports, never interpolates untrusted values."""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _local(root: Path, path: Path) -> Path:
    relative = path.relative_to(root)
    if any(":" in part or part == ".." for part in relative.parts) or path.resolve() != root.resolve() / relative:
        raise _AttachmentError("附件路径越界或为链接")
    return path


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _json(data: Any) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()


def _url(raw: str) -> str:
    if not isinstance(raw, str) or re.search(r"[\x00-\x20\x7f\\]", raw):
        raise _AttachmentError("非法图片地址")
    url = normalize_url(raw)
    if url.startswith("http:"):
        url = "https:" + url[5:]
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not re.fullmatch(
        r"(?:[a-zA-Z0-9-]+\.)+(?:hdslb|biliimg|bilibili)\.com", parsed.netloc, re.I | re.ASCII
    ):
        raise _AttachmentError("非 B 站图片地址")
    return url


def _comments(doc):
    section = f"{doc['type']}:{doc['oid']}"
    seen = set()
    for group in ("pinned", "up_replied", "top"):
        for root in doc.get(group) or []:
            for item in (root, *(root.get("replies") or [])):
                pid = str(item.get("rpid_str") or item["rpid"])
                if pid in seen:
                    continue
                seen.add(pid)
                for pos, pic in enumerate((item.get("content") or {}).get("pictures") or [], 1):
                    yield (
                        pic["img_src"],
                        dict(
                            section=section,
                            rpid=pid,
                            position=pos,
                            width=pic.get("img_width"),
                            height=pic.get("img_height"),
                        ),
                    )


def _cards(doc):
    for source, item in (("author", doc), ("forwarded", doc.get("orig"))):
        dynamic = ((item or {}).get("modules") or {}).get("module_dynamic") or {}
        for field in ("major", "additional"):
            for name, payload in (dynamic.get(field) or {}).items():
                if name not in ("archive", "common") and isinstance(payload, dict) and payload.get("cover"):
                    yield payload["cover"], [str(doc["id_str"]), source, name]


def _error(stats, label, exc):
    stats.failed += 1
    status = getattr(exc, "http_status", None)
    message = f"HTTP {status}" if status else type(exc).__name__
    if isinstance(exc, _AttachmentError):
        message = str(exc)
    stats.errors.append(f"{label}: {message}")


def _discover(root, cards, previous, stats):
    patterns = (
        ("dynamics/*/dynamic.json",)
        if cards
        else (
            "*.comments.json",
            "videos/*.comments.json",
            "articles/*/comments.json",
            "dynamics/*/comments.json",
            "comments/*-*.json",
        )
    )
    links: dict[str, list] = {}
    pages = {}
    prior_ids = {ref[0] if cards else ref["section"] for refs in previous.values() for ref in refs}
    refreshed = set()
    positions = {}
    for pattern in patterns:
        for path in sorted(root.glob(pattern)):
            try:
                doc = json.loads(_local(root, path).read_bytes())
                identity = str(doc["id_str"]) if cards else f"{doc['type']}:{doc['oid']}"
                if cards and identity in refreshed:
                    continue
                refs = []
                for raw, ref in _cards(doc) if cards else _comments(doc):
                    try:
                        refs.append((_url(raw), ref))
                    except ValueError as exc:
                        _error(stats, path.name, exc)
                refreshed.add(identity)
                for url, ref in refs:
                    if not cards:
                        position = (identity, ref["rpid"], ref["position"])
                        if position in positions:
                            if positions[position] != url:
                                _error(stats, path.name, _AttachmentError("同一评论图片位置存在不同来源"))
                            continue
                        positions[position] = url
                    links.setdefault(url, []).append(ref)
                if refs or identity in prior_ids:
                    pages[path] = refs
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                _error(stats, path.name, exc)

    # A separately delivered mapping remains usable without its source JSON.
    for url, refs in previous.items():
        if not isinstance(refs, list):
            raise _AttachmentError("无效的图片引用数组")
        for ref in refs:
            if (ref[0] if cards else ref["section"]) not in refreshed:
                links.setdefault(url, []).append(ref)
    return links, pages


def _inspect(data):
    if not 0 < len(data) <= _MAX_BYTES:
        raise _AttachmentError("图片大小异常")
    with Image.open(io.BytesIO(data), formats=_FORMATS) as im:
        ext, size = _EXT[im.format], im.size
        im.verify()
    with Image.open(io.BytesIO(data), formats=_FORMATS) as im:
        pixels = 0
        for frame in ImageSequence.Iterator(im):
            pixels += frame.width * frame.height
            if pixels > 256_000_000:
                raise _AttachmentError("图片解码量超限")
            frame.load()
    digest = _sha(data)
    return dict(
        sha256=digest, path=f"objects/{digest[:2]}/{digest}.{ext}", size=len(data), width=size[0], height=size[1]
    )


def _existing(folder, row, checked):
    name = row["path"]
    if not re.fullmatch(r"objects/[a-f0-9]{2}/[a-f0-9]{64}\.[a-z0-9]+", name):
        raise _AttachmentError("对象路径非法")
    path = _local(folder, folder / name)
    if not path.is_file() or path.stat().st_size > _MAX_BYTES:
        return False
    if name not in checked:
        try:
            checked[name] = _inspect(path.read_bytes())
        except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
            return False
    return all(row.get(k) == v for k, v in checked[name].items())


def _store(folder, data):
    row = _inspect(data)
    path = _local(folder, folder / row["path"])
    if path.exists():
        if path.stat().st_size != len(data) or path.read_bytes() != data:
            raise _AttachmentError("已有对象冲突，拒绝覆盖")
    else:
        _write(path, data)
    return row


def _markdown(root, path, refs, valid, folder, client):
    md = _local(root, path.with_suffix(".md"))
    if not md.is_file():
        return
    current = md.read_text(encoding="utf-8")
    marker = "\n<!-- biliyt:attachments "
    if not refs and marker not in current:
        return
    doc = json.loads(path.read_bytes())
    cards = path.name == "dynamic.json"
    base = (
        render_dynamic_markdown(doc)
        if cards
        else render_comments_markdown(
            title=doc.get("carrier_title") or "",
            oid=doc["oid"],
            rtype=doc["type"],
            bundle=doc,
            up_uid=doc.get("up_uid"),
        )
    )
    body, sep, footer = current.rpartition(marker)
    if cards and current != base and body != base:
        images = _local(root, path.parent / "images")
        localized = ImageLocalizer(client).localize(extract_dynamic_image_urls(doc), images, dry_run=True)
        base = render_dynamic_markdown(doc, localized)
    if current != base:
        if not sep or body != base:
            return
        signature, _, content = footer.partition(" -->\n")
        if signature != _sha(content.encode()):
            return
    lines = []
    for url, ref in refs:
        row = valid.get(url)
        if row:
            rel = Path(os.path.relpath(folder / row["path"], md.parent)).as_posix()
            label = " ".join(ref[1:]) if cards else f"评论 {ref['rpid']} 图 {ref['position']}"
            label = re.sub(r"[^\w :.-]", "", label)
            lines.append(f"![{label}]({rel})")
    updated = base
    if lines:
        content = "\n\n".join(lines) + "\n"
        updated += marker + _sha(content.encode()) + " -->\n" + content
    if current != updated:
        _write(md, updated.encode())


def _mapping(path):
    if not path.exists():
        return {}
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise _AttachmentError("图片清单格式错误")
    return data


def _ledger(path):
    rows = {}
    if path.exists():
        for line in path.read_bytes().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            key = row["url_sha256"]
            if key in rows or not re.fullmatch("[a-f0-9]{64}", key):
                raise _AttachmentError("重复或非法来源摘要")
            rows[key] = row
    return rows


def _valid_evidence(path, key, entry):
    raw = path.read_bytes()
    if _sha(raw) != entry["evidence_sha256"]:
        return False
    doc = json.loads(raw)
    return bool(entry["reason"]) and doc.get("key") == key and doc.get("reason") == entry["reason"]


def _queue_url(url):
    # FailedRecord.url appears in reports. Keep signed queries local to links.json.
    return "biliyt://image/" + _sha(url.encode())


def _missing(folder, key, status):
    reason = f"http_{status}"
    payload = _json(dict(key=key, reason=reason))
    filename = f"evidence/{key}-{status}.json"
    path = _local(folder, folder / filename)
    if path.exists():
        if path.read_bytes() != payload:
            raise _AttachmentError("已有证据冲突")
    else:
        _write(path, payload)
    return dict(reason=reason, evidence=filename, evidence_sha256=_sha(payload))


def sync_attachments(
    archiver: BilibiliArchiver,
    target: ResolvedTarget,
    client: BilibiliWebClient,
    kind: str,
    *,
    full: bool = False,
    limit_override: int | None = None,
    dry_run: bool = False,
    record: FailedRecord | None = None,
) -> ExtendedModuleStats:
    """Refresh local references and fill missing sources. Full also retries documented absences."""
    from .archiver import ExtendedModuleStats, _ModuleInterrupted

    if kind not in ("comment_images", "card_images"):
        raise _AttachmentError("未知附件类别")
    stats = ExtendedModuleStats()
    archiver._emit("ext_module_start", target=target, module=kind)
    root = target.download_dir
    try:
        folder = _local(root, root / kind)
        mapping = _local(folder, folder / "links.json")
        ledger = _local(folder, folder / "images.jsonl")
        unavailable = _local(folder, folder / "unavailable.json")
        previous = _mapping(mapping)
        rows = _ledger(ledger)
        missing = _mapping(unavailable)
        # Retry only a mapped source, without scanning unrelated snapshots or objects.
        if record is not None and previous:
            links, pages = previous, {}
        else:
            links, pages = _discover(root, kind == "card_images", previous, stats)
        if record is not None and (
            record.target_id != target.id
            or record.item_type != kind
            or not any(record.url in (url, _queue_url(url)) for url in links)
        ):
            raise _AttachmentError("重试来源不在本地映射中")
        if not dry_run and (links != previous or list(links) != list(previous)):
            _write(mapping, _json(links))
        queued = {r.url for r in archiver.state.load_failed(target.id) if r.item_type == kind}
        checked = {}
        valid = {}
        pending = 0
        changed = 0
        old_missing = missing.copy()

        def flush():
            nonlocal changed
            if changed:
                _write(ledger, b"".join((json.dumps(r) + "\n").encode() for r in rows.values()))
                changed = 0
            if missing != old_missing:
                _write(unavailable, _json(missing))
                old_missing.clear()
                old_missing.update(missing)

        try:
            for url in links:
                key = _sha(url.encode())
                queue_url = _queue_url(url)
                if record is not None and record.url not in (url, queue_url):
                    continue
                stats.discovered += 1
                try:
                    if key in rows and _existing(folder, rows[key], checked):
                        valid[url] = rows[key]
                        stats.already_archived += 1
                    else:
                        if key in missing and not full and record is None and key not in rows:
                            evidence = missing[key]
                            path = _local(folder, folder / evidence["evidence"])
                            if path.is_file() and _valid_evidence(path, key, evidence):
                                stats.closed += 1
                                continue
                        if limit_override is not None and pending >= limit_override:
                            continue
                        pending += 1
                        source = _url(url)
                        if dry_run:
                            continue
                        data = client.download_image(source)
                        row = _store(folder, data)
                        checked[row["path"]] = row
                        valid[url] = rows[key] = {**rows.get(key, {}), **row, "url_sha256": key}
                        changed += 1
                        stats.saved += 1
                    if not dry_run:
                        missing.pop(key, None)
                        completed = queued.intersection((url, queue_url))
                        if changed >= 64 or completed:
                            flush()
                        for entry in completed:
                            archiver.state.remove_failure(target.id, entry, item_type=kind)
                except Exception as exc:
                    interrupted = isinstance(exc, (BilibiliAuthError, BilibiliRiskControlError))
                    if not interrupted:
                        _error(stats, f"{kind} {key}", exc)
                    if dry_run:
                        continue
                    archiver.state.record_failure(
                        target_id=target.id,
                        platform=target.platform.value,
                        url=queue_url,
                        video_id=key,
                        title=kind,
                        error=type(exc).__name__ if interrupted else stats.errors[-1],
                        item_type=kind,
                    )
                    if interrupted:
                        raise
                    if isinstance(exc, BilibiliApiError) and exc.http_status in (404, 410):
                        if key not in rows and key not in missing:
                            missing[key] = _missing(folder, key, exc.http_status)
        finally:
            flush()

        if not dry_run and record is None:
            for path, refs in pages.items():
                try:
                    _markdown(root, path, refs, valid, folder, client)
                except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
                    _error(stats, path.name, exc)
    except (BilibiliAuthError, BilibiliRiskControlError) as exc:
        raise _ModuleInterrupted(kind, stats, exc) from exc
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        _error(stats, kind, exc)
    finally:
        archiver._emit("ext_module_done", target=target, module=kind, stats=stats)
    return stats
