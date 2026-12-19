"""Core two-stage probe, incremental sync, and failure-retry engine built on yt-dlp."""

from __future__ import annotations

import json
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

import yt_dlp
from yt_dlp.postprocessor.common import PostProcessor

from .bilibili.archiver import BilibiliArchiver, ExtendedProbeSummary
from .config import ResolvedTarget
from .options import build_daterange, build_download_opts, build_probe_opts, evaluate_video_filters
from .outputs import SUBS, VIDEO, Files, LocalFiles, requested
from .platform import Platform
from .state import RunReport, StateStore, TargetRunSummary


@dataclass
class ProbeEntry:
    url: str
    video_id: str | None
    title: str
    status: str  # "pending" | "archived" | "filtered"
    reason: str = ""
    duration: float | None = None
    upload_date: str | None = None


@dataclass
class _PlannedEntry(ProbeEntry):
    parts: list[tuple[str, str, Files]] = field(default_factory=list)


@dataclass
class ProbeResult:
    target: ResolvedTarget
    entries: list[ProbeEntry] = field(default_factory=list)
    error: str | None = None
    early_stopped: bool = False

    @property
    def pending(self) -> list[ProbeEntry]:
        return [e for e in self.entries if e.status == "pending"]

    @property
    def archived_count(self) -> int:
        return sum(1 for e in self.entries if e.status == "archived")

    @property
    def filtered_count(self) -> int:
        return sum(1 for e in self.entries if e.status == "filtered")


class _CaptureLogger:
    """Capture yt-dlp log messages so errors can be surfaced cleanly and persisted."""

    def __init__(self) -> None:
        self.errors: list[str] = []

    def debug(self, msg: str) -> None:
        pass

    info = warning = debug

    def error(self, msg: str) -> None:
        self.errors.append(msg)


def _entry_url(entry: dict[str, Any], platform: Platform, fallback_url: str) -> str:
    url = entry.get("webpage_url") or entry.get("url")
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        return url

    video_id = entry.get("id")
    if isinstance(video_id, str) and video_id:
        if platform == Platform.YOUTUBE:
            return f"https://www.youtube.com/watch?v={video_id}"
        if platform == Platform.BILIBILI:
            if video_id.upper().startswith(("BV", "AV")):
                return f"https://www.bilibili.com/video/{video_id}"
            return f"https://www.bilibili.com/video/av{video_id}"
    return fallback_url


class _DownloadArchive(set[str]):
    """yt-dlp accepts a set. Track additions in extractor order for the locked merge."""

    def __init__(self, entries: set[str]) -> None:
        super().__init__(entries)
        self.added: list[str] = []

    def add(self, entry: str) -> None:
        if entry not in self:
            self.added.append(entry)
            super().add(entry)


def _expected_part_count(entry: dict[str, Any]) -> int | None:
    for key in ("playlist_count", "n_entries"):
        raw = entry.get(key)
        if isinstance(raw, int) and raw > 1:
            return raw
    return None


def _is_subtitle_download_error(message: str) -> bool:
    return "Unable to download video subtitles" in message


def _without_subtitles(opts: dict[str, Any]) -> dict[str, Any]:
    fallback = dict(opts)
    fallback["writesubtitles"] = False
    fallback["writeautomaticsub"] = False
    fallback.pop("subtitleslangs", None)
    fallback.pop("sleep_interval_subtitles", None)
    postprocessors = fallback.get("postprocessors")
    if isinstance(postprocessors, list):
        fallback["postprocessors"] = [
            pp
            for pp in postprocessors
            if pp.get("key") not in {"FFmpegSubtitlesConvertor", "FFmpegEmbedSubtitle"}
        ]
    return fallback


