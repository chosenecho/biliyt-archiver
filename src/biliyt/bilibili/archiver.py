"""Bilibili extended content archiver (profile, dynamics, articles, favorites, comments)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import islice
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Callable

from ..config import ResolvedTarget
from ..outputs import is_temporary
from ..platform import Platform, extract_bilibili_uid, is_playlist
from ..state import FailedRecord, StateStore
from .client import (
    BilibiliApiError,
    BilibiliAuthError,
    BilibiliRiskControlError,
    BilibiliWebClient,
)
from .identifiers import base_bvid, bv_to_av, reply_involves_up
from .render import (
    ImageLocalizer,
    article_html,
    extract_dynamic_image_urls,
    extract_legacy_html_images,
    extract_opus_image_urls,
    extract_profile_banner_url,
    format_unix_date,
    normalize_url,
    render_article_markdown,
    render_comments_markdown,
    render_dynamic_markdown,
    render_favorite_folder_markdown,
    render_favorites_index_markdown,
    render_legacy_html_markdown,
    render_opus_body_markdown,
    render_profile_markdown,
    sanitize_filename,
)

_COMMENT_REFRESH_MIN_INTERVAL = timedelta(hours=12)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _parse_unix_datetime(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and value > 0:
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    return None


def _parse_upload_date(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if len(cleaned) == 8 and cleaned.isdigit():
        try:
            return datetime.strptime(cleaned, "%Y%m%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _parse_iso_datetime(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _favorite_fingerprint(folder: dict[str, Any], title: str) -> str:
    count = folder.get("media_count")
    mtime = folder.get("mtime") or folder.get("ctime") or ""
    title_hash = hashlib.sha1(title.encode("utf-8")).hexdigest()[:12]
    return f"count={count}|mtime={mtime}|title={title_hash}"


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _refreshable(target: ResolvedTarget, path: Path) -> bool:
    return (
        path.is_file() and not path.is_symlink() and not is_temporary(target, path)
        and ".biliyt" not in path.relative_to(target.download_dir).parts
        and path.resolve().is_relative_to(target.download_dir.resolve())
    )


def _refresh_files(files: dict[Path, str]) -> None:
    # Stage all writes before replacing originals. Roll back a partial pair on I/O errors.
    pending = {}
    previous = {}
    replaced = []
    try:
        for path, text in files.items():
            previous[path] = path.read_bytes() if path.exists() else None
            with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
                pending[path] = Path(temp.name)
                temp.write(text.encode("utf-8"))
            if path.exists():
                pending[path].chmod(path.stat().st_mode & 0o777)
        for path, staged in pending.items():
            staged.replace(path)
            replaced.append(path)
    except OSError:
        for path in replaced:
            if previous[path] is None:
                path.unlink()
            else:
                path.write_bytes(previous[path])
        raise
    finally:
        for staged in pending.values():
            staged.unlink(missing_ok=True)


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except Exception:
        return path.as_posix()


@dataclass
class ExtendedModuleStats:
    discovered: int = 0
    already_archived: int = 0
    saved: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    closed: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "discovered": self.discovered,
            "already_archived": self.already_archived,
            "saved": self.saved,
            "failed": self.failed,
            **({"closed": self.closed} if self.closed else {}),
        }


class _ModuleInterrupted(Exception):
    """Carry committed module progress without counting the circuit twice."""

    def __init__(self, module: str, stats: ExtendedModuleStats,
                 cause: BilibiliRiskControlError | BilibiliAuthError) -> None:
        super().__init__(str(cause))
        self.module = module
        self.stats = stats
        self.cause = cause


@dataclass
class ExtendedProbeSummary:
    uid: int | None = None
    dynamics_sampled: int = 0
    dynamics_pending: int = 0
    articles_total: int = 0
    articles_pending: int = 0
    favorites_folders: int = 0
    error: str | None = None


@dataclass
class _CommentCarrier:
    kind: str  # "videos" | "dynamics" | "articles" | "music"
    oid: str
    rtype: int
    title: str
    json_path: Path
    md_path: Path
    archive_key: str
    source_url: str
    published_at: datetime | None = None


class _IncompleteImages(OSError):
    def __init__(self, source: Path, count: int):
        super().__init__(f"{count} 张图片下载失败")
        self.source = source


def _write_post(source: Path, payload: dict[str, Any], markdown: str) -> str:
    md = source.with_suffix(".md")
    if source.exists():
        raise FileExistsError(f"已有归档，拒绝覆盖 {source}")
    if md.is_file():
        markdown = md.read_text(encoding="utf-8")
    _write_json(source, payload)
    if not md.exists():
        _write_text(md, markdown)
    return markdown


def _article_images(meta: dict[str, Any], opus_detail: dict[str, Any] | None, html_text: str | None) -> list[str]:
    img_urls: list[str] = []
    if opus_detail:
        img_urls.extend(extract_opus_image_urls(opus_detail))
    if html_text:
        img_urls.extend(extract_legacy_html_images(html_text))
    for cover_url in (meta.get("origin_image_urls") or meta.get("image_urls") or []):
        if isinstance(cover_url, str) and cover_url:
            img_urls.append(normalize_url(cover_url))
    return img_urls


def create_bilibili_client(target: ResolvedTarget) -> BilibiliWebClient:
    """Create the common authenticated, throttled client for a resolved target."""
    return BilibiliWebClient(
        cookies_file=target.auth.cookies_file,
        proxy=target.proxy,
        sleep_min=target.archive.api_sleep_min,
        sleep_max=target.archive.api_sleep_max,
    )


class BilibiliArchiver:
    """Orchestrates archiving of Bilibili profile, dynamics, articles, favorites, and comments."""

    def __init__(
        self,
        state: StateStore,
        *,
        client_factory: Callable[[ResolvedTarget], BilibiliWebClient] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.state = state
        self._client_factory = client_factory or self._default_client_factory
        self._on_event = on_event

    @staticmethod
    def _default_client_factory(target: ResolvedTarget) -> BilibiliWebClient:
        return create_bilibili_client(target)

    def _emit(self, event: str, **payload: Any) -> None:
        if self._on_event:
            self._on_event(event, payload)

    def _open_db(self) -> Any:
        from ..db import ArchiveDB

        return ArchiveDB(self.state.state_dir / "biliyt.db")

    def _try_index(self, target: ResolvedTarget, module: str, item_id: str, fn: Callable[[Any], None]) -> None:
        try:
            with self._open_db() as db:
                fn(db)
        except Exception as exc:
            self._emit("ext_index_warning", target=target, module=module, item_id=item_id, error=str(exc))

    # ------------------------------------------------------------------
    # Lightweight probe
    # ------------------------------------------------------------------

    def probe_extended(
        self,
        target: ResolvedTarget,
        *,
        limit_override: int | None = None,
    ) -> ExtendedProbeSummary:
        summary = ExtendedProbeSummary()
        if target.platform != Platform.BILIBILI:
            return summary

        uid = extract_bilibili_uid(target.source)
        summary.uid = uid
        if uid is None:
            summary.error = "无法从 target.source 提取 B 站 UID（合集/收藏夹直链跳过扩展探查）"
            return summary

        cfg = target.archive
        try:
            with self._client_factory(target) as client:
                if cfg.dynamics:
                    page = client.get_dynamics_page(uid)
                    items = [i for i in (page.get("items") or []) if isinstance(i, dict)]
                    archived = self.state.read_namespace_archive(target.id, "dynamics")
                    lim = limit_override or cfg.dynamics_limit
                    sampled = items[:lim] if lim else items
                    summary.dynamics_sampled = len(sampled)
                    summary.dynamics_pending = sum(
                        1 for it in sampled if str(it.get("id_str") or "") not in archived
                    )

                if cfg.articles:
                    page = client.get_articles_page(uid, pn=1, ps=30)
                    articles = [a for a in (page.get("articles") or []) if isinstance(a, dict)]
                    archived = self.state.read_namespace_archive(target.id, "articles")
                    summary.articles_total = int(page.get("count") or len(articles))
                    lim = limit_override or cfg.articles_limit
                    sampled = articles[:lim] if lim else articles
                    summary.articles_pending = sum(
                        1 for a in sampled if f"cv{a.get('id')}" not in archived
                    )

                if cfg.favorites:
                    favs = client.get_created_favorites(uid)
                    folders = [f for f in (favs.get("list") or []) if isinstance(f, dict)]
                    summary.favorites_folders = len(folders)
        except Exception as exc:
            summary.error = str(exc)

        return summary

    # ------------------------------------------------------------------
    # Profile
    # ------------------------------------------------------------------

    @staticmethod
    def _profile_collections(client: BilibiliWebClient, uid: int) -> list[dict[str, Any]]:
        """Fetch all public lists. The API can repeat IDs across page boundaries."""
        seasons: list[dict[str, Any]] = []
        series: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        page_num = 1
        total = None
        while True:
            data = client.get_collections(uid) if page_num == 1 else client.get_collections(uid, page_num=page_num)
            lists = data.get("items_lists")
            if not isinstance(lists, dict) or not any(k in lists for k in ("page", "seasons_list", "series_list")):
                raise ValueError("主页合集响应缺少列表")
            page = lists.get("page") or {}
            if page_num == 1:
                total = int(page["total"]) if "total" in page else None
            elif int(page.get("total", -1)) != total:
                raise ValueError("主页合集总数发生变化，请重试")
            before = len(seasons) + len(series)
            for name, key, rows in (("seasons_list", "season_id", seasons), ("series_list", "series_id", series)):
                for row in lists.get(name) or []:
                    meta = row.get("meta") or row
                    if meta.get(key):
                        identity = (key, str(meta[key]))
                        if identity in seen:
                            continue
                        seen.add(identity)
                    rows.append(row)
            count = len(seasons) + len(series)
            if total is None or count == total:
                return seasons + series
            if count == before or count > total:
                raise ValueError(f"主页合集分页不完整，已获取 {count} 项，平台报告 {total} 项")
            page_num += 1

    @staticmethod
    def _load_members(client: BilibiliWebClient, uid: int, collection: dict[str, Any]) -> None:
        meta = collection.get("meta") or collection
        ids = []
        for kind in ("season", "series"):
            value = str(meta.get(f"{kind}_id") or "")
            if value.isascii() and value.isdigit() and int(value) > 0:
                ids.append((kind, int(value)))
        if len(ids) != 1:
            return  # Preserve untyped objects without guessing their identity.
        kind, list_id = ids[0]
        members: dict[int, dict[str, Any]] = {}
        expected = int(meta["total"]) if meta.get("total") is not None else None
        pn = 1
        while True:
            data = client.get_collection_page(uid, kind, list_id, pn=pn)
            total = int(data["page"]["total"])
            if expected is None:
                expected = total
            if total != expected:
                raise ValueError(f"{kind} {list_id} 主页与详情条数不一致：{expected} / {total}")
            before = len(members)
            for item in data.get("archives") or []:
                aid = int(item["aid"])
                if aid <= 0 or not item.get("bvid"):
                    raise ValueError(f"{kind} {list_id} 存在无效视频标识")
                member = {"aid": aid, "bvid": item["bvid"], "title": item.get("title") or ""}
                if members.setdefault(aid, member)["bvid"] != item["bvid"]:
                    raise ValueError(f"{kind} {list_id} 视频标识冲突 av{aid}")
            if len(members) == total:
                collection["members"] = list(members.values())
                return
            if len(members) == before or len(members) > total:
                raise ValueError(f"{kind} {list_id} 成员分页不完整：{len(members)} / {total}")
            pn += 1

    def sync_profile(
        self,
        target: ResolvedTarget,
        client: BilibiliWebClient,
        uid: int,
        *,
        dry_run: bool = False,
    ) -> ExtendedModuleStats:
        stats = ExtendedModuleStats(discovered=1)
        self._emit("ext_module_start", target=target, module="profile")
        if dry_run:
            self._emit("ext_module_done", target=target, module="profile", stats=stats)
            return stats

        profile_dir = target.download_dir / "profile"
        try:
            user_info = client.get_user_info(uid)
            relation_stat: dict[str, Any] | None = None
            upstat: dict[str, Any] | None = None

            try:
                relation_stat = client.get_relation_stat(uid)
            except (BilibiliRiskControlError, BilibiliAuthError):
                raise
            except BilibiliApiError:
                pass
            try:
                upstat = client.get_upstat(uid)
            except (BilibiliRiskControlError, BilibiliAuthError):
                raise
            except BilibiliApiError:
                pass
            collections = self._profile_collections(client, uid)
            if target.archive.collection_members:
                for collection in collections:
                    self._load_members(client, uid, collection)

            localizer = ImageLocalizer(
                client,
                enabled=target.archive.download_images,
                referer=f"https://space.bilibili.com/{uid}/",
            )
            avatar_url = normalize_url(str(user_info.get("face") or ""))
            banner_url = extract_profile_banner_url(user_info)
            img_map = localizer.localize(
                [u for u in (avatar_url, banner_url) if u],
                profile_dir / "assets",
                rel_prefix="assets",
            )
            avatar_rel = img_map.get(avatar_url)
            banner_rel = img_map.get(banner_url)
            fetched_at = _utc_now_iso()
            avatar_relpath = f"profile/{avatar_rel}" if avatar_rel else None
            banner_relpath = f"profile/{banner_rel}" if banner_rel else None

            profile = {
                "uid": uid,
                "fetched_at": fetched_at,
                "user_info": user_info,
                "relation_stat": relation_stat,
                "upstat": upstat,
                "collections": collections,
                "avatar_relpath": avatar_relpath,
                "banner_relpath": banner_relpath,
            }
            _write_json(profile_dir / "profile.json", profile)
            _write_json(profile_dir / "collections.json", collections)
            _write_text(
                profile_dir / "profile.md",
                render_profile_markdown(
                    uid=uid,
                    user_info=user_info,
                    relation_stat=relation_stat,
                    upstat=upstat,
                    collections=collections,
                    avatar_rel=avatar_rel,
                    banner_rel=banner_rel,
                    fetched_at=fetched_at,
                ),
            )
            self._try_index(
                target,
                "profile",
                str(uid),
                lambda db: db.upsert_profile(
                    target_id=target.id,
                    platform=target.platform.value,
                    uid=uid,
                    user_info=user_info,
                    relation_stat=relation_stat,
                    upstat=upstat,
                    collections=collections,
                    avatar_relpath=avatar_relpath,
                    banner_relpath=banner_relpath,
                    fetched_at=fetched_at,
                ),
            )
            stats.saved = 1
            if any(url not in img_map for url in localizer.missing):
                stats.failed = 1
                stats.errors.append("主页图片下载不完整，下次同步主页时重试")
        except (BilibiliRiskControlError, BilibiliAuthError) as exc:
            self._emit("ext_module_done", target=target, module="profile", stats=stats)
            raise _ModuleInterrupted("profile", stats, exc) from exc
        except Exception as exc:
            stats.failed = 1
            stats.errors.append(str(exc))

        self._emit("ext_module_done", target=target, module="profile", stats=stats)
        return stats

    # ------------------------------------------------------------------
    # Dynamics
    # ------------------------------------------------------------------

    @staticmethod
    def _is_pinned_dynamic(item: dict[str, Any]) -> bool:
        tag = ((item.get("modules") or {}).get("module_tag") or {}).get("text")
        return str(tag or "").strip() == "置顶"

    def _save_single_dynamic(
        self,
        target: ResolvedTarget,
        client: BilibiliWebClient,
        item: dict[str, Any],
        existing: Path | None = None,
    ) -> tuple[Path, int]:
        dyn_id = str(item.get("id_str") or "")
        author = (item.get("modules") or {}).get("module_author") or {}
        date_str = format_unix_date(author.get("pub_ts"))
        folder = existing or target.download_dir / "dynamics" / f"{date_str} - {dyn_id}"

        source = folder / "dynamic.json"
        if existing is None and source.is_file():
            self._fill_post(target, client, source, f"https://t.bilibili.com/{dyn_id}", False, dyn_id)
            return source, 0

        img_urls = extract_dynamic_image_urls(item)
        localizer = ImageLocalizer(
            client,
            enabled=bool(existing or target.archive.download_images),
            referer=f"https://t.bilibili.com/{dyn_id}",
        )
        image_map = localizer.localize(
            img_urls, folder / "images", rel_prefix="images",
            dry_run=bool(existing and not target.archive.download_images),
        )

        md_text = render_dynamic_markdown(item, image_map)
        if existing and (
            not md_text.partition("\n---\n")[2].strip()
            or ((item["modules"].get("module_dynamic") or {}).get("major") or {}).get("none")
        ):
            raise ValueError("动态正文为空，保留原文件")
        if existing:
            _refresh_files({source.with_suffix(".md"): md_text, source: json.dumps(item, ensure_ascii=False, indent=2) + "\n"})
        else:
            md_text = _write_post(source, item, md_text)
        folder_rel = _rel_posix(folder, target.download_dir)
        images_rel = [f"{folder_rel}/{rel}" for rel in image_map.values()]
        self._try_index(
            target,
            "dynamic",
            dyn_id,
            lambda db: db.upsert_dynamic(
                target_id=target.id,
                item=item,
                markdown_content=md_text,
                images_relpaths=images_rel,
                folder_relpath=folder_rel,
            ),
        )
        return source, sum(url not in image_map for url in localizer.missing) if target.archive.download_images else 0

    def sync_dynamics(
        self,
        target: ResolvedTarget,
        client: BilibiliWebClient,
        uid: int,
        *,
        limit_override: int | None = None,
        full: bool = False,
        dry_run: bool = False,
        refresh_existing: bool = False,
    ) -> ExtendedModuleStats:
        return self._sync_feed("dynamics", target, client, uid, limit_override, full, dry_run, refresh_existing)

    # ------------------------------------------------------------------
    # Articles (Opus + legacy cv HTML)
    # ------------------------------------------------------------------

    def _save_single_article(
        self,
        target: ResolvedTarget,
        client: BilibiliWebClient,
        meta: dict[str, Any],
        existing: Path | None = None,
    ) -> tuple[Path, int]:
        cv_id = str(meta.get("id") or "")
        title = str(meta.get("title") or f"cv{cv_id}")
        date_str = format_unix_date(meta.get("publish_time"))
        safe_title = sanitize_filename(title, max_len=70, fallback=f"cv{cv_id}")
        folder = existing or target.download_dir / "articles" / f"{date_str} - {safe_title} [cv{cv_id}]"

        source = folder / "article.json"
        if existing is None and source.is_file():
            self._fill_post(target, client, source, f"https://www.bilibili.com/read/cv{cv_id}", False, f"cv{cv_id}")
            return source, 0

        view_data: dict[str, Any] | None = None
        opus_detail: dict[str, Any] | None = None
        html_text: str | None = None
        opus_id = str(meta.get("dyn_id_str") or meta.get("opus_id") or "").strip()

        # Primary path: official JSON API /x/article/view (returns full Opus paragraphs or raw HTML content)
        if cv_id and hasattr(client, "get_article_view"):
            try:
                view_data = client.get_article_view(cv_id)
                if isinstance(view_data, dict):
                    opus_id = opus_id or str(view_data.get("dyn_id_str") or "").strip()
                    if isinstance(view_data.get("opus"), dict):
                        opus_detail = view_data["opus"]
                    raw_content = view_data.get("content")
                    if isinstance(raw_content, str) and raw_content.strip():
                        html_text = raw_content
            except (BilibiliRiskControlError, BilibiliAuthError):
                raise
            except BilibiliApiError:
                view_data = None

        if opus_detail is None and opus_id:
            try:
                opus_detail = client.get_opus_detail(opus_id)
            except (BilibiliRiskControlError, BilibiliAuthError):
                raise
            except BilibiliApiError:
                opus_detail = None

        if opus_detail is None and html_text is None and cv_id:
            try:
                fetched_html = client.get_article_html(cv_id)
                if "risk-captcha" not in fetched_html and "v_voucher" not in fetched_html:
                    html_text = fetched_html
            except (BilibiliRiskControlError, BilibiliAuthError):
                raise
            except BilibiliApiError:
                html_text = None

        img_urls = _article_images(meta, opus_detail, html_text)
        localizer = ImageLocalizer(
            client,
            enabled=bool(existing or target.archive.download_images),
            referer=f"https://www.bilibili.com/read/cv{cv_id}",
        )
        image_map = localizer.localize(
            img_urls, folder / "images", rel_prefix="images",
            dry_run=bool(existing and not target.archive.download_images),
        )

        payload = {
            "cv_id": cv_id,
            "opus_id": opus_id or None,
            "fetched_at": _utc_now_iso(),
            "meta": meta,
            "view": view_data,
            "opus_detail": opus_detail,
            "html_text": html_text,
        }
        md_text = render_article_markdown(
            meta=meta,
            opus_detail=opus_detail,
            html_text=html_text,
            image_map=image_map,
        )
        if existing and not (
            (opus_detail and render_opus_body_markdown(opus_detail, image_map))
            or (html_text and render_legacy_html_markdown(html_text, image_map))
        ):
            raise ValueError("专栏正文不可用，保留原文件")
        if existing:
            _refresh_files({source.with_suffix(".md"): md_text, source: json.dumps(payload, ensure_ascii=False, indent=2) + "\n"})
        else:
            md_text = _write_post(source, payload, md_text)
        folder_rel = _rel_posix(folder, target.download_dir)
        images_rel = [f"{folder_rel}/{rel}" for rel in image_map.values()]
        self._try_index(
            target,
            "article",
            f"cv{cv_id}",
            lambda db: db.upsert_article(
                target_id=target.id,
                payload=payload,
                markdown_content=md_text,
                images_relpaths=images_rel,
                folder_relpath=folder_rel,
            ),
        )
        return source, sum(url not in image_map for url in localizer.missing) if target.archive.download_images else 0

    def sync_articles(
        self,
        target: ResolvedTarget,
        client: BilibiliWebClient,
        uid: int,
        *,
        limit_override: int | None = None,
        full: bool = False,
        dry_run: bool = False,
        refresh_existing: bool = False,
    ) -> ExtendedModuleStats:
        return self._sync_feed("articles", target, client, uid, limit_override, full, dry_run, refresh_existing)

    @staticmethod
    def _feed_items(client: BilibiliWebClient, uid: int, dynamic: bool) -> Iterator[dict[str, Any]]:
        offset, pn, ps = "", 1, 30
        while True:
            if dynamic:
                page = client.get_dynamics_page(uid, offset=offset)
                raw = page.get("items")
            else:
                page = client.get_articles_page(uid, pn=pn, ps=ps)
                raw = page.get("articles")
            items = [item for item in raw or () if isinstance(item, dict)]
            if not items:
                break
            yield from items
            if dynamic:
                next_offset = str(page.get("offset") or "")
                if not page.get("has_more") or not next_offset or next_offset == offset:
                    break
                offset = next_offset
            else:
                total = int(page.get("count") or 0)
                if len(items) < ps or (total > 0 and pn * ps >= total):
                    break
                pn += 1

    def _fill_post(
        self, target: ResolvedTarget, client: BilibiliWebClient, source: Path, url: str, dry_run: bool, key: str,
    ) -> bool:
        payload = json.loads(source.read_text(encoding="utf-8"))
        dynamic = source.stem == "dynamic"
        if dynamic:
            actual = str(payload.get("id_str") or "")
        else:
            actual = "cv" + str(payload.get("cv_id") or (payload.get("meta") or {}).get("id") or "")
        if actual != key:
            raise ValueError(f"本地归档 ID 与任务 {key} 不一致")
        view = payload.get("view") if isinstance(payload.get("view"), dict) else {}
        opus = payload.get("opus_detail") or view.get("opus")
        html = article_html(payload)
        urls = extract_dynamic_image_urls(payload) if dynamic else _article_images(
            payload["meta"], opus, html,
        )
        folder = source.parent
        localizer = ImageLocalizer(client, enabled=target.archive.download_images, referer=url)
        mapping = localizer.localize(urls, folder / "images", dry_run=dry_run)
        md = source.with_suffix(".md")
        text = md.read_bytes().decode("utf-8") if md.is_file() else None
        if text is None:
            if dynamic:
                updated = render_dynamic_markdown(payload, mapping)
            else:
                updated = render_article_markdown(
                    meta=payload["meta"], opus_detail=opus, html_text=html,
                    image_map=mapping,
                )
        else:
            updated = re.sub(
                r"(!\[[^\]\n]*\]\()([^\n)]+)\)",
                lambda m: m[1] + mapping.get(m[2], m[2]) + ")", text,
            )
        if dry_run or (not localizer.missing and updated == text):
            return bool(localizer.missing or updated != text)
        if updated != text:
            temp = md.with_suffix(".md.tmp")
            temp.write_bytes(updated.encode("utf-8"))
            temp.replace(md)
        rel = _rel_posix(folder, target.download_dir)
        fields = dict(target_id=target.id, markdown_content=updated, folder_relpath=rel,
                      images_relpaths=[f"{rel}/{path}" for path in mapping.values()])
        if dynamic:
            self._try_index(target, "dynamic", payload["id_str"],
                            lambda db: db.upsert_dynamic(item=payload, **fields))
        else:
            self._try_index(target, "article", key,
                            lambda db: db.upsert_article(payload=payload, **fields))
        failed = [u for u in localizer.missing if u not in mapping]
        if failed:
            raise _IncompleteImages(source, len(failed))
        return True

    def _save_post(
        self, target: ResolvedTarget, client: BilibiliWebClient, module: str, key: str, item: dict[str, Any],
    ) -> Path:
        dynamic = module == "dynamics"
        item_id = str(item.get("id_str" if dynamic else "id") or "")
        if not item_id.strip() or (item_id if dynamic else f"cv{item_id}") != key:
            raise ValueError(f"{module} 返回的 ID 与任务 {key} 不一致")
        save = self._save_single_dynamic if dynamic else self._save_single_article
        source, missing = save(target, client, item)
        self.state.append_namespace_archive(target.id, module, key)
        if missing:
            raise _IncompleteImages(source, missing)
        return source

    def _sync_feed(
        self, module: str, target: ResolvedTarget, client: BilibiliWebClient, uid: int,
        limit: int | None, full: bool, dry_run: bool, refresh_existing: bool,
    ) -> ExtendedModuleStats:
        stats = ExtendedModuleStats()
        self._emit("ext_module_start", target=target, module=module)
        archived = self.state.read_namespace_archive(target.id, module)
        dynamic = module == "dynamics"
        kind = "dynamic" if dynamic else "article"
        scan_limit = target.archive.dynamics_limit if dynamic else target.archive.articles_limit
        sources = {}
        seen = set()
        if full or refresh_existing:
            for path in (target.download_dir / module).glob(f"*/{kind}.json"):
                if refresh_existing and not _refreshable(target, path):
                    continue
                folder = path.parent.name
                key = folder.rsplit(" - ", 1)[-1] if dynamic else folder.rsplit("[", 1)[-1].rstrip("]")
                if not path.is_file():
                    continue
                # Historical titles and user-renamed directories can differ from today's layout.
                try:
                    obj = json.loads(path.read_text(encoding="utf-8"))
                    identity = None
                    if isinstance(obj, dict):
                        identity = obj.get("id_str" if dynamic else "cv_id")
                        if not dynamic and not identity and isinstance(obj.get("meta"), dict):
                            identity = obj["meta"].get("id")
                        if identity:
                            key = str(identity) if dynamic else f"cv{identity}"
                    if refresh_existing and not identity:
                        continue
                except (OSError, ValueError):
                    if refresh_existing:
                        continue
                    pass  # Never replace an unreadable original based on a failed read.
                sources[key] = path
        consecutive = pending = 0
        try:
            for item in self._feed_items(client, uid, dynamic):
                item_id = str(item.get("id_str" if dynamic else "id") or "")
                if not item_id:
                    continue
                if not full and scan_limit is not None and stats.discovered >= scan_limit:
                    break
                if limit is not None and (pending if dry_run else stats.saved) >= limit:
                    break

                stats.discovered += 1
                key = item_id if dynamic else f"cv{item_id}"
                if refresh_existing:
                    if key in seen:
                        continue
                    seen.add(key)
                source = sources.get(key)
                if refresh_existing:
                    skip = key in archived and not source
                else:
                    skip = (not full and key in archived) or (
                        source and not target.archive.download_images and source.with_suffix(".md").is_file()
                    )
                if skip:
                    stats.already_archived += 1
                    if not dynamic or not self._is_pinned_dynamic(item):
                        consecutive += 1
                    if not full and not refresh_existing and consecutive >= 2:
                        break
                    continue

                consecutive = 0
                url = f"https://t.bilibili.com/{key}" if dynamic else f"https://www.bilibili.com/read/{key}"
                try:
                    if source and refresh_existing:
                        if not dry_run:
                            save = self._save_single_dynamic if dynamic else self._save_single_article
                            _, missing = save(target, client, item, existing=source.parent)
                            if missing:
                                raise _IncompleteImages(source, missing)
                    elif source:
                        if not self._fill_post(target, client, source, url, dry_run, key):
                            stats.already_archived += 1
                            continue
                    elif not dry_run:
                        sources[key] = self._save_post(target, client, module, key, item)
                        archived.add(key)
                    pending += 1
                    if dry_run:
                        continue
                    if not (source and refresh_existing):
                        self.state.remove_failure(target.id, url, item_type=kind)
                    stats.saved += 1
                except (BilibiliRiskControlError, BilibiliAuthError):
                    raise
                except Exception as exc:
                    stats.failed += 1
                    stats.errors.append(f"{kind} {key}: {exc}")
                    if dry_run or (source and refresh_existing):
                        continue
                    extra = {"dynamic_id": key} if dynamic else {"cv_id": item_id, "meta": item}
                    if isinstance(exc, _IncompleteImages):
                        source = sources[key] = exc.source
                        archived.add(key)
                    if source:
                        extra["image_source"] = _rel_posix(source, target.download_dir)
                    self.state.record_failure(
                        target_id=target.id, platform=target.platform.value, url=url, video_id=key,
                        title=f"动态 {key}" if dynamic else str(item.get("title") or key),
                        error=str(exc), item_type=kind,
                        extra=extra,
                    )
        except (BilibiliRiskControlError, BilibiliAuthError) as exc:
            self._emit("ext_module_done", target=target, module=module, stats=stats)
            raise _ModuleInterrupted(module, stats, exc) from exc
        self._emit("ext_module_done", target=target, module=module, stats=stats)
        return stats

    # ------------------------------------------------------------------
    # Public Favorites (Metadata list ONLY)
    # ------------------------------------------------------------------

    def sync_favorites(
        self,
        target: ResolvedTarget,
        client: BilibiliWebClient,
        uid: int,
        *,
        full: bool = False,
        dry_run: bool = False,
    ) -> ExtendedModuleStats:
        stats = ExtendedModuleStats()
        self._emit("ext_module_start", target=target, module="favorites")

        try:
            data = client.get_created_favorites(uid)
        except (BilibiliRiskControlError, BilibiliAuthError) as exc:
            self._emit("ext_module_done", target=target, module="favorites", stats=stats)
            raise _ModuleInterrupted("favorites", stats, exc) from exc
        folders = [f for f in (data.get("list") or []) if isinstance(f, dict)]
        stats.discovered = len(folders)

        if dry_run or not folders:
            self._emit("ext_module_done", target=target, module="favorites", stats=stats)
            return stats

        fav_dir = target.download_dir / "favorites"
        archived_favs = self.state.read_namespace_archive_meta(target.id, "favorites")
        index_entries: list[dict[str, Any]] = []

        for folder in folders:
            media_id = folder.get("id")
            if not media_id:
                continue
            title = str(folder.get("title") or f"fav_{media_id}")
            safe_title = sanitize_filename(title, max_len=60, fallback=f"fav_{media_id}")
            base_name = f"fav_{media_id}_{safe_title}"
            json_path = fav_dir / f"{base_name}.json"
            md_path = fav_dir / f"{base_name}.md"
            fav_key = f"fav:{media_id}"
            fp = _favorite_fingerprint(folder, title)

            folder_copy = dict(folder)
            folder_copy["_md_filename"] = f"{base_name}.md"

            if (
                not full
                and archived_favs.get(fav_key) == fp
                and json_path.exists()
                and md_path.exists()
            ):
                stats.already_archived += 1
                index_entries.append(folder_copy)
                continue

            medias: list[dict[str, Any]] = []
            pn = 1
            ps = 20
            try:
                while True:
                    page = client.get_favorite_resources_page(int(media_id), pn=pn, ps=ps)
                    batch = [m for m in (page.get("medias") or []) if isinstance(m, dict)]
                    medias.extend(batch)
                    if not page.get("has_more") or not batch:
                        break
                    pn += 1

                _write_json(
                    json_path,
                    {
                        "fetched_at": _utc_now_iso(),
                        "folder": folder,
                        "medias": medias,
                    },
                )
                _write_text(
                    md_path,
                    render_favorite_folder_markdown(folder, medias),
                )
                self._try_index(
                    target,
                    "favorite",
                    str(media_id),
                    lambda db: db.upsert_favorite_folder(
                        target_id=target.id,
                        folder=folder,
                        medias=medias,
                    ),
                )
                self.state.append_namespace_archive(
                    target.id,
                    "favorites",
                    fav_key,
                    meta=fp,
                    update_meta=True,
                )
                index_entries.append(folder_copy)
                stats.saved += 1
            except (BilibiliRiskControlError, BilibiliAuthError) as exc:
                self._emit("ext_module_done", target=target, module="favorites", stats=stats)
                raise _ModuleInterrupted("favorites", stats, exc) from exc
            except Exception as exc:
                stats.failed += 1
                stats.errors.append(f"favorite {media_id}: {exc}")

        if index_entries and (stats.saved > 0 or not (fav_dir / "index.md").exists()):
            _write_text(fav_dir / "index.md", render_favorites_index_markdown(uid, index_entries))

        self._emit("ext_module_done", target=target, module="favorites", stats=stats)
        return stats

    # ------------------------------------------------------------------
    # Curated Comments (Pinned + UP Replies + Top N)
    # ------------------------------------------------------------------

    def _enrich_sub_replies(
        self,
        client: BilibiliWebClient,
        *,
        oid: str,
        rtype: int,
        reply: dict[str, Any],
        max_sub: int,
    ) -> dict[str, Any]:
        """Fetch full sub-replies (up to `max_sub`) for a pinned or UP-replied root comment."""
        rcount = int(reply.get("rcount") or 0)
        existing = reply.get("replies") or []
        if len(existing) > max_sub:
            return {**reply, "replies": existing[:max_sub]}
        if max_sub <= 0:
            return reply
        if rcount <= len(existing):
            return reply

        rpid = reply.get("rpid") or reply.get("rpid_str")
        if not rpid:
            return reply

        collected: list[dict[str, Any]] = []
        pn = 1
        ps = 20
        try:
            while len(collected) < max_sub:
                page = client.get_sub_replies_page(
                    oid=oid,
                    rtype=rtype,
                    root_rpid=rpid,
                    pn=pn,
                    ps=ps,
                )
                batch = [s for s in (page.get("replies") or []) if isinstance(s, dict)]
                if not batch:
                    break
                collected.extend(batch)
                if len(batch) < ps:
                    break
                pn += 1
        except (BilibiliRiskControlError, BilibiliAuthError):
            raise
        except BilibiliApiError:
            return reply

        if collected:
            updated = dict(reply)
            updated["replies"] = collected[:max_sub]
            return updated
        return reply

    def fetch_curated_comments(
        self,
        client: BilibiliWebClient,
        *,
        oid: str,
        rtype: int,
        up_uid: int,
        top_n: int = 50,
        include_pinned: bool = True,
        include_up_replies: bool = True,
        max_sub_replies_per_root: int = 20,
    ) -> dict[str, Any]:
        """Fetch Pinned + UP-replied + Top N hot comments for one carrier."""
        pinned: list[dict[str, Any]] = []
        pinned_ids: set[str] = set()
        top_collected: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        total_count: int | None = None

        next_offset = ""
        # Cap pages conservatively to stay risk-control safe (each hot page ~20 items)
        max_pages = max(1, (top_n // 15) + 2) if top_n > 0 else 1

        for page_idx in range(max_pages):
            page = client.get_replies_main_page(
                oid=oid,
                rtype=rtype,
                next_offset=next_offset,
                mode=3,
            )
            cursor = page.get("cursor") or {}
            if total_count is None and cursor.get("all_count") is not None:
                total_count = int(cursor["all_count"])

            if page_idx == 0 and include_pinned:
                top_obj = page.get("top") or {}
                candidates: list[dict[str, Any]] = []
                if isinstance(top_obj, dict) and isinstance(top_obj.get("upper"), dict):
                    candidates.append(top_obj["upper"])
                for tr in page.get("top_replies") or []:
                    if isinstance(tr, dict):
                        candidates.append(tr)
                for c in candidates:
                    rpid = str(c.get("rpid_str") or c.get("rpid") or "")
                    if rpid and rpid not in pinned_ids:
                        pinned_ids.add(rpid)
                        seen_ids.add(rpid)
                        pinned.append(c)

            replies = [r for r in (page.get("replies") or []) if isinstance(r, dict)]
            for r in replies:
                rpid = str(r.get("rpid_str") or r.get("rpid") or "")
                if not rpid or rpid in seen_ids:
                    continue
                seen_ids.add(rpid)
                top_collected.append(r)
                if len(top_collected) >= top_n:
                    break

            if len(top_collected) >= top_n:
                break
            if cursor.get("is_end"):
                break
            pag_reply = cursor.get("pagination_reply") or {}
            new_offset = str(pag_reply.get("next_offset") or "")
            if not new_offset or new_offset == next_offset:
                break
            next_offset = new_offset

        # Enrich pinned comments and UP-replied comments with sub-replies
        enriched_pinned = [
            self._enrich_sub_replies(
                client,
                oid=oid,
                rtype=rtype,
                reply=r,
                max_sub=max_sub_replies_per_root,
            )
            for r in pinned
        ]

        up_replied: list[dict[str, Any]] = []
        enriched_top: list[dict[str, Any]] = []
        for r in top_collected[:top_n]:
            if include_up_replies and reply_involves_up(r, up_uid):
                enriched = self._enrich_sub_replies(
                    client,
                    oid=oid,
                    rtype=rtype,
                    reply=r,
                    max_sub=max_sub_replies_per_root,
                )
                up_replied.append(enriched)
                enriched_top.append(enriched)
            else:
                if len(r.get("replies") or []) > max_sub_replies_per_root:
                    r = {**r, "replies": r["replies"][:max_sub_replies_per_root]}
                enriched_top.append(r)

        return {
            "oid": str(oid),
            "type": rtype,
            "fetched_at": _utc_now_iso(),
            "total_count": total_count,
            "strategy": {
                "top_n": top_n,
                "include_pinned": include_pinned,
                "include_up_replies": include_up_replies,
                "max_sub_replies_per_root": max_sub_replies_per_root,
            },
            "pinned": enriched_pinned,
            "up_replied": up_replied,
            "top": enriched_top,
        }

    @staticmethod
    def _video_items(client: BilibiliWebClient, uid: int) -> Iterator[dict[str, Any]]:
        pn, ps = 1, 30
        while True:
            data = client.get_videos_page(uid, pn=pn, ps=ps)
            items = (data.get("list") or {}).get("vlist") or []
            yield from (item for item in items if isinstance(item, dict))
            total = int((data.get("page") or {}).get("count") or 0)
            if len(items) < ps or (total and pn * ps >= total):
                break
            pn += 1

    @staticmethod
    def _comment_carrier(
        root: Path, kind: str, item: dict[str, Any], path: Path | None = None,
    ) -> _CommentCarrier | None:
        if kind == "videos":
            bvid = str(item.get("bvid") or item.get("id") or item.get("display_id") or "")
            bvid = base_bvid(bvid)
            oid = str(item.get("aid") or bv_to_av(bvid) or "")
            rtype = 1
            key = f"video:{oid}"
            title = str(item.get("title") or bvid or f"av{oid}")
            url = str(item.get("webpage_url") or f"https://www.bilibili.com/video/{bvid or 'av' + oid}")
            published = (
                _parse_unix_datetime(item.get("created") or item.get("timestamp"))
                or _parse_unix_datetime(item.get("release_timestamp"))
                or _parse_upload_date(item.get("upload_date"))
            )
        elif kind == "music":
            oid = str(item.get("id") or "")
            if not re.fullmatch(r"[1-9][0-9]*", oid):
                return None
            rtype = 14
            key = f"dynamic:14:{oid}"  # Share progress with an existing music dynamic.
            title = str(item.get("title") or f"au{oid}")
            url = f"https://www.bilibili.com/audio/au{oid}"
            published = _parse_unix_datetime(item.get("passtime"))
        elif kind == "articles":
            meta = item.get("meta") or item
            oid = str(item.get("cv_id") or meta.get("id") or "")
            rtype = 12
            key = f"article:{oid}"
            title = str(meta.get("title") or f"专栏 cv{oid}")
            url = f"https://www.bilibili.com/read/cv{oid}"
            published = _parse_unix_datetime(meta.get("publish_time"))
        else:
            dyn_id = str(item.get("id_str") or "")
            basic = item.get("basic") or {}
            oid = str(basic.get("comment_id_str") or dyn_id)
            rtype = int(basic.get("comment_type") or 17)
            key = f"dynamic:{rtype}:{oid}"
            title = f"动态 {dyn_id}"
            url = f"https://t.bilibili.com/{dyn_id}"
            author = (item.get("modules") or {}).get("module_author") or {}
            published = _parse_unix_datetime(author.get("pub_ts"))
        if not re.fullmatch(r"[A-Za-z0-9_-]+", oid) or oid == "0":
            return None
        standalone = root / "comments" / f"{rtype}-{oid}.json"
        if path is None or (not path.exists() and (standalone.exists() or standalone.with_suffix(".md").exists())):
            path = standalone
        return _CommentCarrier(kind, oid, rtype, title, path, path.with_suffix(".md"), key, url, published)

    def _discover_comment_carriers(
        self, target: ResolvedTarget, client: BilibiliWebClient, uid: int, full: bool,
        synced_feeds: set[str], stats: ExtendedModuleStats,
    ) -> Iterator[_CommentCarrier]:
        from .music import music_items

        root = target.download_dir
        enabled = set(target.archive.comments.targets)
        seen: set[tuple[int, str]] = set()
        music_sidecars: dict[str, Path] = {}
        for kind in ("videos", "articles", "dynamics", "music"):
            if kind not in enabled and not (kind == "dynamics" and "music" in enabled):
                continue
            if kind == "videos":
                files = [p for folder in (root, root / "videos")
                         for p in sorted(folder.glob("*.info.json"), reverse=True)]
            elif kind == "music":
                files = sorted((root / "audio").glob("au*/au*.json"))
            else:
                files = sorted((root / kind).glob(f"*/{kind[:-1]}.json"), reverse=True)
            if kind == "videos":
                # Keep the existing sidecar even when a different part sorts first.
                files.sort(key=lambda p: not p.with_name(p.name.removesuffix(".info.json") + ".comments.json").is_file())
            for file in files:
                try:
                    item = json.loads(file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(item, dict):
                    continue
                name = file.name.removesuffix(".info.json") + ".comments.json" if kind == "videos" else "comments.json"
                if kind == "music":
                    if file.stem != file.parent.name or file.stem != f"au{item.get('id')}" or str(item.get("uid")) != str(uid):
                        continue
                    carrier = self._comment_carrier(root, kind, item, music_sidecars.get(str(item["id"])))
                else:
                    carrier = self._comment_carrier(root, kind, item, file.with_name(name))
                    if kind not in enabled:
                        if carrier and carrier.rtype == 14 and carrier.json_path.is_file():
                            music_sidecars[carrier.oid] = carrier.json_path
                        continue
                if carrier and (carrier.rtype, carrier.oid) not in seen:
                    seen.add((carrier.rtype, carrier.oid))
                    yield carrier

        # Already synced feeds have just written the same items locally.
        sources = {
            "music": (music_items(client, uid), None),
            "videos": (self._video_items(client, uid), target.filters.recent_limit),
            "articles": (self._feed_items(client, uid, False), target.archive.articles_limit),
            "dynamics": (self._feed_items(client, uid, True), target.archive.dynamics_limit),
        }
        for kind, (items, limit) in sources.items():
            if kind not in enabled or kind in synced_feeds:
                continue
            try:
                for item in islice(items, None if full else limit):
                    path = music_sidecars.get(str(item["id"])) if kind == "music" else None
                    carrier = self._comment_carrier(root, kind, item, path)
                    if carrier and (carrier.rtype, carrier.oid) not in seen:
                        seen.add((carrier.rtype, carrier.oid))
                        yield carrier
            except (BilibiliRiskControlError, BilibiliAuthError):
                raise
            except (BilibiliApiError, OSError, ValueError) as exc:
                stats.failed += 1
                stats.errors.append(f"评论列表 {kind}: {exc}")

    def _should_refresh_archived_comment(
        self,
        carrier: _CommentCarrier,
        *,
        last_fetched_meta: str,
        refresh_recent_days: int,
        now: datetime,
    ) -> bool:
        if refresh_recent_days <= 0 or carrier.published_at is None:
            return False
        if (now - carrier.published_at) > timedelta(days=refresh_recent_days):
            return False
        last_fetched = _parse_iso_datetime(last_fetched_meta)
        if last_fetched is not None and (now - last_fetched) < _COMMENT_REFRESH_MIN_INTERVAL:
            return False
        return True

    def _save_comments(
        self, target: ResolvedTarget, client: BilibiliWebClient, uid: int, carrier: _CommentCarrier,
    ) -> str | None:
        """Return the saved timestamp, or None for a confirmed closed section."""
        ccfg = target.archive.comments
        try:
            bundle = self.fetch_curated_comments(
                client,
                oid=carrier.oid,
                rtype=carrier.rtype,
                up_uid=uid,
                top_n=ccfg.top_n,
                include_pinned=ccfg.include_pinned,
                include_up_replies=ccfg.include_up_replies,
                max_sub_replies_per_root=ccfg.max_sub_replies_per_root,
            )
        except (BilibiliRiskControlError, BilibiliAuthError):
            raise
        except BilibiliApiError as exc:
            if exc.code not in {12061, 12002}:
                raise
            # No empty snapshots or success markers. A future sync may see it reopen.
            self.state.remove_failure(target.id, carrier.source_url, item_type="comment")
            self._emit("comment_closed", target=target, key=carrier.archive_key, code=exc.code)
            return None
        kind = carrier.kind.removesuffix("s")
        if kind not in {"video", "dynamic", "article", "music"}:
            kind = {1: "video", 12: "article"}.get(carrier.rtype, "dynamic")
        bundle.update(carrier_kind=kind, carrier_title=carrier.title, source_url=carrier.source_url, up_uid=uid)
        preserve_md = not carrier.json_path.exists() and carrier.md_path.is_file()
        _write_json(carrier.json_path, bundle)
        if not preserve_md:
            _write_text(
                carrier.md_path,
                render_comments_markdown(
                    title=carrier.title,
                    oid=carrier.oid,
                    rtype=carrier.rtype,
                    bundle=bundle,
                    up_uid=uid,
                ),
            )
        self._try_index(
            target,
            "comment",
            carrier.archive_key or f"{kind}:{carrier.rtype}:{carrier.oid}",
            lambda db: db.upsert_comments(
                target_id=target.id,
                local_path=_rel_posix(carrier.json_path, target.download_dir),
                carrier_kind=kind,
                oid=carrier.oid,
                rtype=carrier.rtype,
                carrier_title=carrier.title,
                source_url=carrier.source_url,
                bundle=bundle,
                up_uid=uid,
            ),
        )
        fetched_iso = _utc_now_iso()
        if carrier.archive_key:
            self.state.append_namespace_archive(
                target.id, "comments", carrier.archive_key, meta=fetched_iso, update_meta=True,
            )
        self.state.remove_failure(target.id, carrier.source_url, item_type="comment")
        return fetched_iso

    def sync_comments(
        self,
        target: ResolvedTarget,
        client: BilibiliWebClient,
        uid: int,
        *,
        limit_override: int | None = None,
        full: bool = False,
        dry_run: bool = False,
        refresh: bool = False,
        synced_feeds: set[str] | None = None,
    ) -> ExtendedModuleStats:
        stats = ExtendedModuleStats()
        self._emit("ext_module_start", target=target, module="comments")
        ccfg = target.archive.comments
        if ccfg.strategy == "off":
            self._emit("ext_module_done", target=target, module="comments", stats=stats)
            return stats

        carriers = self._discover_comment_carriers(target, client, uid, full, synced_feeds or set(), stats)
        archived_meta = self.state.read_namespace_archive_meta(target.id, "comments")
        # Always respect explicit `--limit N` (even with `--full`) so comment backfill can run in batches.
        effective_limit = limit_override
        now = _utc_now()
        pending_seen = 0

        while effective_limit is None or (pending_seen if dry_run else stats.saved) < effective_limit:
            try:
                carrier = next(carriers, None)
            except (BilibiliRiskControlError, BilibiliAuthError) as exc:
                self._emit("ext_module_done", target=target, module="comments", stats=stats)
                raise _ModuleInterrupted("comments", stats, exc) from exc
            if carrier is None:
                break
            stats.discovered += 1
            restore_md = full and not refresh and carrier.json_path.is_file() and not carrier.md_path.exists()
            missing = full and (restore_md or not carrier.json_path.is_file())
            if not refresh and not missing and carrier.archive_key in archived_meta:
                if not self._should_refresh_archived_comment(
                    carrier,
                    last_fetched_meta=archived_meta.get(carrier.archive_key, ""),
                    refresh_recent_days=ccfg.refresh_recent_days,
                    now=now,
                ):
                    stats.already_archived += 1
                    continue

            pending_seen += 1
            if dry_run:
                continue

            try:
                if restore_md:
                    bundle = json.loads(carrier.json_path.read_text(encoding="utf-8"))
                    _write_text(carrier.md_path, render_comments_markdown(
                        title=bundle.get("carrier_title") or carrier.title, oid=carrier.oid,
                        rtype=carrier.rtype, bundle=bundle, up_uid=bundle.get("up_uid") or uid,
                    ))
                else:
                    fetched = self._save_comments(target, client, uid, carrier)
                    if fetched is None:
                        stats.closed += 1
                        continue
                    archived_meta[carrier.archive_key] = fetched
                stats.saved += 1
            except (BilibiliRiskControlError, BilibiliAuthError) as exc:
                self._emit("ext_module_done", target=target, module="comments", stats=stats)
                raise _ModuleInterrupted("comments", stats, exc) from exc
            except Exception as exc:
                stats.failed += 1
                stats.errors.append(f"comment {carrier.archive_key}: {exc}")
                if restore_md:
                    continue  # A local rendering error must never queue a remote overwrite.
                self.state.record_failure(
                    target_id=target.id,
                    platform=target.platform.value,
                    url=carrier.source_url,
                    video_id=carrier.archive_key,
                    title=f"评论: {carrier.title}",
                    error=str(exc),
                    item_type="comment",
                    extra={
                        "carrier_kind": carrier.kind,
                        "oid": carrier.oid,
                        "rtype": carrier.rtype,
                        "title": carrier.title,
                        "json_path": _rel_posix(carrier.json_path, target.download_dir),
                        "md_path": _rel_posix(carrier.md_path, target.download_dir),
                        "archive_key": carrier.archive_key,
                    },
                )

        self._emit("ext_module_done", target=target, module="comments", stats=stats)
        return stats

    # ------------------------------------------------------------------
    # Coordinator
    # ------------------------------------------------------------------

    def refresh_video_metadata(
        self, target: ResolvedTarget, client: BilibiliWebClient, uid: int, *,
        limit_override: int | None, dry_run: bool,
    ) -> ExtendedModuleStats:
        from ..db import index_video_info_file

        stats = ExtendedModuleStats()
        module = "video_metadata"
        self._emit("ext_module_start", target=target, module=module)
        paths: dict[str, list[Path]] = {}
        for path in target.download_dir.rglob("*.info.json"):
            if not _refreshable(target, path):
                continue
            try:
                info = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(info, dict) and not is_playlist(info) and info.get("id"):
                paths.setdefault(re.sub(r"_p[0-9]+$", "", str(info["id"])), []).append(path)

        try:
            items = self._video_items(client, uid) if paths else iter(())
            for item in islice(items, target.filters.recent_limit):
                stats.discovered += 1
                bvid = str(item.get("bvid") or "")
                files = paths.pop(bvid, [])
                if not files:
                    continue
                if dry_run:
                    stats.already_archived += 1
                    if stats.already_archived == limit_override:
                        break
                    continue
                try:
                    view = client.get_video_view(bvid)
                    if view.get("bvid") != bvid or not isinstance(view.get("title"), str) or not view["title"].strip():
                        raise ValueError("视频详情不完整或 ID 不符")
                    counts = view.get("stat") or {}
                    updates = {field: counts[key] for key, field in (
                        ("view", "view_count"), ("like", "like_count"), ("reply", "comment_count")
                    ) if type(counts.get(key)) is int and counts[key] >= 0}
                    if isinstance(view.get("desc"), str) and view["desc"].strip():
                        updates["description"] = view["desc"]
                    changes = {}
                    for path in files:
                        info = json.loads(path.read_text(encoding="utf-8"))
                        if is_playlist(info) or re.sub(r"_p[0-9]+$", "", str(info["id"])) != bvid:
                            raise ValueError("本地视频标识已变化，保留原文件")
                        if info["id"] == bvid:
                            info["title"] = view["title"]
                        info.update(updates)
                        changes[path] = json.dumps(info, ensure_ascii=False, indent=2) + "\n"
                    _refresh_files(changes)
                    for path in files:
                        self._try_index(target, module, bvid, lambda db: index_video_info_file(db, target, path))
                    stats.saved += 1
                    if stats.saved == limit_override:
                        break
                except (BilibiliRiskControlError, BilibiliAuthError):
                    raise
                except Exception as exc:
                    stats.failed += 1
                    stats.errors.append(f"{bvid}: {exc}")
        except (BilibiliRiskControlError, BilibiliAuthError) as exc:
            raise _ModuleInterrupted(module, stats, exc) from exc
        except BilibiliApiError as exc:
            stats.failed += 1
            stats.errors.append(str(exc))
        self._emit("ext_module_done", target=target, module=module, stats=stats)
        return stats

    def sync_all(
        self,
        target: ResolvedTarget,
        *,
        only: set[str] | None = None,
        limit_override: int | None = None,
        full: bool = False,
        dry_run: bool = False,
        refresh_comments: bool = False,
        refresh_existing: bool = False,
    ) -> dict[str, ExtendedModuleStats]:
        """Run all selected extended Bilibili archive modules for one target."""
        results: dict[str, ExtendedModuleStats] = {}
        if target.platform != Platform.BILIBILI:
            return results

        from .music import sync_music

        def music(target, client, uid, **options):
            return sync_music(self, target, client, uid, **options)

        def attachments(target, client, uid, *, kind, **options):
            from .attachments import sync_attachments

            return sync_attachments(self, target, client, kind, **options)

        cfg = target.archive
        if only is not None:
            only = set(only)
            if "comments" in only and cfg.comments.download_images:
                only.add("comment_images")
            if "dynamics" in only and cfg.card_images:
                only.add("card_images")
        batch = {"full": full, "limit_override": limit_override}
        feeds = {**batch, "refresh_existing": refresh_existing}
        modules = {
            "profile": (cfg.profile, self.sync_profile, {}),
            "favorites": (cfg.favorites, self.sync_favorites, {"full": full}),
            "articles": (cfg.articles, self.sync_articles, feeds),
            "dynamics": (cfg.dynamics, self.sync_dynamics, feeds),
            "music": (cfg.music, music, batch),
            "comments": (
                cfg.comments.enabled and cfg.comments.strategy != "off",
                self.sync_comments,
                {**batch, "refresh": refresh_comments},
            ),
            "comment_images": (cfg.comments.download_images, attachments, {**batch, "kind": "comment_images"}),
            "card_images": (cfg.card_images, attachments, {**batch, "kind": "card_images"}),
        }
        selected = [
            (name, sync, options) for name, (enabled, sync, options) in modules.items()
            if (name in only if only is not None else enabled)
        ]
        if refresh_existing and (only is None or "videos" in only):
            selected.append(("video_metadata", self.refresh_video_metadata, {"limit_override": limit_override}))
        if not selected:
            return results

        uid = extract_bilibili_uid(target.source)
        if uid is None:
            results["profile"] = ExtendedModuleStats(
                failed=1,
                errors=[f"无法从 source={target.source!r} 解析 B 站 UID，跳过扩展归档"],
            )
            return results

        with self._client_factory(target) as client:
            try:
                for name, sync, options in selected:
                    if name == "comments" and not dry_run:
                        options["synced_feeds"] = {k for k, v in results.items() if not v.failed}
                        if limit_override is not None:
                            options["synced_feeds"].discard("music")
                    results[name] = sync(target, client, uid, dry_run=dry_run, **options)
            except _ModuleInterrupted as interrupted:
                results[interrupted.module] = interrupted.stats
                results["circuit_breaker"] = ExtendedModuleStats(
                    failed=1, errors=[str(interrupted.cause)],
                )
            except (BilibiliRiskControlError, BilibiliAuthError) as exc:
                results.setdefault("circuit_breaker", ExtendedModuleStats(failed=1, errors=[str(exc)]))

        return results

    def retry_failed_item(
        self,
        target: ResolvedTarget,
        record: FailedRecord,
    ) -> tuple[str, str]:
        """Retry one non-video failed record."""
        uid = extract_bilibili_uid(target.source)
        if uid is None:
            return "failed", f"无法从 {target.source!r} 解析 B 站 UID"

        try:
            with self._client_factory(target) as client:
                if record.item_type in {"music", "comment_images", "card_images"}:
                    if record.item_type == "music":
                        from .music import sync_music

                        stats = sync_music(self, target, client, uid, record=record)
                    else:
                        from .attachments import sync_attachments

                        stats = sync_attachments(self, target, client, record.item_type, record=record)
                    if stats.failed:
                        return "failed", "; ".join(stats.errors)
                    return ("downloaded", "") if stats.saved else ("filtered", "已归档")

                if record.item_type == "comment":
                    extra = record.extra or {}
                    oid = str(extra.get("oid") or "")
                    rtype = int(extra.get("rtype") or 1)
                    title = str(extra.get("title") or record.title or oid)

                    def retry_path(key: str) -> Path:
                        raw = str(extra.get(key) or "")
                        if not raw:
                            raise ValueError("Missing comment retry path")
                        p = Path(raw)
                        return p if p.is_absolute() else (target.download_dir / p)

                    json_path = retry_path("json_path")
                    md_path = retry_path("md_path")
                    archive_key = str(extra.get("archive_key") or record.video_id or "")
                    if not oid:
                        return "failed", "失败记录缺少评论重试元数据"
                    kind = str(extra.get("carrier_kind") or "")
                    if not kind and ":" in archive_key:
                        kind = archive_key.split(":", 1)[0]
                    carrier = _CommentCarrier(
                        kind=kind, oid=oid, rtype=rtype, title=title, json_path=json_path,
                        md_path=md_path, archive_key=archive_key, source_url=record.url,
                    )
                    if self._save_comments(target, client, uid, carrier) is None:
                        return "filtered", "评论区已关闭，已移出失败队列"
                    return "downloaded", ""

                image_source = (record.extra or {}).get("image_source")
                if image_source and record.item_type in {"article", "dynamic"}:
                    if not target.archive.download_images:
                        return "filtered", "图片下载已关闭，保留补图任务"
                    source = (target.download_dir / image_source).resolve()
                    source.relative_to(target.download_dir.resolve())
                    extra = record.extra or {}
                    if record.item_type == "article":
                        key = "cv" + str(extra.get("cv_id") or record.video_id or "").removeprefix("cv")
                    else:
                        key = str(extra.get("dynamic_id") or record.video_id or "")
                    updated = self._fill_post(target, client, source, record.url, False, key)
                    self.state.remove_failure(target.id, record.url, item_type=record.item_type)
                    return ("downloaded", "") if updated else ("filtered", "图片已齐全")

                if record.item_type == "article":
                    extra = record.extra or {}
                    meta = extra.get("meta")
                    if not isinstance(meta, dict):
                        cv_id = str(extra.get("cv_id") or record.video_id or "").removeprefix("cv")
                        meta = {"id": cv_id, "title": record.title or f"cv{cv_id}"}
                    cv_id = str(extra.get("cv_id") or record.video_id or meta.get("id") or "").removeprefix("cv")
                    if record.video_id and record.video_id.removeprefix("cv") != cv_id:
                        raise ValueError("专栏重试记录的 ID 不一致")
                    self._save_post(target, client, "articles", f"cv{cv_id}", meta)
                    self.state.remove_failure(target.id, record.url, item_type="article")
                    return "downloaded", ""

                if record.item_type == "dynamic":
                    dyn_id = str((record.extra or {}).get("dynamic_id") or record.video_id or "")
                    if not dyn_id:
                        return "failed", "失败记录缺少 dynamic_id"
                    detail = client.get_json(
                        "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail",
                        params={"id": dyn_id, "features": "itemOpusStyle"},
                        signed=True,
                        referer=f"https://t.bilibili.com/{dyn_id}",
                    )
                    item = detail.get("item") if isinstance(detail.get("item"), dict) else None
                    if not item:
                        return "failed", "未获取到动态详情"
                    if record.video_id and record.video_id != dyn_id:
                        raise ValueError("动态重试记录的 ID 不一致")
                    self._save_post(target, client, "dynamics", dyn_id, item)
                    self.state.remove_failure(target.id, record.url, item_type="dynamic")
                    return "downloaded", ""

                return "failed", f"不支持的失败重试类型: {record.item_type}"
        except _ModuleInterrupted as exc:
            raise exc.cause from exc
        except (BilibiliRiskControlError, BilibiliAuthError):
            raise
        except Exception as exc:
            self.state.record_failure(
                target_id=target.id,
                platform=target.platform.value,
                url=record.url,
                video_id=record.video_id,
                title=record.title,
                error=str(exc),
                item_type=record.item_type,
                extra={"image_source": _rel_posix(exc.source, target.download_dir)}
                if isinstance(exc, _IncompleteImages) else dict(record.extra or {}),
            )
            return "failed", str(exc)
