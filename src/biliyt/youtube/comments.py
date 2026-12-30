"""Visible YouTube top threads, using only the watch-next and comments APIs."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from yt_dlp.utils import traverse_obj

from ..options import evaluate_video_filters
from ..outputs import LocalFiles
from ..state import _write_json_atomic, _write_text_atomic
from .common import BASE, VIDEO, channel_base, check_channel, explicit_channel, now, output, read

FIELDS = (
    "id",
    "parent",
    "text",
    "author",
    "author_id",
    "author_is_uploader",
    "author_is_verified",
    "like_count",
    "is_favorited",
    "is_pinned",
    "_time_text",
    "timestamp",
)


def policy(cfg):
    return dict(
        sort="top",
        pinned=cfg.include_pinned,
        top_non_pinned=cfg.top_n,
        max_root_scan=cfg.top_n + 1,
        reply_request_per_thread=cfg.max_replies_per_thread,
        only_available=True,
    )


def curate(rows, cfg):
    by_id = {}
    children = defaultdict(list)
    for row in rows:
        key, parent = row["id"], row["parent"]
        if not isinstance(key, str) or not key or key == "root" or not isinstance(parent, str) or not parent:
            raise ValueError("invalid comment identity")
        if key in by_id:
            old = by_id[key]
            if (old["parent"], old.get("text")) != (parent, row.get("text")):
                raise ValueError("conflicting comment")
            if row.get("is_pinned"):
                old["is_pinned"] = True
            continue
        by_id[key] = {k: row[k] for k in FIELDS if k in row}
        children[parent].append(key)

    roots = children["root"]
    pinned = [k for k in roots if by_id[k].get("is_pinned") and cfg.include_pinned]
    top = [k for k in roots if not by_id[k].get("is_pinned")][: cfg.top_n]
    selected = set(pinned + top)
    chosen = []
    depth = capped = visited = 0
    # Each unique ID has one parent. Any node unreachable from root is orphaned or cyclic.
    for root in roots:
        stack = [(root, 0)]
        while stack:
            key, level = stack.pop()
            visited += 1
            if root in selected:
                chosen.append(by_id[key])
                depth = max(level, depth)
            stack.extend((child, level + 1) for child in reversed(children[key]))
        if root in selected and cfg.max_replies_per_thread and len(children[root]) >= cfg.max_replies_per_thread:
            capped += 1
    if visited != len(by_id):
        raise ValueError("broken reply chain")
    return dict(
        pinned=pinned,
        top=top,
        comments=chosen,
        received=len(rows),
        scanned_roots=len(roots),
        duplicates=len(rows) - len(by_id),
        not_selected=len(by_id) - len(chosen),
        reply_count=len(chosen) - len(selected),
        replies_at_request_limit=capped,
        max_depth=depth,
    )


def markdown(doc):
    lines = [
        f"# {doc['title']}",
        "",
        f"[YouTube]({BASE}/watch?v={doc['id']})",
        "",
        f"可见热门评论快照，最多 {doc['policy']['top_non_pinned']} 条非置顶主评论，每线程请求上限 {doc['policy']['reply_request_per_thread']} 条回复。",
        "",
    ]
    for row in doc["comments"]:
        label = "置顶" if row.get("is_pinned") else ("主评论" if row["parent"] == "root" else "回复 " + row["parent"])
        lines.extend([f"### {label} · {row.get('author') or ''} · {row['id']}", "", str(row.get("text") or ""), ""])
    return "\n".join(lines)


def fetch(run, key, expected):
    cfg = run.target.archive.comments
    rules = policy(cfg)
    args = dict(run.target.extractor_args or {})
    args["youtube"] = {
        **args.get("youtube", {}),
        "max_comments": ["", str(rules["max_root_scan"]), "", str(cfg.max_replies_per_thread)],
        "comment_sort": ["top"],
    }
    with run.client(getcomments=True, extractor_args=args) as ydl:
        ie = ydl.get_info_extractor("Youtube")
        ie.initialize()
        data = ie._extract_response(item_id=key, query={"videoId": key}, ep="next", check_get_keys="contents")
        if data["currentVideoEndpoint"]["watchEndpoint"]["videoId"] != key:
            raise ValueError("wrong video")
        items = data["contents"]["twoColumnWatchNextResults"]["results"]["results"]["contents"]
        owner = traverse_obj(
            items,
            (
                ...,
                "videoSecondaryInfoRenderer",
                "owner",
                "videoOwnerRenderer",
                "navigationEndpoint",
                "browseEndpoint",
                "browseId",
            ),
            get_all=False,
        )
        channel = check_channel(owner, expected)
        title = ie._get_text(items, (..., "videoPrimaryInfoRenderer", "title")) or ""
        reported = ie._get_count(
            items, (..., "itemSectionRenderer", "contents", ..., "commentsEntryPointHeaderRenderer", "commentCount")
        )
        result = ie.extract_comments({}, key, items, None)()
        rows = result["comments"]
        log = run.log
        if log.stopped or log.other_sort:
            raise ValueError("unable to confirm top order")
        status = dict(id=key, channel=channel, at=now(), partial=log.partial, sort_unconfirmed=False, capped=0)
        if log.reported is not None:
            reported = log.reported
        if reported is not None:
            status["reported"] = reported
        if rows is None:
            if result.get("comment_count") is not None or log.partial:
                raise ValueError("ambiguous restriction")
            return dict(status, status="closed" if log.closed else "restricted"), None
        if not isinstance(rows, list) or result.get("comment_count") != len(rows):
            raise ValueError("incomplete count")
        status["sort_unconfirmed"] = not log.top and bool(rows or reported)
        if not rows and (reported != 0 or log.partial):
            return dict(status, status="top_unavailable", partial=True), None
        bundle = curate(rows, cfg)
        doc = dict(
            id=key,
            title=title,
            channel=channel,
            at=status["at"],
            policy=rules,
            published_time_source="relative text as supplied, timestamps estimated by yt-dlp",
            **bundle,
        )
        return dict(status, status="saved" if rows else "empty", capped=bundle["replies_at_request_limit"]), doc


def candidates(run):
    target = run.target
    expected = explicit_channel(target)
    if target.archive.comments.scope == "listing":
        channel_base(target)
        with run.client(extract_flat=True, lazy_playlist=True) as ydl:
            listing_log = run.log
            info = ydl.extract_info(target.url, download=False)
            channel = check_channel(info.get("channel_id") or info.get("id"), expected)
            seen = set()
            for index, entry in enumerate(info["entries"]):
                if not run.full and target.filters.recent_limit and index >= target.filters.recent_limit:
                    break
                key = entry["id"]
                if not VIDEO.fullmatch(key):
                    raise ValueError("invalid video")
                if entry.get("channel_id"):
                    check_channel(entry["channel_id"], channel)
                if key in seen or evaluate_video_filters(entry, target.filters, target.platform, incomplete=True):
                    continue
                seen.add(key)
                yield key, channel, entry
            if listing_log.partial:
                raise ValueError("partial listing")
        return

    archived = {
        line.split()[1]
        for line in run.engine.state.read_archive_entries(target.id)
        if len(line.split()) == 2 and line.split()[0].lower() == "youtube"
    }
    local = LocalFiles(target, archived)
    for key in sorted(archived.union(local.files)):
        if not VIDEO.fullmatch(key):
            continue
        files = local.files.get(key)
        if key not in archived and not (files.info or files.audio or files.video or files.subtitles):
            continue
        info = read(files.info) if files and files.info else {}
        channel = check_channel(info["channel_id"], expected) if info.get("channel_id") else expected
        yield key, channel, info


def recent(info, at, days):
    if not days:
        return False
    try:
        published = (
            datetime.fromtimestamp(info["timestamp"], timezone.utc)
            if info.get("timestamp")
            else datetime.strptime(info["upload_date"], "%Y%m%d").replace(tzinfo=timezone.utc)
        )
        today = datetime.now(timezone.utc)
        return today - published <= timedelta(days=days) and today - datetime.fromisoformat(at) >= timedelta(hours=12)
    except (TypeError, ValueError, KeyError, OverflowError, OSError):
        return False


def restore_status(doc, cfg):
    """Recover only facts carried by the snapshot, never infer extraction diagnostics."""
    rows = doc["comments"]
    rules = doc["policy"]
    if rules["sort"] != "top" or not rules["only_available"]:
        raise ValueError("unsupported comment policy")
    verified = curate(
        rows,
        cfg.model_copy(
            update={
                "top_n": rules["top_non_pinned"],
                "include_pinned": rules["pinned"],
                "max_replies_per_thread": rules["reply_request_per_thread"],
            }
        ),
    )
    if (
        not isinstance(rows, list)
        or not doc.get("at")
        or verified["duplicates"]
        or verified["not_selected"]
        or any(doc[k] != verified[k] for k in ("pinned", "top", "reply_count"))
        or len(rows) + doc["duplicates"] + doc["not_selected"] != doc["received"]
    ):
        raise ValueError("invalid saved comments")
    return dict(
        id=doc["id"],
        channel=doc["channel"],
        at=doc["at"],
        status="saved" if rows else "empty",
        capped=verified["replies_at_request_limit"],
    )


def one(run, key, expected, info, refresh):
    target = run.target
    cfg = target.archive.comments
    path = output(target, "comments", key + ".json")
    md = output(target, "comments", key + ".md")
    check = output(target, "comments", "status", key + ".json")
    old, previous = read(path), read(check)
    for record in (old, previous):
        if record:
            if record["id"] != key:
                raise ValueError("video mismatch")
            expected = check_channel(record["channel"], expected)
    restore = bool(old and not previous and not refresh)
    if not refresh and (restore or not recent(info, previous.get("at"), cfg.refresh_recent_days)):
        if previous.get("status") in ("closed", "restricted"):
            run.stats.already_archived += 1
            return
        if restore or (
            old
            and previous.get("status") in ("saved", "empty")
            and old.get("at") == previous["at"]
            and not previous.get("partial")
        ):
            missing_md = not md.is_file() or not md.stat().st_size
            if restore or missing_md:
                restored = restore_status(old, cfg)
                run.pending += 1
                if not run.dry:
                    if missing_md:
                        _write_text_atomic(md, markdown(old))
                    if restore:
                        _write_json_atomic(check, restored)
                    run.save(key, old["at"])
            else:
                run.stats.already_archived += 1
            return
    run.pending += 1
    if run.dry:
        return
    if run.channel:
        expected = check_channel(run.channel, expected)
    if not expected:
        with run.client() as ydl:
            ie = ydl.get_info_extractor("YoutubeTab")
            ie.initialize()
            data, _ = ie._extract_data(channel_base(target), target.id)
            expected = check_channel(data["metadata"]["channelMetadataRenderer"]["externalId"])
    run.channel = expected
    status, doc = fetch(run, key, expected)
    if doc and not (status["partial"] and old):
        _write_json_atomic(path, doc)
        run.index_text(path)
        _write_text_atomic(md, markdown(doc))
    _write_json_atomic(check, status)
    if status["partial"]:
        raise ValueError("partial comments")
    if status["sort_unconfirmed"]:
        run.warn(f"{key} 热门排序未经确认")
    run.save(key, status["at"], closed=status["status"] in ("closed", "restricted"))


def sync(run, refresh=False, retry=None, channel=None):
    if retry:
        expected = explicit_channel(run.target)
        source = [(retry, check_channel(channel, expected) if channel else expected, {})]
    else:
        source = candidates(run)
    for key, expected, info in source:
        run.stats.discovered += 1
        try:
            one(run, key, expected, info, refresh or bool(retry))
        except Exception as exc:
            run.fail(exc, key, expected)
        if run.done:
            return
    if not retry:
        run.clear(None)
