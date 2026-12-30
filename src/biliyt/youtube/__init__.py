"""YouTube extended sync. No player or media extraction is needed."""

from ..bilibili.archiver import ExtendedModuleStats
from ..platform import Platform
from . import comments, community
from .common import POST, VIDEO, Run


def sync_youtube(
    engine, target, *, only=None, limit_override=None, full=False, dry_run=False, refresh_comments=False
) -> dict[str, ExtendedModuleStats]:
    results = {}
    if target.platform != Platform.YOUTUBE:
        return results
    cfg = target.archive
    for module, enabled in (("comments", cfg.comments.enabled), ("community", cfg.community)):
        if not (module in only if only is not None else enabled):
            continue
        if module == "comments" and cfg.comments.strategy == "off":
            continue
        run = Run(engine, target, module, limit_override, dry_run, full)
        results[module] = run.stats
        engine._emit("ext_module_start", target=target, module=module)
        try:
            if module == "comments":
                comments.sync(run, refresh_comments)
            else:
                community.sync(run)
        except Exception as exc:
            run.fail(exc)
        engine._emit("ext_module_done", target=target, module=module, stats=run.stats)
        if run.log.stopped:
            break
    return results


def retry_youtube(engine, target, record) -> tuple[str, str]:
    if target.platform != Platform.YOUTUBE or record.target_id != target.id or record.platform != "youtube":
        return "filtered", "目标不匹配"
    if record.item_type == "youtube_comment" and target.archive.comments.strategy != "off":
        module, pattern, sync = "comments", VIDEO, comments.sync
    elif record.item_type == "youtube_community":
        module, pattern, sync = "community", POST, community.sync
    else:
        return "filtered", "未选择的类型"
    key = record.video_id
    run = Run(engine, target, module, None, False, True)
    if (key is not None and not pattern.fullmatch(key)) or record.url != run.url(key):
        return "filtered", "来源不匹配"
    channel = record.extra.get("channel")
    try:
        sync(run, retry=key, channel=channel)
    except Exception as exc:
        run.fail(exc, key, channel)
    if run.stats.failed:
        return "failed", run.log.stopped or run.stats.errors[0]
    run.clear(key)
    return "downloaded", ""
