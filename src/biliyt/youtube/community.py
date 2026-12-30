"""YouTube posts tab, with feed continuations separate from post threads."""

import hashlib
import io
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urlsplit

from PIL import Image

from ..state import _write_json_atomic, _write_text_atomic
from .common import BASE, POST, channel_base, check_channel, explicit_channel, now, output, read


def walk(value):
    if isinstance(value, list):
        for row in value:
            yield from walk(row)
    elif isinstance(value, dict):
        for name, row in value.items():
            yield name, row
            if name not in (
                "backstagePostRenderer",
                "postRenderer",
                "comments",
                "replies",
                "menu",
                "sharedPostRenderer",
            ):
                yield from walk(row)


def text(body):
    return body.get("simpleText") or "".join(x.get("text", "") for x in body.get("runs", []))


def action(row):
    endpoint = row.get("navigationEndpoint", {})
    watch = endpoint.get("watchEndpoint", {})
    url = endpoint.get("urlEndpoint", {}).get("url", "")
    if url and urlsplit(url).path == "/redirect":
        url = parse_qs(urlsplit(url).query).get("q", [""])[0]
    values = dict(
        text=row.get("text"),
        channel=endpoint.get("browseEndpoint", {}).get("browseId"),
        video=watch.get("videoId"),
        list=watch.get("playlistId"),
        url=url,
    )
    return {k: v for k, v in values.items() if v}


def post(row, channel):
    key = row["postId"]
    if not POST.fullmatch(key) or re.fullmatch(r"(?i:con|prn|aux|nul|com\d|lpt\d)", key):
        raise ValueError("bad post id")
    check_channel(row["authorEndpoint"]["browseEndpoint"]["browseId"], channel)
    body = row.get("contentText") or {}
    attachments = row.get("backstageAttachment") or {}
    pictures = []
    for name, item in walk(attachments):
        if name == "backstageImageRenderer":
            pictures.append([{k: x.get(k) for k in ("width", "height", "url")} for x in item["image"]["thumbnails"]])
    if not text(body) and not attachments:
        raise ValueError("empty post")
    return dict(
        id=key,
        channel=channel,
        author=text(row.get("authorText", {})),
        published_relative=text(row.get("publishedTimeText", {})),
        text=text(body),
        runs=[action(x) for x in body.get("runs", [])],
        pictures=pictures,
        attached_kinds=list(attachments),
        url=f"{BASE}/post/{key}",
        observed_at=now(),
    )


def feed(ydl, target, expected):
    ie = ydl.get_info_extractor("YoutubeTab")
    ie.initialize()
    url = channel_base(target) + "/posts"
    data, cfg = ie._extract_data(url, target.id)
    channel = check_channel(data["metadata"]["channelMetadataRenderer"]["externalId"], expected)
    tab = ie._extract_selected_tab(ie._extract_tab_renderers(data))
    if ie._extract_tab_id_and_name(tab)[0] not in ("community", "posts"):
        raise ValueError("posts tab unavailable")
    page = tab["content"]
    seen = set()
    session = ie._extract_delegated_session_id(cfg, data)
    visitor = ie._extract_visitor_data(data, cfg)
    while True:
        queries = {}
        marker = found = False
        for kind, row in walk(page):
            if kind in ("backstagePostRenderer", "postRenderer"):
                found = True
                yield post(row, channel)
            elif kind in ("sharedPostRenderer", "postViewModel", "backstagePostViewModel"):
                raise ValueError("unsupported post renderer")
            elif kind in ("continuationItemRenderer", "continuationItemViewModel", "nextContinuationData"):
                marker = True
            elif isinstance(row, dict):
                query = ie._extract_continuation(row)
                if query:
                    queries[query["continuation"]] = query
            elif kind == "continuationItems":
                query = ie._extract_continuation({"contents": row})
                if query:
                    queries[query["continuation"]] = query
        if not queries:
            if marker or not found and not any(k == "messageRenderer" for k, _ in walk(page)):
                raise ValueError("unrecognized posts page")
            return
        if len(queries) != 1 or seen.intersection(queries):
            raise ValueError("ambiguous or repeated continuation")
        token, query = queries.popitem()
        seen.add(token)
        headers = ie.generate_api_headers(ytcfg=cfg, delegated_session_id=session, visitor_data=visitor)
        page = ie._extract_response(
            item_id=target.id,
            query=query,
            headers=headers,
            ytcfg=cfg,
            check_get_keys=(
                "continuationContents",
                "onResponseReceivedActions",
                "onResponseReceivedEndpoints",
                "onResponseReceivedCommands",
            ),
        )
        visitor = ie._extract_visitor_data(page) or visitor