class _CollectInfoJsonPP(PostProcessor):
    """Collect final `.info.json` paths after yt-dlp moves files."""

    def __init__(self, callback: Callable[[Path], None]) -> None:
        super().__init__()
        self.callback = callback

    def run(self, info: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
        raw = info.get("infojson_filename") or info.get("__infojson_filename")
        if raw:
            moves = info.get("__files_to_move") or {}
            path = Path(str(moves.get(str(raw)) or raw))
            if not path.is_file() and info.get("filepath"):
                path = Path(info["filepath"]).parent / path.name
            if path.is_file():
                self.callback(path)
        return [], info


class SyncEngine:
    """Orchestrates target probing, incremental downloading, and failure retries."""

    def __init__(
        self,
        state: StateStore,
        *,
        ydl_factory: Callable[[dict[str, Any]], Any] | None = None,
        bili_archiver: BilibiliArchiver | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.state = state
        self._ydl_factory = ydl_factory or yt_dlp.YoutubeDL
        self._on_event = on_event
        self._sleeper = sleeper
        self._event_lock = threading.Lock()
        self._db_lock = threading.Lock()
        self.bili_archiver = bili_archiver or BilibiliArchiver(state, on_event=on_event)

    def _emit(self, event: str, **payload: Any) -> None:
        if self._on_event:
            with self._event_lock:
                self._on_event(event, payload)

    def probe_extended_bilibili(
        self,
        target: ResolvedTarget,
        *,
        limit_override: int | None = None,
    ) -> ExtendedProbeSummary:
        return self.bili_archiver.probe_extended(target, limit_override=limit_override)

    def probe_target(
        self,
        target: ResolvedTarget,
        *,
        limit_override: int | None = None,
        full: bool = False,
        local: LocalFiles | None = None,
        refresh_existing: bool = False,
    ) -> ProbeResult:
        logger = _CaptureLogger()
        opts = build_probe_opts(target, limit_override=limit_override, full=full, logger=logger)
        result = ProbeResult(target=target)
        archived_ids = self.state.read_archive_video_ids(target.id)
        part_counts: dict[str, int] | None = None

        def archived(video_id: str | None, entry: dict[str, Any]) -> bool:
            nonlocal part_counts
            if not video_id:
                return False
            if video_id in archived_ids and not _expected_part_count(entry):
                return True
            if part_counts is None:
                # Preserve the original prefix rule even when the ID itself contains underscores.
                part_counts = {}
                for key in archived_ids:
                    while "_" in key:
                        key = key.rsplit("_", 1)[0]
                        part_counts[key] = part_counts.get(key, 0) + 1
            return part_counts.get(video_id, 0) >= (_expected_part_count(entry) or 1)

        daterange = build_daterange(target.filters)
        early_stop_after = None if full or refresh_existing else target.filters.early_stop_after
        entry_type = _PlannedEntry if local is not None else ProbeEntry

        try:
            with self._ydl_factory(opts) as ydl:
                info = ydl.extract_info(target.url, download=False)
                if not info:
                    result.error = "; ".join(logger.errors) or "未获取到目标投稿信息"
                    return result

                raw_entries = info.get("entries")
                if raw_entries is None:
                    entries_iter: Any = [info]
                else:
                    # Keep lazy iteration so breaking on early-stop avoids fetching extra pages
                    entries_iter = (e for e in raw_entries if isinstance(e, dict))

                consecutive_archived = 0
                for entry in entries_iter:
                    video_id = str(entry.get("id")) if entry.get("id") is not None else None
                    title = str(entry.get("title") or video_id or "Untitled")
                    url = _entry_url(entry, target.platform, target.url)
                    duration = entry.get("duration")
                    upload_date = entry.get("upload_date")

                    if local is None and archived(video_id, entry):
                        reason = "已在归档记录中"
                        status = "archived"
                        consecutive_archived += 1
                    else:
                        consecutive_archived = 0
                        if daterange is not None and isinstance(upload_date, str) and len(upload_date) == 8 and upload_date not in daterange:
                            reason = f"发布日期不在范围内 ({upload_date})"
                        else:
                            reason = evaluate_video_filters(entry, target.filters, target.platform, incomplete=True) or ""
                        status = "filtered" if reason else "pending"

                    item = entry_type(url, video_id, title, status, reason, duration, upload_date)
                    if isinstance(item, _PlannedEntry):
                        total = _expected_part_count(entry) if target.platform == Platform.BILIBILI else None
                        self._plan_files(target, item, local, total)
                    result.entries.append(item)
                    if early_stop_after is not None and consecutive_archived >= early_stop_after:
                        result.early_stopped = True
                        break
        except Exception as exc:
            result.error = str(exc)
            return result

        return result

    def _plan_files(self, target: ResolvedTarget, item: _PlannedEntry, local: LocalFiles, total: int | None = None) -> None:
        if not item.video_id or item.status == "filtered":
            return
        descriptions = []
        for key, number in local.candidates(item.video_id, total):
            files = local.files.get(key, Files())
            needs = requested(files.missing(target.media), target.platform)
            if needs:
                url = f"{item.url.split('?')[0]}?p={number}" if number else item.url
                item.parts.append((key, url, files))
                descriptions.append(f"{key}: {', '.join(needs)}")
        item.status = "pending" if item.parts else "archived"
        item.reason = " / ".join(descriptions) or "已齐全"

    def _sync_item(self, target: ResolvedTarget, item: ProbeEntry) -> tuple[str, str]:
        if not isinstance(item, _PlannedEntry) or not item.parts:
            return self._download_single(target, item.url, video_id=item.video_id, title=item.title)
        saved = False
        errors = []
        for key, url, files in item.parts:
            media = files.missing(target.media)
            outcome, detail = self._download_single(
                replace(target, media=media), url, video_id=key, title=item.title, existing=files,
            )
            if outcome == "failed":
                errors.append(detail)
            saved |= outcome == "downloaded"
        if errors:
            return "failed", " / ".join(errors)
        return ("downloaded", "ok") if saved else ("filtered", "无可获取的缺失内容")

    def _download_single(
        self,
        target: ResolvedTarget,
        url: str,
        *,
        video_id: str | None = None,
        title: str | None = None,
        existing: Files | None = None,
    ) -> tuple[Literal["downloaded", "filtered", "archived", "failed"], str]:
        """Download one candidate URL. Returns `(outcome, detail)` where outcome in {'downloaded','filtered','archived','failed'}."""
        target.download_dir.mkdir(parents=True, exist_ok=True)
        if target.temp_dir is not None:
            target.temp_dir.mkdir(parents=True, exist_ok=True)

        entries = self.state.read_archive_entries(target.id)
        if existing is not None and video_id:
            entries.difference_update({line for line in entries if line.endswith(" " + video_id)})
        archive = _DownloadArchive(entries)
        downloaded_flag = False
        logger = _CaptureLogger()
        info_files: list[Path] = []

        def download(options: dict[str, Any]) -> None:
            with self._ydl_factory(options) as ydl:
                if hasattr(ydl, "add_post_processor"):
                    ydl.add_post_processor(_CollectInfoJsonPP(info_files.append), when="after_move")
                ydl.download([url])

        def failed(message: str) -> tuple[Literal["failed"], str]:
            self.state.record_failure(
                target_id=target.id, platform=target.platform.value, url=url,
                video_id=video_id, title=title, error=message,
            )
            return "failed", message

        def _progress_hook(data: dict[str, Any]) -> None:
            nonlocal downloaded_flag
            status = data.get("status")
            if status == "finished":
                downloaded_flag = True
            self._emit("progress", target_id=target.id, url=url, title=title, data=data)

        outputs: set[Path] = set()
        sidecar_ids: set[str] = set()
        subtitle_failure = ""

        def collect(data: dict[str, Any]) -> None:
            if data["status"] != "finished" or data["postprocessor"] != "MoveFiles":
                return
            info = data["info_dict"]
            previous = len(outputs)
            source = Path(info["filepath"])
            final = Path(info.get("__finaldir") or source.parent) / source.name
            if info.get("infojson_filename"):
                metadata = Path(info["infojson_filename"])
                if metadata.is_file() and metadata.stat().st_size:
                    outputs.add(metadata)
            if not sidecars_only and final.is_file() and final.stat().st_size:
                outputs.add(final)
            for src, dst in (info.get("__files_to_move") or {}).items():
                file = Path(dst) if dst else final.parent / Path(src).name
                if file.is_file() and file.stat().st_size:
                    outputs.add(file)
            if sidecars_only and len(outputs) > previous and info.get("id"):
                sidecar_ids.add(str(info["id"]))

        media = target.media
        if existing and existing.video and media.write_audio:
            from .media import extract_audio
            try:
                outputs.add(extract_audio(existing.video))
            except (OSError, RuntimeError) as exc:
                return failed(str(exc))
            media = media.model_copy(update={"write_audio": False})
            target = replace(target, media=media)

        opts = build_download_opts(
            target, archive_path=None, simulate=False, progress_hooks=[_progress_hook],
            postprocessor_hooks=[collect], logger=logger,
        )
        sidecars_only = bool(opts.get("skip_download"))
        opts["download_archive"] = archive
        try:
            try:
                if requested(media, target.platform):
                    download(opts)
            except yt_dlp.utils.DownloadError as exc:
                if not (_is_subtitle_download_error(str(exc)) and (
                    opts.get("writesubtitles") or opts.get("writeautomaticsub")
                )):
                    raise
                subtitle_failure = f"字幕下载失败: {exc}"
                self._emit("item_warning", target_id=target.id, url=url, title=title, message=subtitle_failure)
                logger.errors.clear()
                if media.write_video or media.write_audio or media.write_info_json or media.write_thumbnail:
                    download(_without_subtitles(opts))
            if media.write_video and media.write_audio:
                from .media import extract_audio
                for video in outputs:
                    if video.suffix.lower() in VIDEO:
                        extract_audio(video)
        except (OSError, RuntimeError, yt_dlp.utils.YoutubeDLError) as exc:
            if archive.added:
                self.state.append_archive_entries(target.id, archive.added)
            return failed(str(exc))

        # Sidecar-only downloads can finish without media progress or an archive event.
        if sidecars_only and outputs and video_id and not archive.added:
            for key in sorted(sidecar_ids or {video_id}):
                archive.add(f"{target.platform.value} {key}")
        if archive.added and (not sidecars_only or outputs):
            self.state.append_archive_entries(target.id, archive.added)
        if outputs or (not sidecars_only and (downloaded_flag or archive.added)):
            info_files.extend(p for p in outputs if p.name.endswith(".info.json") and p not in info_files)
            try:
                if media.write_info_json or info_files:
                    self._index_downloaded_video(target, video_id, info_files=info_files)
                elif subs := [p for p in outputs if p.suffix.lower() in SUBS]:
                    from .db import ArchiveDB, index_subtitle_file
                    with self._db_lock, ArchiveDB(self.state.state_dir / "biliyt.db") as db:
                        for path in subs:
                            index_subtitle_file(db, target, path)
            except Exception as exc:
                self._emit("item_warning", target_id=target.id, url=url, message=f"文件已保存，索引更新失败: {exc}")
            if subtitle_failure:
                return failed(subtitle_failure)
            self.state.remove_failure(target.id, url, item_type="video")
            return "downloaded", "ok"

        # If yt-dlp exited cleanly without downloading or archiving, it was either
        # skipped by full-metadata filter / daterange or already archived.
        if subtitle_failure:
            return failed(subtitle_failure)
        if logger.errors:
            return failed("; ".join(logger.errors))

        self.state.remove_failure(target.id, url, item_type="video")
        return "filtered", "平台未提供所选内容或被过滤" if sidecars_only else "被过滤条件或日期区间跳过"

    def _index_downloaded_video(
        self,
        target: ResolvedTarget,
        video_id: str | None,
        *,
        info_files: list[Path] | None = None,
    ) -> None:
        """Best-effort SQLite index update for newly downloaded `.info.json` files."""
        from .db import ArchiveDB, index_video_info_file

        paths = [p for p in (info_files or []) if p.is_file()]
        if not paths and video_id and target.download_dir.is_dir():
            for path in sorted(target.download_dir.rglob("*.info.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
                    item_id = str(data.get("id") or "")
                except (OSError, ValueError, AttributeError):
                    continue
                if item_id == video_id or item_id.startswith(f"{video_id}_p"):
                    paths.append(path)
        if not paths:
            return
        with self._db_lock:
            with ArchiveDB(self.state.state_dir / "biliyt.db") as db:
                for info_file in paths:
                    index_video_info_file(db, target, info_file)

    def _sleep_between_items(self, target: ResolvedTarget) -> None:
        low = target.rate_limit.sleep_interval
        high = max(low, target.rate_limit.max_sleep_interval)
        if high > 0:
            delay = random.uniform(low, high)
            self._emit("sleep", target_id=target.id, seconds=delay)
            self._sleeper(delay)

    def sync_target(
        self,
        target: ResolvedTarget,
        *,
        dry_run: bool = False,
        limit_override: int | None = None,
        only: set[str] | None = None,
        full: bool = False,
        refresh_comments: bool = False,
        refresh_existing: bool = False,
    ) -> TargetRunSummary:
        summary = TargetRunSummary(
            target_id=target.id,
            target_name=target.name,
            platform=target.platform.value,
            url=target.url,
            dry_run=dry_run,
        )

        run_videos = (
            ("videos" in only)
            if only is not None
            else (target.platform != Platform.BILIBILI or target.archive.videos)
        )

        if refresh_existing and target.platform == Platform.BILIBILI and not target.archive.videos:
            run_videos = False
        if run_videos and requested(target.media, target.platform):
            self._emit("probe_start", target=target)
            # In sync mode, `--limit` caps new downloads rather than truncating the probe scan window
            # so `--full --limit N` can incrementally backfill historical unarchived videos in batches.
            local = LocalFiles(target, self.state.read_archive_video_ids(target.id)) if full else None
            if local and local.unmatched:
                self._emit("item_warning", message=(
                    f"{local.unmatched} 组文件无法匹配作品，可能重复获取。请保留文件名中的 ID 或 .info.json。"
                ))
            probe = self.probe_target(
                target, full=full, local=local,
                refresh_existing=refresh_existing and target.platform == Platform.BILIBILI,
            )
            if probe.error:
                summary.failed += 1
                summary.errors.append(probe.error)
                summary.module_stats["videos"] = {
                    "discovered": 0,
                    "already_archived": 0,
                    "saved": 0,
                    "failed": 1,
                }
                self._emit("target_error", target=target, error=probe.error)
            else:
                v_discovered = len(probe.entries)
                v_archived = probe.archived_count
                v_filtered = probe.filtered_count
                v_downloaded = 0
                v_failed = 0
                candidates = probe.pending

                if full:
                    max_dl = limit_override
                else:
                    max_dl = target.filters.max_downloads
                    if limit_override is not None and (max_dl is None or limit_override < max_dl):
                        max_dl = limit_override

                self._emit("probe_done", target=target, probe=probe, max_downloads=max_dl)

                if not dry_run and candidates:
                    workers = min(max(1, target.rate_limit.concurrency), len(candidates))
                    queue_lock = threading.Lock()
                    next_pos = 0
                    in_flight = 0

                    def _worker(worker_idx: int) -> None:
                        nonlocal next_pos, in_flight, v_downloaded, v_filtered, v_archived, v_failed
                        if worker_idx > 0:
                            self._sleeper(worker_idx * 0.5)
                        while True:
                            with queue_lock:
                                if next_pos >= len(candidates):
                                    return
                                if max_dl is not None and (v_downloaded + in_flight) >= max_dl:
                                    return
                                idx = next_pos + 1
                                item = candidates[next_pos]
                                next_pos += 1
                                in_flight += 1

                            self._emit(
                                "item_start",
                                target=target,
                                index=idx,
                                total=len(candidates),
                                item=item,
                            )
                            try:
                                outcome, detail = self._sync_item(target, item)
                            except BaseException:
                                with queue_lock:
                                    in_flight -= 1
                                raise

                            with queue_lock:
                                in_flight -= 1
                                if outcome == "downloaded":
                                    v_downloaded += 1
                                elif outcome == "filtered":
                                    v_filtered += 1
                                elif outcome == "archived":
                                    v_archived += 1
                                else:
                                    v_failed += 1
                                    summary.errors.append(f"{item.title}: {detail}")
                                has_more = next_pos < len(candidates) and (
                                    max_dl is None or (v_downloaded + in_flight) < max_dl
                                )

                            self._emit(
                                "item_done",
                                target=target,
                                index=idx,
                                total=len(candidates),
                                item=item,
                                outcome=outcome,
                                detail=detail,
                            )

                            if has_more and outcome in {"downloaded", "failed"}:
                                self._sleep_between_items(target)

                    if workers == 1:
                        _worker(0)
                    else:
                        with ThreadPoolExecutor(max_workers=workers) as pool:
                            futures = [pool.submit(_worker, wi) for wi in range(workers)]
                            for fut in futures:
                                fut.result()

                summary.discovered += v_discovered
                summary.already_archived += v_archived
                summary.filtered_out += v_filtered
                summary.downloaded += v_downloaded
                summary.failed += v_failed
                summary.module_stats["videos"] = {
                    "discovered": v_discovered,
                    "already_archived": v_archived,
                    "saved": v_downloaded,
                    "failed": v_failed,
                }
        else:
            self._emit("probe_start", target=target)

        if target.platform == Platform.BILIBILI:
            ext_results = self.bili_archiver.sync_all(
                target,
                only=only,
                limit_override=limit_override,
                full=full,
                dry_run=dry_run,
                refresh_comments=refresh_comments,
                refresh_existing=refresh_existing,
            )
            for mod_name, mod_stats in ext_results.items():
                summary.module_stats[mod_name] = mod_stats.to_dict()
                summary.discovered += mod_stats.discovered
                summary.already_archived += mod_stats.already_archived
                summary.downloaded += mod_stats.saved
                summary.failed += mod_stats.failed
                summary.errors.extend(mod_stats.errors)

        return summary

    def retry_failed(
        self,
        targets_by_id: dict[str, ResolvedTarget],
        *,
        target_ids: set[str] | None = None,
        dry_run: bool = False,
    ) -> list[TargetRunSummary]:
        records = self.state.load_failed()
        grouped: dict[str, list[Any]] = {}
        for rec in records:
            if target_ids and rec.target_id not in target_ids:
                continue
            if rec.target_id not in targets_by_id:
                continue
            grouped.setdefault(rec.target_id, []).append(rec)

        summaries: list[TargetRunSummary] = []
        for tid, recs in grouped.items():
            target = targets_by_id[tid]
            summary = TargetRunSummary(
                target_id=target.id,
                target_name=target.name,
                platform=target.platform.value,
                url=target.url,
                discovered=len(recs),
                dry_run=dry_run,
            )
            if dry_run:
                summaries.append(summary)
                continue

            local = None
            for idx, rec in enumerate(recs, start=1):
                self._emit(
                    "retry_start",
                    target=target,
                    index=idx,
                    total=len(recs),
                    record=rec,
                )
                if rec.item_type == "video":
                    if local is None:
                        local = LocalFiles(target, self.state.read_archive_video_ids(tid))
                    item = _PlannedEntry(rec.url, rec.video_id, rec.title or "", "pending")
                    self._plan_files(target, item, local)
                    if item.status == "archived":
                        self.state.remove_failure(tid, rec.url, item_type="video")
                        outcome, detail = "filtered", "已齐全或未选择"
                    else:
                        outcome, detail = self._sync_item(target, item)
                        if outcome != "failed":
                            self.state.remove_failure(tid, rec.url, item_type="video")
                else:
                    outcome, detail = self.bili_archiver.retry_failed_item(target, rec)
                if outcome == "downloaded":
                    summary.downloaded += 1
                elif outcome == "filtered":
                    summary.filtered_out += 1
                else:
                    summary.failed += 1
                    summary.errors.append(f"{rec.title or rec.url}: {detail}")

                self._emit(
                    "retry_done",
                    target=target,
                    index=idx,
                    total=len(recs),
                    record=rec,
                    outcome=outcome,
                    detail=detail,
                )
                if idx < len(recs):
                    self._sleep_between_items(target)

            summaries.append(summary)

        return summaries


def build_run_report(mode: str, started_at: datetime, summaries: list[TargetRunSummary]) -> RunReport:
    return RunReport(
        started_at=started_at.astimezone(timezone.utc).replace(microsecond=0).isoformat(),
        finished_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        mode=mode,
        targets=summaries,
    )
