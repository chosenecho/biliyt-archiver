"""Reconstruct target-local supplementary indexes exclusively from downloads."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .config import ResolvedTarget
from .outputs import is_temporary
from .platform import Platform

# Additive tables have no dependency on the presence of any carrier metadata.
TABLES = {
    "audio": """
        audio_id TEXT NOT NULL, uid TEXT, title TEXT, intro TEXT, duration REAL,
        dynamic_id TEXT, rtype INTEGER, oid TEXT, registered INTEGER NOT NULL,
        detail_relpath TEXT, media_relpath TEXT, cover_relpath TEXT, raw_json TEXT,
        PRIMARY KEY(target_id,audio_id)""",
    "audio_assets": """
        audio_id TEXT NOT NULL, relpath TEXT NOT NULL, size INTEGER, sha256 TEXT, status TEXT NOT NULL,
        PRIMARY KEY(target_id,relpath)""",
    "image_sources": """
        scope TEXT NOT NULL, url_sha256 TEXT NOT NULL, status TEXT NOT NULL,
        relpath TEXT, sha256 TEXT, size INTEGER, width INTEGER, height INTEGER,
        reason TEXT, evidence_relpath TEXT, evidence_sha256 TEXT,
        PRIMARY KEY(target_id,scope,url_sha256)""",
    "image_evidence": """
        scope TEXT NOT NULL, url_sha256 TEXT NOT NULL, kind TEXT NOT NULL,
        relpath TEXT, sha256 TEXT, size INTEGER, decoded INTEGER, width INTEGER, height INTEGER, status TEXT,
        PRIMARY KEY(target_id,scope,url_sha256,kind)""",
    "comment_images": """
        scope TEXT NOT NULL, url_sha256 TEXT NOT NULL, ref_index INTEGER NOT NULL,
        rtype INTEGER NOT NULL, oid TEXT NOT NULL, rpid TEXT NOT NULL, position INTEGER NOT NULL,
        width INTEGER, height INTEGER, PRIMARY KEY(target_id,scope,url_sha256,ref_index)""",
    "card_images": """
        scope TEXT NOT NULL, url_sha256 TEXT NOT NULL, ref_index INTEGER NOT NULL,
        dynamic_id TEXT NOT NULL, origin TEXT NOT NULL, kind TEXT NOT NULL, position INTEGER NOT NULL,
        PRIMARY KEY(target_id,scope,url_sha256,ref_index)""",
    "youtube_comment_sections": """
        video_id TEXT NOT NULL, channel TEXT, title TEXT, at TEXT, relpath TEXT NOT NULL,
        received INTEGER, scanned_roots INTEGER, duplicates INTEGER, not_selected INTEGER, reply_count INTEGER,
        replies_at_request_limit INTEGER, max_depth INTEGER, raw_json TEXT,
        PRIMARY KEY(target_id,video_id)""",
    "youtube_comments": """
        video_id TEXT NOT NULL, comment_id TEXT NOT NULL, parent TEXT NOT NULL, depth INTEGER NOT NULL,
        position INTEGER NOT NULL, is_pinned INTEGER, root_position INTEGER,
        text TEXT, author TEXT, author_id TEXT, time_text TEXT, timestamp INTEGER, raw_json TEXT,
        PRIMARY KEY(target_id,video_id,comment_id)""",
    "youtube_comment_status": """
        video_id TEXT NOT NULL, channel TEXT, at TEXT, status TEXT, partial INTEGER,
        sort_unconfirmed INTEGER, capped INTEGER, reported INTEGER, relpath TEXT NOT NULL, raw_json TEXT,
        PRIMARY KEY(target_id,video_id)""",
    "community_posts": """
        post_id TEXT NOT NULL, channel TEXT, author TEXT, text TEXT, published_relative TEXT,
        observed_at TEXT, url TEXT, relpath TEXT NOT NULL, raw_json TEXT,
        PRIMARY KEY(target_id,post_id)""",
    "community_images": """
        post_id TEXT NOT NULL, relpath TEXT NOT NULL, size INTEGER, position INTEGER,
        sha256 TEXT, width INTEGER, height INTEGER, status TEXT NOT NULL,
        PRIMARY KEY(target_id,relpath)""",
}


def ensure_tables(conn: sqlite3.Connection) -> None:
    for name, columns in TABLES.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {name} (target_id TEXT NOT NULL,{columns})")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_comment_images ON comment_images(target_id,rtype,oid,rpid,position)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_card_images ON card_images(target_id,dynamic_id,origin,kind,position)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audio_comments ON audio(target_id,rtype,oid)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audio_dynamic ON audio(target_id,dynamic_id)")


def _object(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Expected an object")
    return value


def _array(value: Any) -> list:
    if not isinstance(value, list):
        raise ValueError("Expected an array")
    return value


def _id(value: Any) -> str:
    if type(value) not in (int, str) or not re.fullmatch(r"[\w.-]+", str(value)):
        raise ValueError("Invalid identifier")
    return str(value)


def _section(value: Any) -> tuple[int, str]:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+:[0-9]+", value):
        raise ValueError("Invalid comment section")
    kind, oid = value.split(":")
    return int(kind), oid


def _digest(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch("[a-fA-F0-9]{64}", value):
        raise ValueError("Invalid SHA-256")
    return value.lower()


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


_IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif", ".bmp", ".jxl"}


class _Index:
    def __init__(self, conn: sqlite3.Connection, target: ResolvedTarget, errors: list[str] | None):
        self.conn = conn
        self.target = target
        self.root = target.download_dir
        self.base = self.root.resolve()
        self.errors = errors
        self.digests: dict[Path, str] = {}

    def error(self, path: Path, message: object) -> None:
        if self.errors is not None:
            self.errors.append(f"{path}: {message}")

    @contextmanager
    def record(self, path: Path) -> Iterator[None]:
        self.conn.execute("SAVEPOINT extra_record")
        try:
            yield
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            OverflowError,
            RecursionError,
            sqlite3.IntegrityError,
            sqlite3.ProgrammingError,
        ) as exc:
            self.conn.execute("ROLLBACK TO extra_record")
            self.error(path, exc)
        finally:
            self.conn.execute("RELEASE extra_record")

    def rel(self, path: Path) -> str:
        relative = path.relative_to(self.root)
        if ".biliyt" in relative.parts or is_temporary(self.target, path) or path.resolve() != self.base / relative:
            raise ValueError("Path is temporary or redirects outside the declared location")
        return relative.as_posix()

    def child(self, base: Path, name: str) -> Path:
        if (
            not isinstance(name, str)
            or re.search(r"[:\\\x00]", name)
            or any(part in {"", ".", ".."} or part.endswith((" ", ".")) for part in name.split("/"))
        ):
            raise ValueError("Invalid relative path")
        path = base / name
        self.rel(path)
        return path

    def files(self, folder: Path, pattern: str) -> Iterator[Path]:
        if is_temporary(self.target, folder):
            return
        paths = []
        with self.record(folder):
            self.rel(folder)
            paths = sorted(folder.glob(pattern))
        for path in paths:
            if is_temporary(self.target, path):
                continue
            try:
                self.rel(path)
                if path.is_file():
                    yield path
            except (OSError, ValueError) as exc:
                self.error(path, exc)

    def read(self, path: Path) -> dict:
        self.rel(path)
        return _object(json.loads(path.read_text(encoding="utf-8-sig")))

    def verify(self, path: Path, digest: str | None, size: int | None) -> str:
        self.rel(path)
        if not path.is_file():
            return "missing"
        if size is not None and path.stat().st_size != size:
            raise ValueError("File size mismatch")
        if digest is not None:
            if path not in self.digests:
                with path.open("rb") as stream:
                    self.digests[path] = hashlib.file_digest(stream, "sha256").hexdigest()
            if self.digests[path] != _digest(digest):
                raise ValueError("SHA-256 mismatch")
        return "saved"

    def insert(self, table: str, *values: Any) -> None:
        params = (self.target.id, *values)
        self.conn.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in params)})", params)

    def hit(self, kind: str, key: str, title: str, body: str, url: str, path: str) -> None:
        # The target slice was cleared once. Avoid scanning FTS for each reply.
        self.conn.execute(
            """
            INSERT INTO search_fts(rowid,target_id,kind,item_id,display_title,title,body,published_at,source_url,local_path)
            VALUES ((SELECT coalesce(max(rowid),0)+1 FROM search_fts WHERE rowid>0),?,?,?,?,?,?,'',?,?)
        """,
            (self.target.id, kind, key, title, title, body, url, path),
        )

    def music(self) -> None:
        folder = self.root / "audio"
        registry = folder / "registry.json"
        entries: dict[str, dict] = {}
        if registry.is_file() and not is_temporary(self.target, registry):
            with self.record(registry):
                doc = self.read(registry)
                items = _array(doc["items"])
                if doc.get("total", len(items)) != len(items):
                    self.error(registry, "Registry total mismatch")
                for item in items:
                    with self.record(registry):
                        key = _id(_object(item)["id"])
                        if not re.fullmatch(r"au[0-9]+", key) or key in entries:
                            raise ValueError("Invalid or duplicate audio ID")
                        entries[key] = item
        assets: dict[str, dict[Path, dict]] = {key: {} for key in entries}
        for path in self.files(folder, "au*/*"):
            key = path.parent.name
            if re.fullmatch(r"au[0-9]+", key) and (
                (
                    path.stem == key
                    and path.suffix.lower()
                    in {".json", ".m4a", ".mp3", ".flac", ".aac", ".opus", ".ogg", ".wav", ".mka"}
                    and (path.suffix.lower() == ".json" or not path.with_suffix(".info.json").is_file())
                )
                or (path.stem == "cover" and path.suffix.lower() in _IMAGES)
                or path.name == "lyrics.lrc"
            ):
                assets.setdefault(key, {})[path] = {}
        for key, files in assets.items():
            sub = folder / key
            item = entries.get(key, {})
            rtype = oid = dynamic = None
            with self.record(registry):
                if item.get("comment_key"):
                    rtype, oid = _section(item["comment_key"])
                if item.get("dynamic"):
                    dynamic = _id(item["dynamic"])
            with self.record(registry):
                for name, meta in _object(item.get("files", {})).items():
                    with self.record(registry):
                        path = self.child(folder, name)
                        if path.parent != sub:
                            raise ValueError("Unrelated audio asset")
                        files[path] = _object(meta)
            detail = {}
            lyrics = ""
            media = cover = info = None
            for path, meta in files.items():
                rel = self.rel(path)
                status = "invalid"
                with self.record(path):
                    status = self.verify(path, meta.get("sha256"), meta.get("size"))
                with self.record(path):
                    self.insert(
                        "audio_assets",
                        key,
                        rel,
                        meta.get("size", path.stat().st_size if path.is_file() else None),
                        meta.get("sha256"),
                        status,
                    )
                if status != "saved":
                    continue
                if path.name == key + ".json":
                    with self.record(path):
                        data = self.read(path)
                        if str(data.get("id", key[2:])) != key[2:]:
                            raise ValueError("Audio ID mismatch")
                        if data.get("uid") and item.get("owner") and str(data["uid"]) != str(item["owner"]):
                            self.error(path, "Audio owner mismatch")
                        detail = data
                        info = rel
                elif path.name == "lyrics.lrc":
                    with self.record(path):
                        lyrics = path.read_text(encoding="utf-8-sig")
                elif path.stem == "cover":
                    cover = rel
                elif path.stem == key and path.suffix.lower() != ".json":
                    media = rel
            with self.record(sub):
                title = detail.get("title") or item.get("title") or key
                intro = detail.get("intro") or ""
                uid = detail.get("uid", item.get("owner"))
                duration = detail.get("duration")
                if duration is None and isinstance(item.get("probe"), dict):
                    probe = item["probe"].get("format")
                    if isinstance(probe, dict):
                        duration = probe.get("duration")
                self.insert(
                    "audio",
                    key,
                    _id(uid) if uid is not None else None,
                    title,
                    intro,
                    duration,
                    dynamic,
                    rtype,
                    oid,
                    int(key in entries),
                    info,
                    media,
                    cover,
                    _dump(detail) if info else None,
                )
                self.hit(
                    "audio",
                    key,
                    title,
                    "\n".join(filter(None, (intro, lyrics))),
                    f"https://www.bilibili.com/audio/{key}",
                    info or media or cover or self.rel(registry if key in entries else sub),
                )

    def evidence(self, folder: Path, scope: str, key: str, entry: dict) -> tuple[str, str, str, str]:
        reason = entry["reason"]
        path = self.child(folder, entry["evidence"])
        digest = _digest(entry["evidence_sha256"])
        status = "pending"
        with self.record(path):
            if self.verify(path, digest, None) == "saved":
                data = self.read(path)
                if not reason or data.get("key", key) != key or data.get("reason", reason) != reason:
                    raise ValueError("Evidence identity mismatch")
                status = "unavailable"
                for kind in ("original", "preview", "render"):
                    if not data.get(kind):
                        continue
                    with self.record(path):
                        asset = _object(data[kind])
                        asset_path = self.child(folder, asset["path"]) if asset.get("path") else None
                        state = "missing"
                        if asset_path:
                            state = "invalid"
                            with self.record(asset_path):
                                state = self.verify(asset_path, asset.get("sha256"), asset.get("bytes"))
                        self.insert(
                            "image_evidence",
                            scope,
                            key,
                            kind,
                            self.rel(asset_path) if asset_path else None,
                            asset.get("sha256"),
                            asset.get("bytes"),
                            asset.get("decoded"),
                            asset.get("width"),
                            asset.get("height"),
                            state,
                        )
        return status, reason, self.rel(path), digest

    def images(self, scope: str) -> None:
        folder = self.root / f"{scope}_images"
        links = folder / "links.json"
        ledger = folder / "images.jsonl"
        unavailable = folder / "unavailable.json"
        refs: dict[str, list] = {}
        saved: dict[str, dict] = {}
        rejected: dict[str, dict] = {}
        if links.is_file() and not is_temporary(self.target, links):
            with self.record(links):
                for url, items in self.read(links).items():
                    with self.record(links):
                        key = hashlib.sha256(url.encode()).hexdigest()
                        refs[key] = _array(items)
        if ledger.is_file() and not is_temporary(self.target, ledger):
            with self.record(ledger):
                self.rel(ledger)
                with ledger.open("rb") as stream:
                    for n, line in enumerate(stream, 1):
                        if not line.strip():
                            continue
                        with self.record(ledger.with_name(f"{ledger.name} line {n}")):
                            data = _object(json.loads(line))
                            key = _digest(data["url_sha256"])
                            if key in saved:
                                raise ValueError("Duplicate image source")
                            saved[key] = data
        if unavailable.is_file() and not is_temporary(self.target, unavailable):
            with self.record(unavailable):
                for key, value in self.read(unavailable).items():
                    with self.record(unavailable):
                        rejected[_digest(key)] = _object(value)
        positions: Counter[tuple[str, str, str]] = Counter()
        for key in dict.fromkeys((*refs, *saved, *rejected)):
            status = "pending"
            rel = digest = size = width = height = reason = evidence = evidence_hash = None
            if key in saved:
                with self.record(ledger):
                    data = saved[key]
                    sha = _digest(data["sha256"])
                    path = self.child(folder, data["path"])
                    if path.parent != folder / "objects" / sha[:2] or path.stem != sha or not path.suffix:
                        raise ValueError("Invalid image object path")
                    if not all(type(data.get(k)) is int and data[k] > 0 for k in ("size", "width", "height")):
                        raise ValueError("Invalid object size or dimensions")
                    state = self.verify(path, sha, data["size"])
                    rel, digest, size, width, height = self.rel(path), sha, data["size"], data["width"], data["height"]
                    status = state
            if key in rejected:
                if key in saved:
                    self.error(unavailable, "Conflicting saved and unavailable records")
                else:
                    with self.record(unavailable):
                        status, reason, evidence, evidence_hash = self.evidence(folder, scope, key, rejected[key])
            with self.record(folder):
                self.insert(
                    "image_sources",
                    scope,
                    key,
                    status,
                    rel,
                    digest,
                    size,
                    width,
                    height,
                    reason,
                    evidence,
                    evidence_hash,
                )
            for n, ref in enumerate(refs.get(key, []), 1):
                with self.record(links):
                    if scope == "comment":
                        rtype, oid = _section(_object(ref)["section"])
                        position = ref["position"]
                        if type(position) is not int or position < 1:
                            raise ValueError("Invalid picture position")
                        self.insert(
                            "comment_images",
                            scope,
                            key,
                            n,
                            rtype,
                            oid,
                            _id(ref["rpid"]),
                            position,
                            ref.get("width") or None,
                            ref.get("height") or None,
                        )
                    else:
                        dynamic, origin, kind = map(_id, _array(ref))
                        if origin not in ("author", "forwarded"):
                            raise ValueError("Invalid card origin")
                        triple = (dynamic, origin, kind)
                        positions[triple] += 1
                        self.insert("card_images", scope, key, n, *triple, positions[triple])

    def youtube(self) -> None:
        folder = self.root / "comments"
        for status in (False, True):
            for path in self.files(folder / "status" if status else folder, "*.json"):
                if not re.fullmatch(r"[A-Za-z0-9_-]+", path.stem):
                    continue  # custom media templates can put *.info.json here
                with self.record(path):
                    doc = self.read(path)
                    video = path.stem
                    if _id(doc.get("id", video if status else None)) != video:
                        raise ValueError("Video ID does not match filename")
                    if status:
                        self.insert(
                            "youtube_comment_status",
                            video,
                            doc.get("channel"),
                            doc.get("at"),
                            doc.get("status"),
                            doc.get("partial"),
                            doc.get("sort_unconfirmed"),
                            doc.get("capped"),
                            doc.get("reported"),
                            self.rel(path),
                            _dump(doc),
                        )
                    else:
                        self.thread(path, video, doc)
        registered = set()
        for path in self.files(self.root / "community", "*/post.json"):
            with self.record(path):
                doc = self.read(path)
                post = _id(doc["id"])
                if post != path.parent.name:
                    raise ValueError("Post ID does not match directory")
                body = doc.get("text") or "".join(
                    str(_object(run).get("text") or "") for run in _array(doc.get("runs", []))
                )
                url = doc.get("url") or f"https://www.youtube.com/post/{post}"
                self.insert(
                    "community_posts",
                    post,
                    doc.get("channel"),
                    doc.get("author"),
                    body,
                    doc.get("published_relative"),
                    doc.get("observed_at"),
                    url,
                    self.rel(path),
                    _dump(doc),
                )
                self.hit("community", post, doc.get("author") or post, body, url, self.rel(path))
                with self.record(path):
                    for image in _array(doc.get("images", [])):
                        with self.record(path):
                            asset = self.child(path.parent, _object(image)["path"])
                            if asset.parent != path.parent / "images" or asset.suffix.lower() not in _IMAGES:
                                raise ValueError("Invalid community image path")
                            position = image["position"]
                            if type(position) is not int or position < 1:
                                raise ValueError("Invalid community image position")
                            digest = _digest(image["sha256"])
                            status = "invalid"
                            with self.record(asset):
                                status = self.verify(asset, digest, image.get("size"))
                            self.insert(
                                "community_images",
                                post,
                                self.rel(asset),
                                image.get("size"),
                                position,
                                digest,
                                image.get("width"),
                                image.get("height"),
                                status,
                            )
                            registered.add(asset)
        for path in self.files(self.root / "community", "*/images/*"):
            if path not in registered and path.suffix.lower() in _IMAGES:
                with self.record(path):
                    self.insert(
                        "community_images",
                        _id(path.parent.parent.name),
                        self.rel(path),
                        path.stat().st_size,
                        None,
                        None,
                        None,
                        None,
                        "unregistered",
                    )

    def thread(self, path: Path, video: str, doc: dict) -> None:
        comments = _array(doc["comments"])
        parents: dict[str, str] = {}
        for row in comments:
            cid = _id(_object(row)["id"])
            if cid in parents or cid == "root":
                raise ValueError("Invalid or duplicate comment ID")
            parents[cid] = _id(row["parent"])
        # Iterative traversal supports child-first input and arbitrarily deep reply chains.
        depths = {"root": -1}
        for cid in parents:
            chain: dict[str, None] = {}
            while cid not in depths:
                if cid in chain or cid not in parents:
                    raise ValueError("Missing parent or cyclic YouTube replies")
                chain[cid] = None
                cid = parents[cid]
            for child in reversed(chain):
                depths[child] = depths[parents[child]] + 1
        selection: dict[str, tuple[bool, int]] = {}
        for group in ("pinned", "top"):
            for n, value in enumerate(_array(doc.get(group, [])), 1):
                cid = _id(value)
                if cid in selection or parents.get(cid) != "root":
                    raise ValueError("Invalid or overlapping root selection")
                selection[cid] = (group == "pinned", n)
        if all(k in doc for k in ("received", "duplicates", "not_selected")):
            if doc["received"] != len(comments) + doc["duplicates"] + doc["not_selected"]:
                self.error(path, "YouTube comment totals disagree")
        if "pinned" in doc and "top" in doc and set(selection) != {c for c, p in parents.items() if p == "root"}:
            self.error(path, "Root selection does not match the snapshot")
        replies = sum(parent != "root" for parent in parents.values())
        if doc.get("reply_count", replies) != replies:
            self.error(path, "YouTube reply count mismatch")
        if "max_depth" in doc and doc["max_depth"] != max(0, max(depths.values())):
            self.error(path, "YouTube reply depth mismatch")
        title = doc.get("title") or video
        fields = (
            "received",
            "scanned_roots",
            "duplicates",
            "not_selected",
            "reply_count",
            "replies_at_request_limit",
            "max_depth",
        )
        self.insert(
            "youtube_comment_sections",
            video,
            doc.get("channel"),
            title,
            doc.get("at"),
            self.rel(path),
            *(doc.get(k) for k in fields),
            _dump(doc),
        )
        for n, row in enumerate(comments, 1):
            cid = _id(row["id"])
            pinned, rank = selection.get(cid, (row.get("is_pinned"), None))
            body = row.get("text") or ""
            self.insert(
                "youtube_comments",
                video,
                cid,
                parents[cid],
                depths[cid],
                n,
                pinned,
                rank,
                body,
                row.get("author"),
                row.get("author_id"),
                row.get("_time_text"),
                row.get("timestamp"),
                _dump(row),
            )
            self.hit(
                "youtube_comment",
                f"{video}:{cid}",
                title,
                body,
                f"https://www.youtube.com/watch?v={video}&lc={cid}",
                self.rel(path),
            )


def rebuild_extras(conn: sqlite3.Connection, target: ResolvedTarget, errors: list[str] | None) -> dict[str, int]:
    if not target.download_dir.is_dir():
        return dict.fromkeys(TABLES, 0)
    index = _Index(conn, target, errors)
    conn.execute("SAVEPOINT target_extras")
    try:
        for table in TABLES:
            conn.execute(f"DELETE FROM {table} WHERE target_id=?", (target.id,))
        conn.execute(
            "DELETE FROM search_fts WHERE target_id=? AND kind IN ('audio','community','youtube_comment')", (target.id,)
        )
        if target.platform == Platform.BILIBILI:
            index.music()
            index.images("comment")
            index.images("card")
        elif target.platform == Platform.YOUTUBE:
            index.youtube()
        return {
            table: conn.execute(f"SELECT count(*) FROM {table} WHERE target_id=?", (target.id,)).fetchone()[0]
            for table in TABLES
        }
    except BaseException:
        conn.execute("ROLLBACK TO target_extras")
        raise
    finally:
        conn.execute("RELEASE target_extras")