def download(run, ydl, doc, position, choices):
    url = max(choices, key=lambda x: (x.get("width") or 0) * (x.get("height") or 0))["url"]
    if url.startswith("//"):
        url = "https:" + url
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.port not in (None, 443)
        or not (parsed.hostname or "").endswith((".ytimg.com", ".ggpht.com", ".googleusercontent.com"))
    ):
        raise ValueError("unexpected image host")
    run.pause()
    with ydl.urlopen(url) as response:
        limit = 32 * 1024 * 1024
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("image too large")
    with Image.open(io.BytesIO(data)) as image:
        suffix = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif", "AVIF": "avif"}[image.format]
        width, height = image.size
        image.verify()
    with Image.open(io.BytesIO(data)) as image:
        image.load()
    digest = hashlib.sha256(data).hexdigest()
    name = f"{position:03d}-{digest}.{suffix}"
    path = output(run.target, "community", doc["id"], "images", name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp")
    temp = Path(tmp.name)
    try:
        with tmp:
            tmp.write(data)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return dict(position=position, path="images/" + name, sha256=digest, size=len(data), width=width, height=height)


def existing(run, doc, old):
    result = {}
    for image in old.get("images", []):
        n = image["position"]
        if not 1 <= n <= len(doc["pictures"]) or old["pictures"][n - 1] != doc["pictures"][n - 1]:
            continue
        if not re.fullmatch(r"images/[-\w]+\.[a-z]+", image["path"]):
            raise ValueError("unsafe image path")
        path = output(run.target, "community", doc["id"], image["path"])
        if (
            path.is_file()
            and path.stat().st_size == image["size"]
            and hashlib.sha256(path.read_bytes()).hexdigest() == image["sha256"]
        ):
            result[n] = image
    return result


def markdown(doc):
    images = "".join(f"![配图 {x['position']}]({x['path']})\n\n" for x in doc.get("images", []))
    return doc["text"] + "\n\n" + images + "[YouTube 社区帖子](" + doc["url"] + ")\n"


def save_post(run, ydl, doc):
    key = doc["id"]
    target = run.target
    path = output(target, "community", key, "post.json")
    md = output(target, "community", key, "post.md")
    old = read(path)
    if old and (old["id"] != key or old["channel"] != doc["channel"]):
        raise ValueError("post identity conflict")
    unknown = set(doc["attached_kinds"]) - {"backstageImageRenderer", "postMultiImageRenderer"}
    if unknown:
        run.warn(f"{key} 未下载的附件类型 {', '.join(sorted(unknown))}")
    images = existing(run, doc, old)
    missing = (
        [n for n in range(1, len(doc["pictures"]) + 1) if n not in images] if target.archive.download_images else []
    )
    if images:
        doc["images"] = list(images.values())
    # Preserve existing text snapshots even if the live tab edits or truncates a post.
    if old and old.get("text") and (old["text"] != doc["text"] or old.get("runs") != doc["runs"]):
        run.warn(f"{key} 社区帖正文发生变化，已保留本地正文")
    if old and old.get("text"):
        for field in ("text", "runs", "author", "url", "observed_at", "published_relative"):
            if field in old:
                doc[field] = old[field]
    unchanged = old and all(old.get(k) == doc[k] for k in ("pictures", "attached_kinds", "text", "runs"))
    if unchanged and old.get("images", []) == list(images.values()) and not missing:
        if md.is_file() and md.stat().st_size:
            run.stats.already_archived += 1
            run.clear(key)
        else:
            run.pending += 1
            if not run.dry:
                _write_text_atomic(md, markdown(old))
                run.save(key, old["observed_at"])
        return
    run.pending += 1
    if run.dry:
        return
    # Keep text and successful image references even if a later request fails.
    try:
        for n in missing:
            images[n] = download(run, ydl, doc, n, doc["pictures"][n - 1])
    finally:
        if images:
            doc["images"] = [images[n] for n in sorted(images)]
        _write_json_atomic(path, doc)
        run.index_text(path)
        _write_text_atomic(md, markdown(doc))
    run.save(key, doc["observed_at"])


def sync(run, retry=None, channel=None):
    expected = explicit_channel(run.target)
    if channel:
        expected = check_channel(channel, expected)
    seen = set()
    with run.client() as ydl:
        for doc in feed(ydl, run.target, expected):
            key = doc["id"]
            if key in seen or retry and key != retry:
                continue
            seen.add(key)
            run.stats.discovered += 1
            try:
                save_post(run, ydl, doc)
            except Exception as exc:
                run.fail(exc, key, doc["channel"])
            if run.done or retry:
                return
            if not run.full and run.target.filters.recent_limit and len(seen) >= run.target.filters.recent_limit:
                return
        if retry or run.log.partial:
            raise ValueError("incomplete feed")
        run.clear(None)
