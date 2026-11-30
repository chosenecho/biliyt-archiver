"""One interpretation of saved artifacts for sync, repair and offline rebuild.

Manifests own attachment identity and paths. Legacy discovery is read-only and
uses sibling filenames only when no manifest owns that content item.
Callers own the writer lock and database lifetime; indexing never uses network.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .artifacts import Artifact, ArtifactManifest, ArtifactStore, public_url
from .bilibili.identifiers import bv_to_av
from .bilibili.render import extract_profile_banner_url, normalize_url
from .config import ResolvedTarget
from .db import ArchiveDB, _import_profile_payload, extract_srt_plain_text
from .platform import extract_bilibili_uid

SavedItem = ArtifactManifest


class _LegacyItem(ArtifactManifest):
    """Old directories cannot prove that an undiscovered attachment was removed."""


_COUNTS = {"profile": "profiles", "video": "videos", "dynamic": "dynamics",
           "article": "articles", "favorite": "favorites", "comment": "comments"}
_SUBTITLE_ORDER = ("ai-zh", "zh-Hans", "zh-CN", "zh", "zh-Hant", "en")


def _read_object(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Metadata must be a JSON object: {path.name}")
    return data


def _metadata(store: ArtifactStore, item: SavedItem) -> Path:
    relative = item.context.get("metadata_path") or next(
        (a.path for a in item.artifacts if a.kind == "metadata" and a.path), None,
    )
    if not relative:
        raise ValueError("Manifest has no metadata path")
    return store.resolve(str(relative))


def _subtitle_key(artifact: Artifact) -> tuple[int, str, str]:
    language = artifact.language or ""
    try:
        priority = _SUBTITLE_ORDER.index(language)
    except ValueError:
        priority = len(_SUBTITLE_ORDER)
    return priority, language, artifact.path or ""


def _existing(store: ArtifactStore, item: SavedItem, kind: str) -> list[Artifact]:
    return sorted(
        (a for a in item.artifacts if a.kind == kind and a.status == "complete"
         and a.path and store.resolve(a.path).is_file()),
        key=_subtitle_key if kind == "subtitle" else lambda a: a.path or "",
    )


def index_saved_item(db: ArchiveDB, target: ResolvedTarget, item: SavedItem) -> int:
    """Index one saved item; invalid identities and paths raise before writing.

    Missing/disabled attachments remain absent; sibling files never override a
    manifest. Video attachment fields are replaced, including removal of stale
    subtitle search entries. Legacy callers can opt into merge behavior through
    the compatibility helper, not through persisted manifest context.
    """
    if item.target_id != target.id:
        raise ValueError("Manifest belongs to a different target")
    if item.schema_version != 1 or item.kind not in _COUNTS:
        raise ValueError("Unsupported manifest schema or content kind")
    store = ArtifactStore(target.download_dir, target.id)
    # Validate every coordinate, even one not selected for the current index.
    for artifact in item.artifacts:
        if artifact.path:
            store.resolve(artifact.path)
    for key in ("metadata_path", "markdown_path", "image_dir"):
        if item.context.get(key):
            store.resolve(str(item.context[key]))
    metadata = _metadata(store, item)
    data = _read_object(metadata)

    def path(kind: str) -> str | None:
        found = _existing(store, item, kind)
        return found[0].path if found else None

    uid = extract_bilibili_uid(target.source)
    if item.kind == "video":
        identity = str(data.get("id") or data.get("display_id") or "")
        if not identity or identity != item.item_id:
            raise ValueError(f"Video identity mismatch: expected {item.item_id}, got {identity!r}")
        subtitle = path("subtitle")
        db.upsert_video(
            target_id=target.id, platform=target.platform.value, info=data,
            video_relpath=path("media"), info_json_relpath=store.relative(metadata),
            subtitle_relpath=subtitle, thumbnail_relpath=path("thumbnail"),
            subtitle_text=extract_srt_plain_text(store.resolve(subtitle)) if subtitle else "",
            replace_artifacts=not isinstance(item, _LegacyItem),
        )
        return 1
    markdown_relative = path("markdown")
    markdown_path = store.resolve(str(markdown_relative)) if markdown_relative else None
    markdown = markdown_path.read_text(encoding="utf-8") if markdown_path and markdown_path.is_file() else ""
    images = [a.path for a in _existing(store, item, "image")]
    folder = store.relative(metadata.parent)
    if item.kind == "dynamic":
        if str(data.get("id_str") or "") != item.item_id:
            raise ValueError("Dynamic identity mismatch")
        db.upsert_dynamic(target_id=target.id, item=data, markdown_content=markdown,
                          images_relpaths=images, folder_relpath=folder)
    elif item.kind == "article":
        identity = str(data.get("cv_id") or (data.get("meta") or data).get("id") or "")
        if not identity or identity.removeprefix("cv") != item.item_id.removeprefix("cv"):
            raise ValueError("Article identity mismatch")
        db.upsert_article(target_id=target.id, payload=data, markdown_content=markdown,
                          images_relpaths=images, folder_relpath=folder)
    elif item.kind == "profile":
        if ((not isinstance(item, _LegacyItem) and data.get("snapshot_id") != item.item_id)
                or (data.get("snapshot_id") and data["snapshot_id"] != item.item_id)):
            raise ValueError("Profile snapshot identity mismatch")
        if "collections" not in data:
            collections = store.resolve("profile/collections.json")
            data["collections"] = json.loads(collections.read_text(encoding="utf-8")) if collections.is_file() else []
        user = data.get("user_info") or {}
        mapping = {public_url(normalize_url(a.source_url)): a.path
                   for a in _existing(store, item, "image") if a.source_url}
        sources = {
            "avatar_relpath": normalize_url(str(user.get("face") or "")),
            "banner_relpath": extract_profile_banner_url(user),
        }
        for name, source in sources.items():
            if not isinstance(item, _LegacyItem) or mapping:
                data[name] = mapping.get(public_url(source)) if source else None
        _import_profile_payload(db, data, target.id, target.platform.value, uid, target.download_dir,
                                replace_artifacts=not isinstance(item, _LegacyItem))
    elif item.kind == "favorite":
        identity = str((data.get("folder") or {}).get("id") or "")
        if not identity or identity != item.item_id:
            raise ValueError("Favorite identity mismatch")
        db.upsert_favorite_folder(target_id=target.id, folder=data.get("folder") or {}, medias=data.get("medias") or [])
    elif item.kind == "comment":
        oid = str(item.context.get("oid") or data.get("oid") or "")
        rtype = int(item.context.get("rtype") or data.get("type") or 1)
        carrier_kind = str(item.context.get("carrier_kind") or "video")
        accepted_ids = {f"{carrier_kind}:{oid}", f"{carrier_kind}:{rtype}:{oid}"}
        if item.item_id not in accepted_ids:
            raise ValueError("Comment manifest identity mismatch")
        if not oid or (data.get("oid") is not None and str(data["oid"]) != oid):
            raise ValueError("Comment carrier identity mismatch")
        if data.get("type") is not None and int(data["type"]) != rtype:
            raise ValueError("Comment carrier type mismatch")
        return db.upsert_comments(target_id=target.id, carrier_kind=str(item.context.get("carrier_kind") or "video"),
                                  oid=oid, rtype=rtype, carrier_title=str(item.context.get("title") or item.item_id),
                                  source_url=item.source_url, bundle=data, up_uid=uid)
    return 0 if item.kind == "profile" and data.get("history_only") else 1


def _legacy_item(store: ArtifactStore, kind: str, identity: str, metadata: Path,
                 *, source: str = "", markdown: Path | None = None,
                 images: Path | None = None, context: dict[str, Any] | None = None) -> SavedItem:
    artifacts = [Artifact("metadata", "complete", store.relative(metadata))]
    coordinates = {"metadata_path": store.relative(metadata), **(context or {})}
    if markdown and markdown.is_file():
        artifacts.append(Artifact("markdown", "complete", store.relative(markdown)))
        coordinates["markdown_path"] = store.relative(markdown)
    if images and images.is_dir():
        artifacts.extend(Artifact("image", "complete", store.relative(p)) for p in sorted(images.iterdir()) if p.is_file())
    return _LegacyItem(store.target_id, kind, identity, source, artifacts, context=coordinates)


def legacy_video_item(target: ResolvedTarget, info_file: Path,
                      *, paths: dict[str, Path | str | None] | None = None) -> SavedItem:
    """Compatibility entry for a target's legacy video metadata."""
    return discover_legacy_video(ArtifactStore(target.download_dir, target.id), info_file, paths=paths)


