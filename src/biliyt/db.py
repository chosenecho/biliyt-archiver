"""SQLite structured archive store and FTS5 full-text search for biliyt."""

from __future__ import annotations

import json
import re
import sqlite3
from bisect import bisect_left
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .bilibili.identifiers import bv_to_av, reply_involves_up
from .bilibili.render import (
    article_html,
    comment_text,
    dynamic_cards,
    format_unix_date,
    format_unix_ts,
    render_legacy_html_markdown,
    render_opus_body_markdown,
    supplemental_paragraphs,
)
from .config import ResolvedTarget
from .outputs import AUDIO, is_temporary
from .platform import Platform, extract_bilibili_uid, is_playlist

SCHEMA_VERSION = 3

_CUE_TIME = r"(?:\d{2,}:)?\d{2}:\d{2}[,.]\d{3}"
_CUE_LINE = re.compile(rf"^{_CUE_TIME}\s*-->\s*{_CUE_TIME}")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_SYNTAX_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)|\[([^\]]+)\]\([^)]*\)|[#>*`~_-]{2,}")

_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL,
        description TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS profiles (
        target_id TEXT PRIMARY KEY,
        platform TEXT NOT NULL,
        uid TEXT,
        name TEXT,
        sign TEXT,
        level INTEGER,
        official_title TEXT,
        follower INTEGER,
        following INTEGER,
        archive_views INTEGER,
        likes INTEGER,
        avatar_relpath TEXT,
        banner_relpath TEXT,
        collections_json TEXT,
        raw_json TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS profile_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        follower INTEGER,
        following INTEGER,
        archive_views INTEGER,
        likes INTEGER,
        snapshot_id TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_profile_snapshots_target
    ON profile_snapshots(target_id, fetched_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS videos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        platform TEXT NOT NULL,
        video_id TEXT NOT NULL,
        aid TEXT,
        title TEXT,
        description TEXT,
        uploader TEXT,
        upload_date TEXT,
        duration REAL,
        view_count INTEGER,
        like_count INTEGER,
        comment_count INTEGER,
        webpage_url TEXT,
        subtitle_text TEXT,
        video_relpath TEXT,
        info_json_relpath TEXT,
        subtitle_relpath TEXT,
        thumbnail_relpath TEXT,
        raw_json TEXT,
        archived_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        audio_relpath TEXT,
        UNIQUE(target_id, video_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_videos_target_date
    ON videos(target_id, upload_date DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS dynamics (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        dynamic_id TEXT NOT NULL,
        dynamic_type TEXT,
        published_at TEXT,
        pub_ts INTEGER,
        author_name TEXT,
        text_content TEXT,
        markdown_content TEXT,
        is_forward INTEGER NOT NULL DEFAULT 0,
        orig_dynamic_id TEXT,
        orig_text TEXT,
        like_count INTEGER,
        comment_count INTEGER,
        forward_count INTEGER,
        comment_oid TEXT,
        comment_type INTEGER,
        images_json TEXT,
        folder_relpath TEXT,
        raw_json TEXT,
        archived_at TEXT NOT NULL,
        UNIQUE(target_id, dynamic_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_dynamics_target_ts
    ON dynamics(target_id, pub_ts DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS articles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        cv_id TEXT NOT NULL,
        opus_id TEXT,
        title TEXT,
        category TEXT,
        published_at TEXT,
        pub_ts INTEGER,
        summary TEXT,
        text_content TEXT,
        markdown_content TEXT,
        words INTEGER,
        view_count INTEGER,
        like_count INTEGER,
        reply_count INTEGER,
        images_json TEXT,
        folder_relpath TEXT,
        raw_json TEXT,
        archived_at TEXT NOT NULL,
        UNIQUE(target_id, cv_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_articles_target_ts
    ON articles(target_id, pub_ts DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS comments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        carrier_kind TEXT NOT NULL,
        oid TEXT NOT NULL,
        rtype INTEGER NOT NULL,
        rpid TEXT NOT NULL,
        root_rpid TEXT,
        author_mid TEXT,
        author_name TEXT,
        is_up INTEGER NOT NULL DEFAULT 0,
        is_pinned INTEGER NOT NULL DEFAULT 0,
        has_up_reply INTEGER NOT NULL DEFAULT 0,
        content TEXT,
        like_count INTEGER,
        ctime INTEGER,
        published_at TEXT,
        fetched_at TEXT NOT NULL,
        UNIQUE(target_id, rtype, oid, rpid)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_comments_carrier
    ON comments(target_id, carrier_kind, oid)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_comments_up
    ON comments(target_id, is_up, is_pinned)
    """,
    """
    CREATE TABLE IF NOT EXISTS favorites (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        media_id TEXT NOT NULL,
        title TEXT,
        media_count INTEGER,
        updated_at TEXT NOT NULL,
        UNIQUE(target_id, media_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS favorite_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        media_id TEXT NOT NULL,
        bvid TEXT NOT NULL,
        title TEXT,
        upper_name TEXT,
        duration INTEGER,
        fav_time TEXT,
        url TEXT,
        UNIQUE(target_id, media_id, bvid)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        mode TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT NOT NULL,
        summary_json TEXT NOT NULL
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
        target_id UNINDEXED,
        kind UNINDEXED,
        item_id UNINDEXED,
        display_title UNINDEXED,
        title,
        body,
        published_at UNINDEXED,
        source_url UNINDEXED,
        local_path UNINDEXED,
        tokenize = 'trigram'
    )
    """,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _rel_posix(path: Path | None, base_dir: Path) -> str | None:
    if path is None:
        return None
    try:
        return path.resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return None


def _normalize_upload_date(raw: str | None) -> str:
    if not raw:
        return "unknown"
    cleaned = str(raw).strip()
    if len(cleaned) == 8 and cleaned.isdigit():
        return f"{cleaned[:4]}-{cleaned[4:6]}-{cleaned[6:8]}"
    return cleaned


def extract_srt_plain_text(srt_path: Path) -> str:
    """Strip SRT indices, timestamps, and duplicate lines into clean searchable plain text."""
    if not srt_path.exists():
        return ""
    text = srt_path.read_text(encoding="utf-8-sig", errors="ignore")
    vtt = srt_path.suffix.lower() == ".vtt" or text.startswith("WEBVTT")
    lines: list[str] = []
    last_line = ""
    raw = text.splitlines()
    block_start = True
    skip_block = False
    in_header = vtt and text.startswith("WEBVTT")
    for i, raw_line in enumerate(raw):
        line = raw_line.strip()
        if not line:
            block_start, skip_block, in_header = True, False, False
            continue
        if block_start and vtt and re.match(r"^(NOTE|STYLE|REGION)(?:\s|$)", line):
            skip_block = True
        if skip_block:
            continue
        first = block_start
        block_start = False
        if _CUE_LINE.match(line):
            in_header = False
            continue
        if in_header:
            if i == 0 or line.startswith(("Kind:", "Language:", "X-TIMESTAMP-MAP=")):
                continue
            # Some legacy tracks have only WEBVTT followed by bare text.
            in_header = False
            first = True
        if first and (vtt or line.isdigit()) and i + 1 < len(raw) and _CUE_LINE.match(raw[i + 1].strip()):
            continue
        cleaned = _HTML_TAG_RE.sub("", line).strip()
        if not cleaned or cleaned == last_line:
            continue
        lines.append(cleaned)
        last_line = cleaned
    return "\n".join(lines)


def _markdown_to_plain_text(md: str) -> str:
    if not md:
        return ""
    # Replace markdown links with link label, drop image links
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", md)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^\s*#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*>\s?", "", text, flags=re.MULTILINE)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _article_plain_text(payload: dict[str, Any], markdown: str, summary: str) -> str:
    text = _markdown_to_plain_text(markdown)
    view = payload.get("view")
    if not isinstance(view, dict):
        view = {}
    html = article_html(payload)
    for opus in (payload.get("opus_detail"), view.get("opus")):
        if not isinstance(opus, dict):
            continue
        try:
            if not text:
                text = _markdown_to_plain_text(render_opus_body_markdown(opus))
            if text:
                # Preserve edited Markdown while restoring previously skipped paragraphs.
                for part in supplemental_paragraphs(opus, html):
                    plain = _markdown_to_plain_text(part)
                    if plain and plain not in text:
                        text += "\n" + plain
                return text
        except (AttributeError, TypeError, ValueError):
            continue  # Unknown platform nodes must not hide the HTML or summary.
    if text:
        return text
    if html:
        return _markdown_to_plain_text(render_legacy_html_markdown(html)) or summary
    return summary


def _extract_dynamic_plain_text(item: dict[str, Any]) -> tuple[str, str | None, str]:
    """Return `(main_text, orig_dynamic_id, orig_text)` from raw dynamic JSON."""
    def _one(obj: dict[str, Any]) -> str:
        modules = obj.get("modules") or {}
        dyn = modules.get("module_dynamic") or {}
        parts: list[str] = []
        desc = (dyn.get("desc") or {}).get("text")
        if desc:
            parts.append(str(desc).strip())
        major = dyn.get("major") or {}
        opus = major.get("opus") or {}
        if opus.get("title"):
            parts.append(str(opus["title"]).strip())
        opus_summary = (opus.get("summary") or {}).get("text")
        if opus_summary:
            parts.append(str(opus_summary).strip())
        archive = major.get("archive") or {}
        if archive.get("title"):
            parts.append(str(archive["title"]).strip())
        article = major.get("article") or {}
        if article.get("title"):
            parts.append(str(article["title"]).strip())
        parts.extend(title for _, title, _ in dynamic_cards(dyn))
        return "\n".join(p for p in parts if p)

    main_text = _one(item)
    orig = item.get("orig")
    if isinstance(orig, dict):
        orig_id = str(orig.get("id_str") or "") or None
        orig_text = _one(orig)
        return main_text, None if orig_id == "0" else orig_id, orig_text
    return main_text, None, ""


def _build_like_snippet(text: str, query: str, radius: int = 45) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if not cleaned:
        return ""
    idx = cleaned.lower().find(query.lower())
    if idx < 0:
        return cleaned[: radius * 2] + ("..." if len(cleaned) > radius * 2 else "")
    start = max(0, idx - radius)
    end = min(len(cleaned), idx + len(query) + radius)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(cleaned) else ""
    matched = cleaned[idx : idx + len(query)]
    return f"{prefix}{cleaned[start:idx]}[{matched}]{cleaned[idx + len(query):end]}{suffix}"


@dataclass(frozen=True)
class SearchHit:
    target_id: str
    kind: str
    item_id: str
    title: str
    snippet: str
    published_at: str
    source_url: str
    local_path: str = ""


class ArchiveDB:
    """SQLite database manager for structured archive storage and FTS5 full-text search."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        try:
            self._configure()
            self._ensure_schema()
        except Exception:
            self._conn.close()
            raise

    def _configure(self) -> None:
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = NORMAL")
        # Schema changes may need a statement journal even in WAL mode.
        self._conn.execute("PRAGMA temp_store = MEMORY")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")

    def _ensure_schema(self) -> None:
        with self._conn:
            self._conn.execute("BEGIN")
            self._conn.execute(_DDL_STATEMENTS[0])
            applied = {row[0] for row in self._conn.execute("SELECT version FROM schema_migrations")}
            if 1 not in applied:
                for statement in _DDL_STATEMENTS:
                    self._conn.execute(statement)
                self._conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at, description) VALUES (?, ?, ?)",
                    (1, _utc_now_iso(), "Initial structured archive + FTS5 trigram schema"),
                )

            # An earlier deployment used migration 2 for snapshot and run IDs.
            # Check the actual FTS columns so both historical schemas upgrade.
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(search_fts)")}
            if "local_path" not in columns:
                # FTS5 cannot add a column in place. Keep old hits until files are reindexed.
                self._conn.execute("CREATE TABLE biliyt_v1_hits AS SELECT * FROM search_fts")
                self._conn.execute("DROP TABLE search_fts")
                self._conn.execute(_DDL_STATEMENTS[-1])
                self._conn.execute("""
                    INSERT INTO search_fts
                    SELECT f.target_id, f.kind,
                           f.item_id, f.display_title,
                           f.title, f.body, f.published_at, f.source_url, v.subtitle_relpath
                    FROM biliyt_v1_hits f LEFT JOIN videos v
                    ON f.kind = 'subtitle' AND v.target_id = f.target_id AND v.video_id = f.item_id
                """)
                self._conn.execute("DROP TABLE biliyt_v1_hits")
            if 2 not in applied:
                self._conn.execute(
                    "INSERT INTO schema_migrations VALUES (?, ?, ?)",
                    (2, _utc_now_iso(), "Relative file paths in search results"),
                )

            if 3 not in applied:
                cols = {row[1] for row in self._conn.execute("PRAGMA table_info(profile_snapshots)")}
                if cols and "snapshot_id" not in cols:
                    self._conn.execute("ALTER TABLE profile_snapshots ADD COLUMN snapshot_id TEXT")
                if 1 in applied and self._conn.execute("PRAGMA table_info(comments)").fetchone():
                    self._migrate_comments()
                self._conn.execute(
                    "INSERT INTO schema_migrations VALUES (?, ?, ?)",
                    (3, _utc_now_iso(), "One comment per platform thread and reply ID within each target"),
                )

            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(videos)")}
            if columns and "audio_relpath" not in columns:
                self._conn.execute("ALTER TABLE videos ADD COLUMN audio_relpath TEXT")

    def _migrate_comments(self) -> None:
        # Keep the most recent snapshot per identity, preferring a direct carrier on ties.
        # All DDL and FTS changes share the schema transaction.
        conn = self._conn
        conn.execute("ALTER TABLE comments RENAME TO comments_v2")
        for stmt in _DDL_STATEMENTS:
            if "CREATE TABLE IF NOT EXISTS comments (" in stmt:
                conn.execute(stmt)
        conn.execute("""
            INSERT INTO comments
            SELECT id,target_id,carrier_kind,oid,rtype,rpid,root_rpid,author_mid,author_name,
                   is_up,pinned,participated,content,like_count,ctime,published_at,fetched_at
            FROM (
                SELECT *, MAX(is_pinned) OVER thread AS pinned, MAX(has_up_reply) OVER thread AS participated,
                       ROW_NUMBER() OVER (thread ORDER BY (carrier_kind!='') DESC, fetched_at DESC,
                            (carrier_kind IN ('video','article')) DESC, id DESC) AS position
                FROM comments_v2 WINDOW thread AS (PARTITION BY target_id,rtype,oid,rpid)
            ) WHERE position=1
        """)
        # Resolve old display IDs once. Never discard unrelated or orphaned historical hits.
        conn.execute("""
            CREATE TEMP TABLE old_hits AS
            SELECT o.target_id, o.carrier_kind||':'||o.oid||':'||o.rpid AS item_id,
                   CASE WHEN c.id=o.id THEN -c.id END AS new_rowid
            FROM comments_v2 o JOIN comments c USING(target_id,rtype,oid,rpid)
        """)
        conn.execute("CREATE INDEX old_hits_lookup ON old_hits(target_id,item_id)")
        conn.execute("""
            DELETE FROM search_fts WHERE kind='comment' AND EXISTS (
                SELECT 1 FROM old_hits h WHERE h.target_id=search_fts.target_id
                AND h.item_id=search_fts.item_id AND h.new_rowid IS NULL)
        """)
        conn.execute("""
            UPDATE search_fts SET rowid=COALESCE((
                SELECT h.new_rowid FROM old_hits h WHERE h.target_id=search_fts.target_id
                AND h.item_id=search_fts.item_id),rowid) WHERE kind='comment'
        """)
        conn.execute("DROP TABLE temp.old_hits")
        conn.execute("DROP TABLE comments_v2")
        for stmt in _DDL_STATEMENTS:
            if "CREATE INDEX IF NOT EXISTS idx_comments_" in stmt:
                conn.execute(stmt)

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self) -> ArchiveDB:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def reset(self) -> None:
        """Drop all data tables and recreate schema from scratch."""
        tables = (
            "search_fts",
            "profile_snapshots",
            "profiles",
            "videos",
            "dynamics",
            "articles",
            "comments",
            "favorite_items",
            "favorites",
            "sync_runs",
            "schema_migrations",
        )
        with self._conn:
            for tbl in tables:
                self._conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        self._ensure_schema()

    def index_text_file(self, target: ResolvedTarget, path: Path, kind: str) -> None:
        """Replace only the search hits from one saved JSON file."""
        rel = path.relative_to(target.download_dir).as_posix()
        if not path.resolve().is_relative_to(target.download_dir.resolve()):
            raise ValueError("归档路径超出目标目录")
        doc = json.loads(path.read_bytes())
        key = path.parent.name if kind == "community" else path.stem
        if kind == "audio":
            if key != f"au{doc['id']}" or key != path.parent.name:
                raise ValueError("音乐 ID 与路径不符")
            body = doc.get("intro") or ""
            lyrics = path.with_name("lyrics.lrc")
            if lyrics.is_file() and not lyrics.is_symlink() and not is_temporary(target, lyrics):
                body += "\n" + lyrics.read_text(encoding="utf-8-sig", errors="replace")
            rows = [(key, doc.get("title") or key, body, f"https://www.bilibili.com/audio/{key}")]
        elif key != doc["id"]:
            raise ValueError("YouTube ID 与路径不符")
        elif kind == "community":
            body = doc.get("text") or "".join(r.get("text") or "" for r in doc.get("runs", []))
            rows = [(key, doc.get("author") or key, body, doc.get("url") or f"https://www.youtube.com/post/{key}")]
        elif kind == "youtube_comment":
            title = doc.get("title") or key
            rows = [
                (f"{key}:{c['id']}", title, c.get("text") or "",
                 f"https://www.youtube.com/watch?v={key}&lc={c['id']}")
                for c in doc["comments"]
            ]
        else:
            raise ValueError(kind)

        # A refreshed selection may omit earlier replies. Replace the snapshot atomically.
        with self._conn:
            self._conn.execute(
                "DELETE FROM search_fts WHERE target_id=? AND kind=? AND local_path=?", (target.id, kind, rel)
            )
            self._conn.executemany(
                "INSERT INTO search_fts(rowid,target_id,kind,item_id,display_title,title,body,published_at,"
                "source_url,local_path) VALUES ((SELECT coalesce(max(rowid),0)+1 FROM search_fts WHERE rowid>0),"
                "?,?,?,?,?,?,'',?,?)",
                ((target.id, kind, item, title, title, text, url, rel) for item, title, text, url in rows),
            )

    def _upsert_fts(
        self,
        *,
        target_id: str,
        kind: str,
        item_id: str,
        title: str,
        body: str,
        published_at: str,
        source_url: str,
        display_title: str | None = None,
        local_path: str | None = None,
        comment_id: int | None = None,
    ) -> None:
        # Negative rowids map 1:1 to structured comments; other kinds always use positive rowids.
        # Display IDs can coincide across thread types and must not drive comment deletion.
        if comment_id is not None:
            self._conn.execute("DELETE FROM search_fts WHERE rowid=?", (-comment_id,))
        elif kind == "subtitle" and local_path:
            # Several languages may share a video ID. Replace only this file
            # and any legacy, pathless entry for the same video.
            self._conn.execute(
                "DELETE FROM search_fts WHERE rowid>0 AND target_id = ? AND kind = 'subtitle' "
                "AND (local_path = ? OR (local_path IS NULL AND item_id = ?))",
                (target_id, local_path, item_id),
            )
        else:
            self._conn.execute(
                "DELETE FROM search_fts WHERE rowid>0 AND target_id = ? AND kind = ? AND item_id = ?",
                (target_id, kind, item_id),
            )
        if not (title.strip() or body.strip()):
            return
        self._conn.execute(
            """
            INSERT INTO search_fts(
                rowid, target_id, kind, item_id, display_title, title, body, published_at, source_url, local_path
            )
            VALUES (COALESCE(?, (SELECT COALESCE(MAX(rowid), 0)+1 FROM search_fts WHERE rowid>0)),
                    ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                -comment_id if comment_id is not None else None,
                target_id,
                kind,
                item_id,
                display_title if display_title is not None else title,
                title,
                body,
                published_at,
                source_url,
                local_path,
            ),
        )

    # ------------------------------------------------------------------
    # Upserts
    # ------------------------------------------------------------------

    def upsert_profile(
        self,
        *,
        target_id: str,
        platform: str,
        uid: int | str,
        user_info: dict[str, Any],
        relation_stat: dict[str, Any] | None = None,
        upstat: dict[str, Any] | None = None,
        collections: list[dict[str, Any]] | None = None,
        avatar_relpath: str | None = None,
        banner_relpath: str | None = None,
        fetched_at: str | None = None,
        snapshot_id: str | None = None,
        history_only: bool = False,
    ) -> None:
        ts = fetched_at or _utc_now_iso()
        official_title = str((user_info.get("official") or {}).get("title") or "")
        follower = (relation_stat or {}).get("follower")
        following = (relation_stat or {}).get("following")
        archive_views = ((upstat or {}).get("archive") or {}).get("view")
        likes = (upstat or {}).get("likes")

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO profile_snapshots(target_id,fetched_at,follower,following,archive_views,likes,snapshot_id)
                SELECT :target,:ts,:fans,:following,:views,:likes,:sid
                WHERE NOT EXISTS (
                    SELECT 1 FROM profile_snapshots WHERE target_id=:target AND
                    ((:sid IS NOT NULL AND snapshot_id=:sid) OR
                     (:sid IS NULL AND fetched_at=:ts AND follower IS :fans AND following IS :following
                      AND archive_views IS :views AND likes IS :likes))
                )
                """,
                dict(target=target_id, ts=ts, fans=follower, following=following,
                     views=archive_views, likes=likes, sid=snapshot_id),
            )
            if history_only:
                return
            self._conn.execute(
                """
                INSERT INTO profiles(
                    target_id, platform, uid, name, sign, level, official_title,
                    follower, following, archive_views, likes,
                    avatar_relpath, banner_relpath, collections_json, raw_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_id) DO UPDATE SET
                    platform=excluded.platform,
                    uid=excluded.uid,
                    name=excluded.name,
                    sign=excluded.sign,
                    level=excluded.level,
                    official_title=excluded.official_title,
                    follower=excluded.follower,
                    following=excluded.following,
                    archive_views=excluded.archive_views,
                    likes=excluded.likes,
                    avatar_relpath=COALESCE(excluded.avatar_relpath, profiles.avatar_relpath),
                    banner_relpath=COALESCE(excluded.banner_relpath, profiles.banner_relpath),
                    collections_json=excluded.collections_json,
                    raw_json=excluded.raw_json,
                    updated_at=excluded.updated_at
                """,
                (
                    target_id,
                    platform,
                    str(uid),
                    str(user_info.get("name") or ""),
                    str(user_info.get("sign") or ""),
                    user_info.get("level"),
                    official_title,
                    follower,
                    following,
                    archive_views,
                    likes,
                    avatar_relpath,
                    banner_relpath,
                    json.dumps(collections or [], ensure_ascii=False),
                    json.dumps(user_info, ensure_ascii=False),
                    ts,
                ),
            )

    def upsert_video(
        self,
        *,
        target_id: str,
        platform: str,
        info: dict[str, Any],
        subtitle_text: str = "",
        video_relpath: str | None = None,
        audio_relpath: str | None = None,
        info_json_relpath: str | None = None,
        subtitle_relpath: str | None = None,
        thumbnail_relpath: str | None = None,
        index_subtitle: bool = True,
    ) -> None:
        video_id = str(info.get("id") or info.get("display_id") or "")
        if not video_id:
            return
        aid = info.get("aid")
        if not aid and platform == Platform.BILIBILI.value:
            aid = bv_to_av(str(info.get("bvid") or video_id))
        title = str(info.get("title") or video_id)
        desc = str(info.get("description") or "")
        upload_date = _normalize_upload_date(info.get("upload_date"))
        url = str(info.get("webpage_url") or "")
        if not url and platform == Platform.BILIBILI.value:
            url = f"https://www.bilibili.com/video/{video_id}"
        now = _utc_now_iso()

        # A rebuild owns a bounded outer transaction. Live sync still commits each item.
        with nullcontext() if self._conn.in_transaction else self._conn:
            self._conn.execute(
                """
                INSERT INTO videos(
                    target_id, platform, video_id, aid, title, description, uploader,
                    upload_date, duration, view_count, like_count, comment_count,
                    webpage_url, subtitle_text, video_relpath, info_json_relpath,
                    subtitle_relpath, thumbnail_relpath, raw_json, archived_at, updated_at, audio_relpath
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_id, video_id) DO UPDATE SET
                    aid=COALESCE(excluded.aid, videos.aid),
                    title=excluded.title,
                    description=excluded.description,
                    uploader=excluded.uploader,
                    upload_date=excluded.upload_date,
                    duration=excluded.duration,
                    view_count=excluded.view_count,
                    like_count=excluded.like_count,
                    comment_count=excluded.comment_count,
                    webpage_url=excluded.webpage_url,
                    subtitle_text=CASE WHEN length(excluded.subtitle_text) > 0 THEN excluded.subtitle_text ELSE videos.subtitle_text END,
                    video_relpath=COALESCE(excluded.video_relpath, videos.video_relpath),
                    audio_relpath=COALESCE(excluded.audio_relpath, videos.audio_relpath),
                    info_json_relpath=COALESCE(excluded.info_json_relpath, videos.info_json_relpath),
                    subtitle_relpath=COALESCE(excluded.subtitle_relpath, videos.subtitle_relpath),
                    thumbnail_relpath=COALESCE(excluded.thumbnail_relpath, videos.thumbnail_relpath),
                    raw_json=excluded.raw_json,
                    updated_at=excluded.updated_at
                """,
                (
                    target_id,
                    platform,
                    video_id,
                    str(aid) if aid is not None else None,
                    title,
                    desc,
                    str(info.get("uploader") or ""),
                    upload_date,
                    info.get("duration"),
                    info.get("view_count"),
                    info.get("like_count"),
                    info.get("comment_count"),
                    url,
                    subtitle_text,
                    video_relpath,
                    info_json_relpath,
                    subtitle_relpath,
                    thumbnail_relpath,
                    json.dumps(info, ensure_ascii=False),
                    now,
                    now,
                    audio_relpath,
                ),
            )
            self._upsert_fts(
                target_id=target_id,
                kind="video",
                local_path=info_json_relpath or video_relpath,
                item_id=video_id,
                title=title,
                body=desc,
                published_at=upload_date,
                source_url=url,
            )
            if index_subtitle and subtitle_text.strip():
                self._upsert_fts(
                    target_id=target_id,
                    kind="subtitle",
                    item_id=video_id,
                    local_path=subtitle_relpath,
                    title=f"{title} {Path(subtitle_relpath).name}" if subtitle_relpath else title,
                    display_title=title,
                    body=subtitle_text,
                    published_at=upload_date,
                    source_url=url,
                )

    def upsert_dynamic(
        self,
        *,
        target_id: str,
        item: dict[str, Any],
        markdown_content: str = "",
        images_relpaths: list[str] | None = None,
        folder_relpath: str | None = None,
    ) -> None:
        dyn_id = str(item.get("id_str") or "")
        if not dyn_id:
            return
        modules = item.get("modules") or {}
        author = modules.get("module_author") or {}
        stat = modules.get("module_stat") or {}
        basic = item.get("basic") or {}

        pub_ts = author.get("pub_ts")
        published_at = format_unix_ts(pub_ts) if pub_ts else str(author.get("pub_time") or "unknown")
        main_text, orig_id, orig_text = _extract_dynamic_plain_text(item)
        full_body = "\n\n".join(p for p in (main_text, orig_text) if p)
        if not full_body and markdown_content:
            full_body = _markdown_to_plain_text(markdown_content)
        url = f"https://t.bilibili.com/{dyn_id}"

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO dynamics(
                    target_id, dynamic_id, dynamic_type, published_at, pub_ts, author_name,
                    text_content, markdown_content, is_forward, orig_dynamic_id, orig_text,
                    like_count, comment_count, forward_count, comment_oid, comment_type,
                    images_json, folder_relpath, raw_json, archived_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_id, dynamic_id) DO UPDATE SET
                    dynamic_type=excluded.dynamic_type,
                    published_at=excluded.published_at,
                    pub_ts=excluded.pub_ts,
                    author_name=excluded.author_name,
                    text_content=excluded.text_content,
                    markdown_content=excluded.markdown_content,
                    is_forward=excluded.is_forward,
                    orig_dynamic_id=excluded.orig_dynamic_id,
                    orig_text=excluded.orig_text,
                    like_count=excluded.like_count,
                    comment_count=excluded.comment_count,
                    forward_count=excluded.forward_count,
                    comment_oid=excluded.comment_oid,
                    comment_type=excluded.comment_type,
                    images_json=excluded.images_json,
                    folder_relpath=COALESCE(excluded.folder_relpath, dynamics.folder_relpath),
                    raw_json=excluded.raw_json
                """,
                (
                    target_id,
                    dyn_id,
                    str(item.get("type") or ""),
                    published_at,
                    int(pub_ts) if isinstance(pub_ts, (int, float)) else None,
                    str(author.get("name") or ""),
                    main_text,
                    markdown_content,
                    int(isinstance(item.get("orig"), dict) or item.get("type") == "DYNAMIC_TYPE_FORWARD"),
                    orig_id,
                    orig_text,
                    (stat.get("like") or {}).get("count"),
                    (stat.get("comment") or {}).get("count"),
                    (stat.get("forward") or {}).get("count"),
                    str(basic.get("comment_id_str") or dyn_id),
                    int(basic.get("comment_type") or 17),
                    json.dumps(images_relpaths or [], ensure_ascii=False),
                    folder_relpath,
                    json.dumps(item, ensure_ascii=False),
                    _utc_now_iso(),
                ),
            )
            self._upsert_fts(
                target_id=target_id,
                kind="dynamic",
                local_path=f"{folder_relpath}/dynamic.json" if folder_relpath else None,
                item_id=dyn_id,
                title=f"动态 {dyn_id}",
                body=full_body,
                published_at=published_at,
                source_url=url,
            )

    def upsert_article(
        self,
        *,
        target_id: str,
        payload: dict[str, Any],
        markdown_content: str = "",
        images_relpaths: list[str] | None = None,
        folder_relpath: str | None = None,
    ) -> None:
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else payload
        cv_id = str(payload.get("cv_id") or meta.get("id") or "")
        if not cv_id:
            return
        detail = payload.get("opus_detail")
        nested_id = detail.get("opus_id") if isinstance(detail, dict) else None
        opus_id = str(payload.get("opus_id") or meta.get("dyn_id_str") or meta.get("opus_id") or nested_id or "") or None
        title = str(meta.get("title") or f"cv{cv_id}")
        category = str((meta.get("category") or {}).get("name") or "")
        pub_ts = meta.get("publish_time")
        published_at = format_unix_ts(pub_ts) if pub_ts else "unknown"
        summary = str(meta.get("summary") or "")
        plain_text = _article_plain_text(payload, markdown_content, summary)
        stats = meta.get("stats") or {}
        url = f"https://www.bilibili.com/read/cv{cv_id}"

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO articles(
                    target_id, cv_id, opus_id, title, category, published_at, pub_ts,
                    summary, text_content, markdown_content, words,
                    view_count, like_count, reply_count,
                    images_json, folder_relpath, raw_json, archived_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_id, cv_id) DO UPDATE SET
                    opus_id=COALESCE(excluded.opus_id, articles.opus_id),
                    title=excluded.title,
                    category=excluded.category,
                    published_at=excluded.published_at,
                    pub_ts=excluded.pub_ts,
                    summary=excluded.summary,
                    text_content=excluded.text_content,
                    markdown_content=excluded.markdown_content,
                    words=excluded.words,
                    view_count=excluded.view_count,
                    like_count=excluded.like_count,
                    reply_count=excluded.reply_count,
                    images_json=excluded.images_json,
                    folder_relpath=COALESCE(excluded.folder_relpath, articles.folder_relpath),
                    raw_json=excluded.raw_json
                """,
                (
                    target_id,
                    cv_id,
                    opus_id,
                    title,
                    category,
                    published_at,
                    int(pub_ts) if isinstance(pub_ts, (int, float)) else None,
                    summary,
                    plain_text,
                    markdown_content,
                    meta.get("words"),
                    stats.get("view"),
                    stats.get("like"),
                    stats.get("reply"),
                    json.dumps(images_relpaths or [], ensure_ascii=False),
                    folder_relpath,
                    json.dumps(payload, ensure_ascii=False),
                    _utc_now_iso(),
                ),
            )
            self._upsert_fts(
                target_id=target_id,
                kind="article",
                local_path=f"{folder_relpath}/article.json" if folder_relpath else None,
                item_id=f"cv{cv_id}",
                title=title,
                body=plain_text,
                published_at=published_at,
                source_url=url,
            )

    def upsert_comments(
        self,
        *,
        target_id: str,
        carrier_kind: str,
        oid: str,
        rtype: int,
        carrier_title: str,
        source_url: str,
        bundle: dict[str, Any],
        up_uid: int | str | None = None,
        local_path: str | None = None,
        seen: set[tuple[int, str, str]] | None = None,
    ) -> int:
        """Upsert all root and nested replies from a curated comment bundle. Returns row count."""
        fetched_at = str(bundle.get("fetched_at") or "")
        up_str = str(up_uid) if up_uid is not None else None

        pinned_ids = {
            str(r.get("rpid_str") or r.get("rpid") or "")
            for r in (bundle.get("pinned") or [])
            if isinstance(r, dict)
        }
        up_replied_ids = {
            str(r.get("rpid_str") or r.get("rpid") or "")
            for r in (bundle.get("up_replied") or [])
            if isinstance(r, dict)
        }

        flattened: dict[str, tuple[dict[str, Any], str | None]] = {}

        def _collect(root_list: list[Any]) -> None:
            for root in root_list:
                if not isinstance(root, dict):
                    continue
                rpid = str(root.get("rpid_str") or root.get("rpid") or "")
                if not rpid:
                    continue
                flattened.setdefault(rpid, (root, None))
                for sub in root.get("replies") or []:
                    if not isinstance(sub, dict):
                        continue
                    srpid = str(sub.get("rpid_str") or sub.get("rpid") or "")
                    if srpid:
                        flattened.setdefault(srpid, (sub, rpid))

        _collect(list(bundle.get("pinned") or []))
        _collect(list(bundle.get("up_replied") or []))
        _collect(list(bundle.get("top") or []))

        if not flattened:
            return 0

        with self._conn:
            existing = {
                row["rpid"]: row for row in self._conn.execute(
                    "SELECT id,rpid,carrier_kind,fetched_at FROM comments WHERE target_id=? AND rtype=? AND oid=?",
                    (target_id, rtype, oid),
                )
            }
            for rpid, (reply, root_rpid) in flattened.items():
                member = reply.get("member") or {}
                author_mid = str(reply.get("mid_str") or member.get("mid") or reply.get("mid") or "")
                author_name = str(member.get("uname") or "")
                is_up = 1 if (up_str is not None and author_mid == up_str) else 0
                is_pinned = 1 if rpid in pinned_ids else 0
                has_up_reply = int(
                    rpid in up_replied_ids or reply_involves_up(reply, up_uid if root_rpid is None else None)
                )
                old = existing.get(rpid)
                if old and _snapshot_rank(old["carrier_kind"], old["fetched_at"]) > _snapshot_rank(
                    carrier_kind, fetched_at
                ):
                    if is_pinned or has_up_reply:
                        self._conn.execute(
                            "UPDATE comments SET is_pinned=MAX(is_pinned,?),has_up_reply=MAX(has_up_reply,?) WHERE id=?",
                            (is_pinned, has_up_reply, old["id"]),
                        )
                    continue
                content = str((reply.get("content") or {}).get("message") or "").strip()
                ctime = reply.get("ctime")
                published_at = format_unix_ts(ctime) if ctime else "unknown"
                likes = reply.get("like", 0)

                cursor = self._conn.execute(
                    """
                    INSERT INTO comments(
                        target_id, carrier_kind, oid, rtype, rpid, root_rpid,
                        author_mid, author_name, is_up, is_pinned, has_up_reply,
                        content, like_count, ctime, published_at, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(target_id, rtype, oid, rpid) DO UPDATE SET
                        carrier_kind=excluded.carrier_kind,
                        author_mid=excluded.author_mid,
                        ctime=excluded.ctime,
                        published_at=excluded.published_at,
                        root_rpid=COALESCE(excluded.root_rpid, comments.root_rpid),
                        author_name=excluded.author_name,
                        is_up=excluded.is_up,
                        is_pinned=MAX(comments.is_pinned, excluded.is_pinned),
                        has_up_reply=MAX(comments.has_up_reply, excluded.has_up_reply),
                        content=excluded.content,
                        like_count=excluded.like_count,
                        fetched_at=excluded.fetched_at
                    """,
                    (
                        target_id,
                        carrier_kind,
                        str(oid),
                        int(rtype),
                        rpid,
                        root_rpid,
                        author_mid,
                        author_name,
                        is_up,
                        is_pinned,
                        has_up_reply,
                        content,
                        likes,
                        int(ctime) if isinstance(ctime, (int, float)) else None,
                        published_at,
                        fetched_at,
                    ),
                )
                label = f"{carrier_title} ({author_name}{'[UP主]' if is_up else ''})"
                self._upsert_fts(
                    target_id=target_id,
                    kind="comment",
                    comment_id=old["id"] if old else cursor.lastrowid,
                    local_path=local_path,
                    item_id=f"{carrier_kind}:{oid}:{rpid}",
                    display_title=label,
                    title="",
                    body=comment_text(reply),
                    published_at=published_at,
                    source_url=source_url,
                )

        if seen is not None:
            before = len(seen)
            seen.update((rtype, oid, rpid) for rpid in flattened)
            return len(seen) - before
        return len(flattened)

    def upsert_favorite_folder(
        self,
        *,
        target_id: str,
        folder: dict[str, Any],
        medias: list[dict[str, Any]],
    ) -> None:
        media_id = str(folder.get("id") or "")
        if not media_id:
            return
        now = _utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO favorites(target_id, media_id, title, media_count, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(target_id, media_id) DO UPDATE SET
                    title=excluded.title,
                    media_count=excluded.media_count,
                    updated_at=excluded.updated_at
                """,
                (target_id, media_id, str(folder.get("title") or ""), len(medias), now),
            )
            for m in medias:
                if not isinstance(m, dict):
                    continue
                bvid = str(m.get("bvid") or m.get("id") or "")
                if not bvid:
                    continue
                url = f"https://www.bilibili.com/video/{bvid}" if bvid.startswith("BV") else ""
                self._conn.execute(
                    """
                    INSERT INTO favorite_items(
                        target_id, media_id, bvid, title, upper_name, duration, fav_time, url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(target_id, media_id, bvid) DO UPDATE SET
                        title=excluded.title,
                        upper_name=excluded.upper_name,
                        duration=excluded.duration,
                        fav_time=excluded.fav_time,
                        url=excluded.url
                    """,
                    (
                        target_id,
                        media_id,
                        bvid,
                        str(m.get("title") or ""),
                        str((m.get("upper") or {}).get("name") or ""),
                        m.get("duration"),
                        format_unix_date(m.get("fav_time")),
                        url,
                    ),
                )

    def record_sync_run(
        self,
        *,
        mode: str,
        started_at: str,
        finished_at: str,
        summary_dict: dict[str, Any],
    ) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO sync_runs(mode, started_at, finished_at, summary_json) VALUES (?, ?, ?, ?)",
                (mode, started_at, finished_at, json.dumps(summary_dict, ensure_ascii=False)),
            )

    # ------------------------------------------------------------------
    # Search & Stats
    # ------------------------------------------------------------------

    def search(
        self,
        query: str,
        *,
        target_id: str | None = None,
        kinds: set[str] | None = None,
        limit: int = 20,
    ) -> list[SearchHit]:
        """Full-text search across videos, subtitles, dynamics, articles, and comments."""
        cleaned = (query or "").strip()
        if not cleaned:
            return []

        tokens = [tok for tok in cleaned.split() if tok]
        use_fts = bool(tokens) and all(len(tok) >= 3 for tok in tokens)

        where_clauses: list[str] = []
        params: list[Any] = []

        if target_id:
            where_clauses.append("target_id = ?")
            params.append(target_id)
        if kinds:
            placeholders = ", ".join("?" for _ in kinds)
            where_clauses.append(f"kind IN ({placeholders})")
            params.extend(sorted(kinds))

        if use_fts:
            fts_expr = " ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)
            where_clauses.insert(0, "search_fts MATCH ?")
            params.insert(0, fts_expr)
            sql = f"""
                SELECT target_id, kind, item_id, display_title,
                       snippet(search_fts, 5, '«', '»', '...', 24) AS snip,
                       body, published_at, source_url, local_path
                FROM search_fts
                WHERE {' AND '.join(where_clauses)}
                ORDER BY bm25(search_fts)
                LIMIT ?
            """
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            hits: list[SearchHit] = []
            for r in rows:
                snip = str(r["snip"] or "").strip()
                if not snip:
                    snip = _build_like_snippet(str(r["body"] or ""), tokens[0])
                hits.append(
                    SearchHit(
                        target_id=str(r["target_id"]),
                        kind=str(r["kind"]),
                        item_id=str(r["item_id"]),
                        title=str(r["display_title"] or ""),
                        snippet=re.sub(r"\s+", " ", snip),
                        published_at=str(r["published_at"] or ""),
                        source_url=str(r["source_url"] or ""),
                        local_path=str(r["local_path"] or ""),
                    )
                )
            return hits

        # Fallback for short (<3 chars) Chinese/English terms where trigram index has no 3-gram
        for tok in tokens:
            like_pat = f"%{tok}%"
            where_clauses.append("(title LIKE ? OR body LIKE ?)")
            params.extend([like_pat, like_pat])

        sql = f"""
            SELECT target_id, kind, item_id, display_title, body, published_at, source_url, local_path
            FROM search_fts
            WHERE {' AND '.join(where_clauses)}
            ORDER BY published_at DESC
            LIMIT ?
        """
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [
            SearchHit(
                target_id=str(r["target_id"]),
                kind=str(r["kind"]),
                item_id=str(r["item_id"]),
                title=str(r["display_title"] or ""),
                snippet=_build_like_snippet(str(r["body"] or r["display_title"] or ""), tokens[0]),
                published_at=str(r["published_at"] or ""),
                source_url=str(r["source_url"] or ""),
                local_path=str(r["local_path"] or ""),
            )
            for r in rows
        ]

    def stats(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for tbl in (
            "profiles",
            "profile_snapshots",
            "videos",
            "dynamics",
            "articles",
            "comments",
            "favorites",
            "favorite_items",
            "sync_runs",
            "search_fts",
        ):
            row = self._conn.execute(f"SELECT COUNT(*) AS n FROM {tbl}").fetchone()
            counts[tbl] = int(row["n"]) if row else 0
        size_bytes = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            "db_path": str(self.db_path),
            "size_bytes": size_bytes,
            "counts": counts,
        }


# ---------------------------------------------------------------------------
# Disk -> SQLite indexing & rebuild helpers
# ---------------------------------------------------------------------------


def _matches_subtitle(path: Path, stem: str) -> bool:
    # Match an exact basename with at most one language suffix.
    return path.stem == stem or (path.stem.startswith(stem + ".") and "." not in path.stem[len(stem) + 1:])


def index_subtitle_file(
    db: ArchiveDB, target: ResolvedTarget, path: Path, *, errors: list[str] | None = None,
    info: dict[str, Any] | None = None, body: str | None = None,
) -> bool:
    """Index one language by relative file name, with optional sibling metadata."""
    if not path.is_absolute():
        path = target.download_dir / path
    rel = _rel_posix(path, target.download_dir)
    if not rel or path.suffix.lower() not in {".srt", ".vtt"} or not path.is_file():
        return False
    if info is None:
        info = {}
        for stem in dict.fromkeys((path.stem, path.stem.rsplit(".", 1)[0])):
            sibling = path.with_name(stem + ".info.json")
            if sibling.is_file():
                try:
                    value = json.loads(sibling.read_text(encoding="utf-8"))
                    if isinstance(value, dict) and not is_playlist(value):
                        info = value
                except (OSError, ValueError):
                    pass  # A damaged metadata file must not hide usable subtitles.
                break
    try:
        if body is None:
            body = extract_srt_plain_text(path)
    except OSError as exc:
        if errors is not None:
            errors.append(f"{path}: {exc}")
        return False
    vid = str(info.get("id") or info.get("display_id") or "")
    title = str(info.get("title") or vid)
    url = str(info.get("webpage_url") or "")
    if not url and vid and target.platform == Platform.BILIBILI:
        url = f"https://www.bilibili.com/video/{vid}"
    with nullcontext() if db._conn.in_transaction else db._conn:
        db._upsert_fts(
            target_id=target.id,
            kind="subtitle",
            item_id=vid or rel,
            local_path=rel,
            display_title=title or path.name,
            title=f"{title} {path.name}".strip(),
            body=body,
            published_at=_normalize_upload_date(info.get("upload_date")),
            source_url=url,
        )
    return True


def _find_subtitles(base_dir: Path, stem: str, cache: dict[Path, list[Path]] | None) -> list[Path]:
    preferred_suffixes = (".ai-zh.srt", ".zh-Hans.srt", ".zh-CN.srt", ".zh.srt", ".zh-Hant.srt", ".en.srt")
    matches = []
    # A rebuild can have thousands of metadata files and no subtitles. List once per folder.
    if cache is None:
        cache = {}
    if base_dir not in cache:
        cache[base_dir] = sorted(p for p in base_dir.iterdir() if p.suffix.lower() in {".srt", ".vtt"})
    candidates = cache[base_dir]
    first = bisect_left(candidates, base_dir / stem) if stem not in ("", ".", "..") else 0
    for i in range(first, len(candidates)):
        cand = candidates[i]
        if not cand.name.lower().startswith(stem.lower()):
            break
        if _matches_subtitle(cand, stem) and cand.is_file():
            if cand.stem == stem or not cand.with_suffix(".info.json").is_file():
                matches.append(cand)
    priorities = {stem + suffix: i for i, suffix in enumerate(preferred_suffixes)}
    return sorted(matches, key=lambda p: priorities.get(p.name, len(priorities)))


def _find_sibling_by_ext(base_dir: Path, stem: str, exts: tuple[str, ...]) -> Path | None:
    for ext in exts:
        cand = base_dir / f"{stem}{ext}"
        if cand.is_file() and cand.stat().st_size:
            return cand
    return None


def _resolve_under_root(value: Path | str | None, root: Path) -> Path | None:
    if value is None:
        return None
    path = Path(value)
    return path if path.is_absolute() else root / path


def index_video_info_file(
    db: ArchiveDB,
    target: ResolvedTarget,
    info_file: Path,
    *,
    errors: list[str] | None = None,
    paths: dict[str, Path | str | None] | None = None,
    subtitle_cache: dict[Path, list[Path]] | None = None,
    subtitle_results: dict[Path, bool] | None = None,
) -> bool:
    """Index one downloaded video's `.info.json` and sibling media/subtitle/thumbnail files."""
    try:
        info = json.loads(info_file.read_text(encoding="utf-8"))
        if not isinstance(info, dict):
            raise ValueError(f"Metadata must be a JSON object: {info_file.name}")
        if is_playlist(info):
            return False
        if not (info.get("id") or info.get("display_id")):
            raise ValueError("Video metadata lacks id or display_id")
    except Exception as exc:
        if errors is not None:
            errors.append(f"{info_file}: {exc}")
        return False

    stem = info_file.name.removesuffix(".info.json")
    subtitles = _find_subtitles(info_file.parent, stem, subtitle_cache)
    siblings = {
        "media": _find_sibling_by_ext(info_file.parent, stem, (".mp4", ".mkv", ".webm")),
        "audio": _find_sibling_by_ext(info_file.parent, stem, (".m4a", *sorted(AUDIO - {".m4a"}))),
        "subtitle": subtitles[0] if subtitles else None,
        "thumbnail": _find_sibling_by_ext(info_file.parent, stem, (".jpg", ".png", ".webp")),
    }
    aliases = {
        "media": ("video", "media", "video_path", "media_path", "video_relpath"),
        "audio": ("audio", "audio_path", "audio_relpath"),
        "subtitle": ("subtitle", "subtitle_path", "subtitle_relpath"),
        "thumbnail": ("thumbnail", "thumbnail_path", "thumbnail_relpath"),
    }
    resolved: dict[str, Path | None] = {}
    for kind, fallback in siblings.items():
        chosen = fallback
        if paths is not None:
            for key in aliases[kind]:
                if key in paths:
                    chosen = _resolve_under_root(paths[key], target.download_dir)
                    break
        resolved[kind] = chosen if (chosen and chosen.is_file()) else None

    subtitle_path = resolved["subtitle"]
    subtitle_text = ""
    if subtitle_path:
        try:
            subtitle_text = extract_srt_plain_text(subtitle_path)
        except Exception as exc:
            if subtitle_results is None:
                raise
            if errors is not None:
                errors.append(f"{subtitle_path}: {exc}")
            subtitle_results[subtitle_path] = False
            subtitle_path = None
    db.upsert_video(
        target_id=target.id,
        platform=target.platform.value,
        info=info,
        subtitle_text=subtitle_text,
        video_relpath=_rel_posix(resolved["media"], target.download_dir),
        audio_relpath=_rel_posix(resolved["audio"], target.download_dir),
        info_json_relpath=_rel_posix(info_file, target.download_dir),
        subtitle_relpath=_rel_posix(subtitle_path, target.download_dir),
        thumbnail_relpath=_rel_posix(resolved["thumbnail"], target.download_dir),
        index_subtitle=subtitle_results is None,
    )
    for path in subtitles:
        if subtitle_results is None:
            if path != subtitle_path:
                index_subtitle_file(db, target, path, errors=errors)
        elif path not in subtitle_results:
            subtitle_results[path] = False
            with _rebuild_file(db, path, errors):
                subtitle_results[path] = index_subtitle_file(
                    db, target, path, errors=errors, info=info,
                    body=subtitle_text if path == subtitle_path else None,
                )
    return True


@contextmanager
def _rebuild_file(db: ArchiveDB, path: Path, errors: list[str] | None) -> Iterator[None]:
    """Roll back partial writes for this file without discarding the rebuild batch."""
    db._conn.execute("SAVEPOINT archive_file")
    try:
        yield
    except BaseException as exc:
        db._conn.execute("ROLLBACK TO archive_file")
        if not isinstance(exc, Exception):
            raise
        if errors is not None:
            errors.append(f"{path}: {exc}")
    finally:
        db._conn.execute("RELEASE archive_file")


def _snapshot_rank(kind: str, fetched: str) -> tuple[bool, str, bool]:
    return bool(kind), fetched, kind in {"video", "article", "music"}


def _index_comment_bundle(
    db: ArchiveDB,
    *,
    target: ResolvedTarget,
    comment_file: Path,
    seen: set[tuple[int, str, str]],
    carrier_kind: str,
    default_oid: str,
    default_rtype: int,
    carrier_title: str,
    source_url: str,
    up_uid: int | None,
) -> int:
    bundle = json.loads(comment_file.read_text(encoding="utf-8"))
    if not isinstance(bundle, dict):
        return 0
    oid = str(bundle.get("oid") or default_oid or "")
    rtype = int(bundle.get("type") or default_rtype or 1)
    if not oid:
        return 0
    if not carrier_kind and bundle.get("type"):
        carrier_kind = {1: "video", 12: "article", 11: "dynamic", 14: "music", 17: "dynamic"}.get(rtype, "")
    return db.upsert_comments(
        target_id=target.id,
        carrier_kind=str(bundle.get("carrier_kind") or carrier_kind),
        local_path=_rel_posix(comment_file, target.download_dir),
        oid=oid,
        rtype=rtype,
        carrier_title=str(bundle.get("carrier_title") or carrier_title),
        source_url=str(bundle.get("source_url") or source_url),
        bundle=bundle,
        up_uid=bundle.get("up_uid") or up_uid,
        seen=seen,
    )


def rebuild_target_from_disk(
    db: ArchiveDB, target: ResolvedTarget, *, errors: list[str] | None = None
) -> dict[str, int]:
    """Rebuild SQLite archive rows for one target purely from files in `download_dir`."""
    counts = {"subtitles": 0, "profiles": 0, "videos": 0, "dynamics": 0, "articles": 0, "favorites": 0, "comments": 0}
    root = target.download_dir
    bili = target.platform == Platform.BILIBILI
    if not root.is_dir():
        return counts

    up_uid = extract_bilibili_uid(target.source)

    def image_paths(folder: Path) -> list[str]:
        images = folder / "images"
        if is_temporary(target, images) or not images.is_dir():
            return []
        return [
            path.relative_to(root).as_posix() for path in sorted(images.iterdir())
            if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif"}
            and path.is_file() and path.stat().st_size
        ]

    def archive_files(directory: Path, pattern: str) -> list[Path]:
        return sorted(
            p for p in directory.glob(pattern)
            if root / ".biliyt" not in p.parents and not is_temporary(target, p)
        )

    def _record_err(ctx: Path | str, exc: Exception) -> None:
        if errors is not None:
            errors.append(f"{ctx}: {exc}")

    # 1. Profile
    profile_json = root / "profile" / "profile.json"
    latest_snapshot = None
    for snapshot in archive_files(root / "profile" / "snapshots", "*.json"):
        try:
            data = json.loads(snapshot.read_bytes())
            if not data.get("snapshot_id") or not data.get("fetched_at"):
                raise ValueError("Missing historical profile identity or timestamp")
            db.upsert_profile(
                target_id=target.id, platform=target.platform.value, uid=data.get("uid") or up_uid or "",
                user_info=data.get("user_info") or {}, relation_stat=data.get("relation_stat"),
                upstat=data.get("upstat"), fetched_at=data["fetched_at"],
                snapshot_id=str(data["snapshot_id"]), history_only=True,
            )
            if latest_snapshot is None or data["fetched_at"] > latest_snapshot[0]:
                latest_snapshot = data["fetched_at"], snapshot
        except Exception as exc:
            _record_err(snapshot, exc)
    if not profile_json.is_file() and latest_snapshot:
        profile_json = latest_snapshot[1]
    if not is_temporary(target, profile_json) and profile_json.is_file():
        try:
            payload = json.loads(profile_json.read_text(encoding="utf-8"))
            collections = payload.get("collections")
            if collections is None and profile_json.parent == root / "profile":
                col_file = root / "profile" / "collections.json"
                collections = json.loads(col_file.read_text(encoding="utf-8")) if col_file.is_file() else []
            db.upsert_profile(
                target_id=target.id,
                platform=target.platform.value,
                uid=payload.get("uid") or up_uid or "",
                user_info=payload.get("user_info") or {},
                relation_stat=payload.get("relation_stat"),
                upstat=payload.get("upstat"),
                collections=collections or [],
                avatar_relpath=payload.get("avatar_relpath"),
                banner_relpath=payload.get("banner_relpath"),
                fetched_at=payload.get("fetched_at"), snapshot_id=payload.get("snapshot_id"),
            )
            counts["profiles"] += 1
        except Exception as exc:
            _record_err(profile_json, exc)

    # 2. Videos & sibling video comments
    subtitles: dict[Path, list[Path]] = {}
    subtitle_results: dict[Path, bool] = {}
    attempted_comments: set[Path] = set()
    seen_comments: set[tuple[int, str, str]] = set()
    with db._conn:
        for i, info_file in enumerate(archive_files(root, "**/*.info.json")):
            if i and i % 128 == 0:
                db._conn.commit()
            if not db._conn.in_transaction:
                db._conn.execute("BEGIN")
            indexed = False
            with _rebuild_file(db, info_file, errors):
                indexed = index_video_info_file(
                    db, target, info_file, errors=errors, subtitle_cache=subtitles,
                    subtitle_results=subtitle_results,
                )
            if indexed:
                counts["videos"] += 1
            comments_file = info_file.with_name(info_file.name.removesuffix(".info.json") + ".comments.json")
            if not bili or not comments_file.is_file():
                continue
            # A malformed comment bundle must not roll back the videos preceding it.
            db._conn.commit()
            try:
                info = json.loads(info_file.read_text(encoding="utf-8"))
                if not indexed and not (isinstance(info, dict) and is_playlist(info)):
                    continue
                vid = str(info.get("id") or info.get("display_id") or "")
                aid = str(info.get("aid") or bv_to_av(str(info.get("bvid") or vid)) or "")
                attempted_comments.add(comments_file)
                counts["comments"] += _index_comment_bundle(
                    db,
                    target=target,
                    comment_file=comments_file, seen=seen_comments,
                    carrier_kind="video",
                    default_oid=aid,
                    default_rtype=1,
                    carrier_title=str(info.get("title") or vid),
                    source_url=str(info.get("webpage_url") or f"https://www.bilibili.com/video/{vid}"),
                    up_uid=up_uid,
                )
            except Exception as exc:
                if indexed or comments_file in attempted_comments:
                    _record_err(comments_file, exc)

    # 3. Dynamics & comments
    dyn_root = root / "dynamics"
    if dyn_root.is_dir():
        for dyn_file in archive_files(dyn_root, "*/dynamic.json"):
            source_file = dyn_file
            try:
                item = json.loads(dyn_file.read_text(encoding="utf-8"))
                dyn_id = str(item.get("id_str") or "")
                md_file = dyn_file.with_name("dynamic.md")
                md_text = md_file.read_text(encoding="utf-8") if md_file.is_file() else ""
                db.upsert_dynamic(
                    target_id=target.id,
                    item=item,
                    markdown_content=md_text,
                    images_relpaths=image_paths(dyn_file.parent),
                    folder_relpath=_rel_posix(dyn_file.parent, root),
                )
                counts["dynamics"] += 1
                comments_file = dyn_file.with_name("comments.json")
                if bili and comments_file.is_file():
                    basic = item.get("basic") or {}
                    default_oid = str(basic.get("comment_id_str") or dyn_id)
                    default_rtype = int(basic.get("comment_type") or 17)
                    source_file = comments_file
                    attempted_comments.add(comments_file)
                    counts["comments"] += _index_comment_bundle(
                        db,
                        target=target,
                        comment_file=comments_file, seen=seen_comments,
                        carrier_kind="dynamic",
                        default_oid=default_oid,
                        default_rtype=default_rtype,
                        carrier_title=f"动态 {dyn_id}",
                        source_url=f"https://t.bilibili.com/{dyn_id}",
                        up_uid=up_uid,
                    )
            except Exception as exc:
                _record_err(source_file, exc)

    # 4. Articles & comments
    art_root = root / "articles"
    if art_root.is_dir():
        for art_file in archive_files(art_root, "*/article.json"):
            source_file = art_file
            try:
                payload = json.loads(art_file.read_text(encoding="utf-8"))
                meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
                cv_id = str(payload.get("cv_id") or meta.get("id") or "")
                md_file = art_file.with_name("article.md")
                md_text = md_file.read_text(encoding="utf-8") if md_file.is_file() else ""
                db.upsert_article(
                    target_id=target.id,
                    payload=payload,
                    markdown_content=md_text,
                    images_relpaths=image_paths(art_file.parent),
                    folder_relpath=_rel_posix(art_file.parent, root),
                )
                counts["articles"] += 1
                comments_file = art_file.with_name("comments.json")
                if bili and comments_file.is_file():
                    source_file = comments_file
                    attempted_comments.add(comments_file)
                    counts["comments"] += _index_comment_bundle(
                        db,
                        target=target,
                        comment_file=comments_file, seen=seen_comments,
                        carrier_kind="article",
                        default_oid=cv_id,
                        default_rtype=12,
                        carrier_title=str(meta.get("title") or f"cv{cv_id}"),
                        source_url=f"https://www.bilibili.com/read/cv{cv_id}",
                        up_uid=up_uid,
                    )
            except Exception as exc:
                _record_err(source_file, exc)

    # Subtitles and comment bundles can exist without any carrier metadata.
    for path in archive_files(root, "**/*"):
        if path.suffix.lower() in {".srt", ".vtt"}:
            if path not in subtitle_results:
                # No successfully indexed carrier. Never reopen rejected metadata.
                with _rebuild_file(db, path, errors):
                    subtitle_results[path] = index_subtitle_file(db, target, path, errors=errors, info={})
            continue
        if path.suffix.lower() != ".json" or path in attempted_comments:
            continue
        if bili and path.parent.parent == root / "audio" and re.fullmatch(r"au[1-9][0-9]*", path.stem):
            text_kind = "audio"
        elif not bili and path.parent.parent == root / "community" and path.name == "post.json":
            text_kind = "community"
        elif not bili and path.parent == root / "comments" and not path.name.endswith((".info.json", ".comments.json")):
            text_kind = "youtube_comment"
        else:
            text_kind = None
        if text_kind:
            try:
                db.index_text_file(target, path, text_kind)
            except Exception as exc:
                _record_err(path, exc)
            continue
        if not bili:
            continue
        if path.parent == root / "comments" and not path.name.endswith((".info.json", ".comments.json")):
            kind = ""
        elif path.name.endswith(".comments.json"):
            kind = "video"
        elif path.name == "comments.json" and path.parent.parent in (dyn_root, art_root):
            kind = "dynamic" if path.parent.parent == dyn_root else "article"
        else:
            continue
        try:
            counts["comments"] += _index_comment_bundle(
                db, target=target, comment_file=path, seen=seen_comments, carrier_kind=kind,
                default_oid="", default_rtype={"dynamic": 17, "article": 12}.get(kind, 1),
                carrier_title=path.name, source_url="", up_uid=up_uid,
            )
        except Exception as exc:
            _record_err(path, exc)

    counts["subtitles"] = sum(subtitle_results.values())

    # 5. Favorites
    fav_root = root / "favorites"
    if fav_root.is_dir():
        for fav_file in archive_files(fav_root, "fav_*.json"):
            try:
                payload = json.loads(fav_file.read_text(encoding="utf-8"))
                db.upsert_favorite_folder(
                    target_id=target.id,
                    folder=payload.get("folder") or {},
                    medias=payload.get("medias") or [],
                )
                counts["favorites"] += 1
            except Exception as exc:
                _record_err(fav_file, exc)

    return counts
