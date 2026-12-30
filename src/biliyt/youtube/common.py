"""Shared YouTube request and delivery boundaries."""

import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from ..bilibili.archiver import ExtendedModuleStats
from ..options import build_probe_opts
from ..outputs import ProtectOutputsPP

BASE = "https://www.youtube.com"
VIDEO = re.compile(r"[-_a-zA-Z0-9]{11}")
POST = re.compile(r"[-_a-zA-Z0-9]{1,180}")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def channel_base(target):
    url = urlsplit(target.url)
    match = re.fullmatch(r"/(@[^/]+|(?:channel|user|c)/[^/]+)(?:/[^/]+)?/?", url.path)
    if url.hostname not in {"youtube.com", "www.youtube.com", "m.youtube.com"} or not match:
        raise ValueError("channel URL required")
    return f"{BASE}/{match[1]}"


def check_channel(value, expected=None):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"UC[-\w]{22}", value, re.ASCII)
        or expected
        and value != expected
    ):
        raise ValueError("channel mismatch")
    return value


def explicit_channel(target):
    path = urlsplit(target.url).path
    if path.startswith("/channel/"):
        return check_channel(path.split("/")[2])


def output(target, *parts):
    path = target.download_dir.joinpath(*parts)
    ProtectOutputsPP._status(path, target.download_dir)
    return path


def read(path):
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def circuit(error):
    text = str(error).lower()
    status = getattr(error, "status", None)
    if status == 429 or re.search(r"\b429\b|too many requests|rate.limit|unusual traffic", text):
        return "circuit:rate_limited"
    if status in (401, 403) or re.search(
        r"\b40[13]\b|sign in to confirm|login required|cookies are no longer valid|not a bot|请登录", text
    ):
        return "circuit:auth_required"


class Signals:
    """Consume yt-dlp messages without retaining request URLs or diagnostics."""

    closed = partial = top = other_sort = False
    reported = None
    stopped = None

    def debug(self, msg):
        text = str(msg).lower()
        if "sorting comments by" in text:
            self.top = any(word in text for word in ("top", "热门", "熱門", "最相关", "最相關"))
            self.other_sort = any(word in text for word in ("newest", "最新"))
        if match := re.search(r"downloading ~(\d+) comments", text):
            self.reported = int(match[1])
        if "interrupted by user" in text:
            raise KeyboardInterrupt
        if "looping" in text:
            self.partial = True

    info = debug

    def warning(self, msg):
        text = str(msg).lower()
        self.stopped = self.stopped or circuit(msg)
        if self.stopped:
            raise RuntimeError(self.stopped)
        if re.search(
            r"comments (?:are |have been )?(disabled|turned off)|评论已关闭|已关闭评论|已停用[评評][论論]|已[關关][闭閉]留言|已停用留言",
            text,
        ):
            self.closed = True
        elif re.search(r"incomplete|partial|timed? ?out|loop|no data|error|unable to|truncated|failed", text):
            self.partial = True

    error = warning


class Run:
    def __init__(self, engine, target, module, limit, dry, full):
        self.engine, self.target, self.module = engine, target, module
        self.limit, self.dry, self.full = limit, dry, full
        self.stats = ExtendedModuleStats()
        self.pending = 0
        self.log = Signals()
        self.requested = False
        self.channel = None
        self.item_type = "youtube_comment" if module == "comments" else "youtube_community"

    @property
    def done(self):
        return self.log.stopped or self.limit is not None and self.pending >= self.limit

    def pause(self):
        if self.log.stopped:
            raise RuntimeError(self.log.stopped)
        if self.requested:
            self.engine._sleeper(self.target.rate_limit.sleep_interval)
        self.requested = True

    def client(self, **options):
        self.pause()
        self.log = Signals()
        opts = build_probe_opts(self.target, full=True, logger=self.log)
        opts.update(no_warnings=False, ignoreerrors=False, extractor_retries=0, retries=0)
        opts.update(options)
        return self.engine._ydl_factory(opts)

    def url(self, key):
        if not key:
            return BASE + ("/comments" if self.module == "comments" else "/posts")
        return BASE + ("/watch?v=" if self.module == "comments" else "/post/") + key

    def clear(self, key):
        if not self.dry:
            self.engine.state.remove_failure(self.target.id, self.url(key), item_type=self.item_type)

    def fail(self, exc, key=None, channel=None):
        self.log.stopped = self.log.stopped or circuit(exc)
        reason = self.log.stopped or f"{self.module}: {key or 'listing'} ({type(exc).__name__})"
        self.stats.failed += 1
        self.stats.errors.append(reason)
        if not self.dry:
            self.engine.state.record_failure(
                target_id=self.target.id,
                platform="youtube",
                url=self.url(key),
                item_type=self.item_type,
                video_id=key,
                error=reason,
                extra={"channel": channel} if channel else {},
            )

    def save(self, key, stamp, *, closed=False):
        self.engine.state.append_namespace_archive(self.target.id, self.module, key, meta=stamp, update_meta=True)
        self.clear(key)
        if closed:
            self.stats.closed += 1
        else:
            self.stats.saved += 1

    def index_text(self, path):
        from ..db import ArchiveDB

        kind = "youtube_comment" if self.module == "comments" else "community"
        try:
            with ArchiveDB(self.engine.state.state_dir / "biliyt.db") as db:
                db.index_text_file(self.target, path, kind)
        except Exception as exc:
            self.warn(f"{path.name} 检索更新失败：{exc}")

    def warn(self, message):
        self.engine._emit("item_warning", target=self.target, message=message)