def discover_legacy_video(store: ArtifactStore, info_file: Path,
                          *, paths: dict[str, Path | str | None] | None = None) -> SavedItem:
    """Discover the same existing attachments for legacy repair and rebuild."""
    from .db import _archive_path, _find_best_subtitle, _find_sibling_by_ext

    store.relative(info_file)
    data = _read_object(info_file)
    identity = str(data.get("id") or data.get("display_id") or "")
    if not identity:
        raise ValueError("video metadata requires an id")
    item = _legacy_item(store, "video", identity, info_file, source=public_url(str(data.get("webpage_url") or "")))
    stem = info_file.name.removesuffix(".info.json")
    siblings = {
        "media": _find_sibling_by_ext(info_file.parent, stem, (".mp4", ".mkv", ".webm")),
        "subtitle": _find_best_subtitle(info_file.parent, stem),
        "thumbnail": _find_sibling_by_ext(info_file.parent, stem, (".jpg", ".png", ".webp")),
    }
    aliases = {
        "media": ("video", "media", "video_path", "media_path", "video_relpath"),
        "subtitle": ("subtitle", "subtitle_path", "subtitle_relpath"),
        "thumbnail": ("thumbnail", "thumbnail_path", "thumbnail_relpath"),
    }
    for kind, fallback in siblings.items():
        chosen = fallback
        for key in aliases[kind]:
            if paths is not None and key in paths:
                chosen = _archive_path(paths[key], store.root)
                break
        if chosen and chosen.is_file():
            item.artifacts.append(Artifact(kind, "complete", store.relative(chosen)))
    return item


def collect_saved_items(target: ResolvedTarget, *, errors: list[str]) -> Iterator[SavedItem]:
    """Read saved items without writes, manifest-first and deduplicated by identity."""
    store = ArtifactStore(target.download_dir, target.id)
    seen: set[tuple[str, str]] = set()
    owned_metadata: set[Path] = set()
    comment_paths: set[Path] = set()
    for manifest in store.manifests(errors=errors):
        key = manifest.kind, manifest.item_id
        if key in seen:
            errors.append(f"Duplicate manifest identity: {manifest.kind}/{manifest.item_id}")
            continue
        seen.add(key)
        try:
            if manifest.index_status == "disabled":
                continue
            metadata = _metadata(store, manifest)
            owned_metadata.add(metadata)
            if manifest.kind == "comment":
                comment_paths.add(metadata)
            yield manifest
        except (ValueError, OSError) as exc:
            errors.append(f"Manifest {manifest.kind}/{manifest.item_id}: {exc}")

    root = target.download_dir
    if not root.is_dir():
        return
    profiles = sorted((root / "profile" / "snapshots").glob("*.json"))
    if (root / "profile" / "profile.json").is_file():
        profiles.append(root / "profile" / "profile.json")
    sources = [("profile", p) for p in profiles]
    sources += [("video", p) for p in sorted(root.rglob("*.info.json"))]
    sources += [("dynamic", p) for p in sorted((root / "dynamics").glob("*/dynamic.json"))]
    sources += [("article", p) for p in sorted((root / "articles").glob("*/article.json"))]
    sources += [("favorite", p) for p in sorted((root / "favorites").glob("fav_*.json"))]
    for kind, metadata in sources:
        try:
            canonical = store.resolve(store.relative(metadata))
            data = _read_object(canonical)
            if kind == "video":
                item = legacy_video_item(target, canonical)
                aid = data.get("aid") or bv_to_av(item.item_id) or item.item_id
                if not item.source_url:
                    item.source_url = f"https://www.bilibili.com/video/{item.item_id}"
                comments = canonical.with_name(canonical.name.removesuffix(".info.json") + ".comments.json")
                carrier = {"carrier_kind": "video", "oid": str(aid or ""), "rtype": 1,
                           "title": str(data.get("title") or item.item_id)}
            else:
                identity = {
                    "profile": lambda: str(data.get("snapshot_id") or hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()),
                    "dynamic": lambda: str(data.get("id_str") or ""),
                    "article": lambda: "cv" + str(data.get("cv_id") or (data.get("meta") or data).get("id") or "").removeprefix("cv"),
                    "favorite": lambda: str((data.get("folder") or {}).get("id") or ""),
                }[kind]()
                if not identity or identity == "cv":
                    raise ValueError(f"{kind} metadata requires an id")
                item = _legacy_item(store, kind, identity, canonical,
                                    markdown=canonical.with_suffix(".md"), images=canonical.parent / "images")
                comments = canonical.with_name("comments.json")
                if kind == "dynamic":
                    basic = data.get("basic") or {}
                    carrier = {"carrier_kind": kind, "title": f"动态 {identity}",
                               "oid": str(basic.get("comment_id_str") or identity),
                               "rtype": int(basic.get("comment_type") or 17)}
                    item.source_url = f"https://t.bilibili.com/{identity}"
                elif kind == "article":
                    carrier = {"carrier_kind": kind, "title": str((data.get("meta") or {}).get("title") or identity),
                               "oid": identity.removeprefix("cv"), "rtype": 12}
                    item.source_url = f"https://www.bilibili.com/read/{identity}"
                else:
                    carrier = {"carrier_kind": kind, "title": identity}
            key = item.kind, item.item_id
            if canonical not in owned_metadata and key not in seen:
                seen.add(key)
                yield item
            if comments.is_file() and comments.resolve() not in comment_paths and kind in {"video", "dynamic", "article"}:
                bundle = _read_object(comments)
                carrier["oid"] = str(bundle.get("oid") or carrier.get("oid") or "")
                carrier["rtype"] = int(bundle.get("type") or carrier.get("rtype") or 1)
                if not carrier["oid"]:
                    continue
                comment_paths.add(comments.resolve())
                comment = _legacy_item(store, "comment", f"{kind}:{carrier['rtype']}:{carrier['oid']}", comments,
                                       source=item.source_url, context=carrier)
                yield comment
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            errors.append(f"{metadata}: {exc}")


def rebuild_saved_items(db: ArchiveDB, target: ResolvedTarget, *, errors: list[str]) -> dict[str, int]:
    counts = dict.fromkeys(_COUNTS.values(), 0)
    for item in collect_saved_items(target, errors=errors):
        try:
            counts[_COUNTS[item.kind]] += index_saved_item(db, target, item)
        except Exception as exc:
            errors.append(f"{item.kind}/{item.item_id}: {exc}")
    return counts
