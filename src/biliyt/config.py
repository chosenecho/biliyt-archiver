"""Configuration schema, YAML loading, and target override resolution."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .platform import Platform, detect_platform, normalize_target_url

TModel = TypeVar("TModel", bound=BaseModel)


class _ConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PathsConfig(_ConfigModel):
    download_dir: str = "./downloads"
    state_dir: str = "./state"
    temp_dir: str | None = None
    filename_template: str = "%(upload_date>%Y-%m-%d|unknown)s - %(title).120B [%(id)s].%(ext)s"

    @field_validator("temp_dir", mode="before")
    @classmethod
    def _blank_temp_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v


class MediaConfig(_ConfigModel):
    write_video: bool = True
    write_audio: bool = False
    max_height: int | None = Field(default=1080, ge=144)
    container: Literal["mp4", "mkv", "webm"] = "mp4"
    prefer_codec: Literal["auto", "avc", "hevc", "av1"] = "auto"
    write_info_json: bool = True
    write_thumbnail: bool = True
    convert_thumbnail: Literal["jpg", "png", "webp", "none"] = "jpg"
    embed_metadata: bool = True
    embed_chapters: bool = True
    embed_thumbnail: bool = False
    write_subtitles: bool = True
    write_auto_subtitles: bool = True
    subtitle_langs: list[str] = Field(
        default_factory=lambda: ["zh-Hans", "zh-CN", "zh-Hant", "zh", "en", "en-US", "ai-zh"]
    )
    subtitle_format: Literal["srt", "vtt", "ass", "original"] = "srt"
    embed_subtitles: bool = False
    write_danmaku: bool = False
    sponsorblock_remove: list[str] = Field(default_factory=list)


class FilterConfig(_ConfigModel):
    recent_limit: int | None = Field(default=None, ge=1)
    max_downloads: int | None = Field(default=None, ge=1)
    early_stop_after: int | None = Field(default=3, ge=1)
    date_after: str | None = None
    date_before: str | None = None
    min_duration: int | None = Field(default=None, ge=0)
    max_duration: int | None = Field(default=None, ge=1)
    include_keywords: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    skip_live: bool = True
    skip_shorts: bool = False
    min_views: int | None = Field(default=None, ge=0)

    @field_validator("date_after", "date_before")
    @classmethod
    def _validate_date(cls, value: str | None) -> str | None:
        if value is not None:
            from yt_dlp.utils import date_from_str

            try:
                date_from_str(value, strict=True)
            except (ValueError, OverflowError) as exc:
                raise ValueError(f"无效日期 {value!r}: {exc}") from exc
        return value

    @model_validator(mode="after")
    def _validate_duration_bounds(self) -> FilterConfig:
        if self.min_duration is not None and self.max_duration is not None and self.min_duration > self.max_duration:
            raise ValueError("min_duration 不能大于 max_duration")
        if self.date_after is not None and self.date_before is not None:
            from yt_dlp.utils import date_from_str

            if date_from_str(self.date_after, strict=True) > date_from_str(self.date_before, strict=True):
                raise ValueError("date_after 必须早于或等于 date_before")
        return self


class AuthConfig(_ConfigModel):
    cookies_from_browser: str | None = None
    cookies_file: str | None = None

    @field_validator("cookies_from_browser", "cookies_file", mode="before")
    @classmethod
    def _blank_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v


class RateLimitConfig(_ConfigModel):
    sleep_interval: float = Field(default=3.0, ge=0.0)
    max_sleep_interval: float = Field(default=8.0, ge=0.0)
    sleep_requests: float = Field(default=1.0, ge=0.0)
    concurrent_fragments: int = Field(default=4, ge=1, le=32)
    concurrency: int = Field(default=1, ge=1, le=8)
    retries: int = Field(default=5, ge=0)
    rate_limit: str | None = None

    @model_validator(mode="after")
    def _validate_sleep_bounds(self) -> RateLimitConfig:
        if self.max_sleep_interval and self.max_sleep_interval < self.sleep_interval:
            self.max_sleep_interval = self.sleep_interval
        return self


class CommentArchiveConfig(_ConfigModel):
    enabled: bool = False
    targets: list[Literal["videos", "dynamics", "articles", "music"]] = Field(
        default_factory=lambda: ["videos", "dynamics", "articles"]
    )
    strategy: Literal["up_and_top", "top", "off"] = "up_and_top"
    download_images: bool = False
    scope: Literal["archived", "listing"] = "archived"
    max_replies_per_thread: int = Field(default=20, ge=0, le=100)
    top_n: int = Field(default=50, ge=0, le=500)
    include_pinned: bool = True
    include_up_replies: bool = True
    max_sub_replies_per_root: int = Field(default=20, ge=0, le=100)
    refresh_recent_days: int = Field(default=0, ge=0, le=365)


class ArchiveConfig(_ConfigModel):
    layout: Literal["flat", "grouped"] = "flat"
    profile: bool = False
    collection_members: bool = False
    videos: bool = True
    music: bool = False
    card_images: bool = False
    community: bool = False
    dynamics: bool = False
    articles: bool = False
    favorites: bool = False
    dynamics_limit: int | None = Field(default=50, ge=1)
    articles_limit: int | None = Field(default=50, ge=1)
    download_images: bool = True
    api_sleep_min: float = Field(default=1.5, ge=0.0)
    api_sleep_max: float = Field(default=3.5, ge=0.0)
    comments: CommentArchiveConfig = Field(default_factory=CommentArchiveConfig)

    @model_validator(mode="after")
    def _validate_api_sleep_bounds(self) -> ArchiveConfig:
        if self.api_sleep_max < self.api_sleep_min:
            self.api_sleep_max = self.api_sleep_min
        return self

    def any_extended_enabled(self) -> bool:
        return bool(
            self.profile
            or self.music
            or self.comments.download_images
            or self.card_images
            or self.community
            or self.dynamics
            or self.articles
            or self.favorites
            or (self.comments.enabled and self.comments.strategy != "off")
        )


# Keep the original public constructor for callers passing a concrete config.
BilibiliArchiveConfig = ArchiveConfig


class _MediaOverride(MediaConfig):
    """Only explicitly supplied fields participate in inheritance."""


class _FilterOverride(FilterConfig):
    @model_validator(mode="after")
    def _validate_duration_bounds(self) -> _FilterOverride:
        # Cross-field constraints apply to the final inherited values.
        return self


class _RateLimitOverride(RateLimitConfig):
    @model_validator(mode="after")
    def _validate_sleep_bounds(self) -> _RateLimitOverride:
        return self


class _ArchiveOverride(ArchiveConfig):
    @model_validator(mode="after")
    def _validate_api_sleep_bounds(self) -> _ArchiveOverride:
        return self


def _override_input(value: Any) -> Any:
    # Internal callers may still supply the public concrete model classes.
    if isinstance(value, BaseModel):
        return value.model_dump(exclude_unset=True)
    return value


class PlatformConfig(_ConfigModel):
    media: _MediaOverride | None = None
    proxy: str | None = None
    auth: AuthConfig = Field(default_factory=AuthConfig)
    rate_limit: _RateLimitOverride | None = None
    impersonate: str | None = None
    js_runtime: str | None = "auto"
    extractor_args: dict[str, dict[str, list[str]]] = Field(default_factory=dict)
    archive: _ArchiveOverride | None = None

    @field_validator("media", "rate_limit", "archive", mode="before")
    @classmethod
    def _accept_concrete_models(cls, value: Any) -> Any:
        return _override_input(value)

    @field_validator("proxy", "impersonate", "js_runtime", mode="before")
    @classmethod
    def _blank_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v


class TargetConfig(_ConfigModel):
    id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9._-]+$")
    name: str | None = None
    platform: Platform | None = None
    source: str = Field(min_length=1)
    enabled: bool = True
    youtube_tab: Literal["videos", "shorts", "streams", "raw"] = "videos"
    output_subdir: str | None = None
    media: _MediaOverride | None = None
    filters: _FilterOverride | None = None
    proxy: str | None = None
    auth: AuthConfig | None = None
    rate_limit: _RateLimitOverride | None = None
    impersonate: str | None = None
    js_runtime: str | None = None
    extractor_args: dict[str, dict[str, list[str]]] | None = None
    archive: _ArchiveOverride | None = None

    @field_validator("media", "filters", "rate_limit", "archive", mode="before")
    @classmethod
    def _accept_concrete_models(cls, value: Any) -> Any:
        return _override_input(value)

    @field_validator("proxy", "impersonate", "js_runtime", "output_subdir", mode="before")
    @classmethod
    def _blank_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @model_validator(mode="after")
    def _infer_platform(self) -> TargetConfig:
        if self.platform is None:
            self.platform = detect_platform(self.source)
        return self


class AppConfig(_ConfigModel):
    paths: PathsConfig = Field(default_factory=PathsConfig)
    media: MediaConfig = Field(default_factory=MediaConfig)
    filters: FilterConfig = Field(default_factory=FilterConfig)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)
    platforms: dict[Platform, PlatformConfig] = Field(
        default_factory=lambda: {
            Platform.BILIBILI: PlatformConfig(js_runtime=None),
            Platform.YOUTUBE: PlatformConfig(js_runtime="auto"),
        }
    )
    targets: list[TargetConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_target_ids(self) -> AppConfig:
        seen: set[str] = set()
        for t in self.targets:
            if t.id in seen:
                raise ValueError(f"存在重复的目标 id: {t.id}")
            seen.add(t.id)
        for p in (Platform.BILIBILI, Platform.YOUTUBE):
            self.platforms.setdefault(
                p,
                PlatformConfig(js_runtime="auto" if p == Platform.YOUTUBE else None),
            )
        for target in self.targets:
            _resolve_models(self, target)
        return self


@dataclass(frozen=True)
class ResolvedTarget:
    id: str
    name: str
    platform: Platform
    source: str
    url: str
    enabled: bool
    download_dir: Path
    state_dir: Path
    filename_template: str
    media: MediaConfig
    filters: FilterConfig
    auth: AuthConfig
    rate_limit: RateLimitConfig
    proxy: str | None
    impersonate: str | None
    js_runtime: str | None
    extractor_args: dict[str, dict[str, list[str]]]
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)
    temp_dir: Path | None = None


def _merge_model(base: TModel, override: TModel | None) -> TModel:
    """Merge only fields explicitly set on `override` into `base`."""
    if override is None:
        return base.model_copy(deep=True)
    patch = {field: getattr(override, field) for field in override.model_fields_set}
    return base.model_copy(update=patch, deep=True)


def _merge_archive_config(
    base: ArchiveConfig,
    override: ArchiveConfig | None,
) -> ArchiveConfig:
    """Deep-merge archive options including nested `comments` fields."""
    if override is None:
        return base.model_copy(deep=True)
    patch: dict[str, Any] = {}
    for fname in override.model_fields_set:
        if fname == "comments":
            patch["comments"] = _merge_model(base.comments, override.comments)
        else:
            patch[fname] = getattr(override, fname)
    return base.model_copy(update=patch, deep=True)


def _resolve_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (base_dir / p).resolve()


def _resolve_models(
    config: AppConfig,
    target: TargetConfig,
) -> tuple[MediaConfig, FilterConfig, RateLimitConfig, AuthConfig, ArchiveConfig]:
    """Merge partial inputs, then validate concrete models with target context."""
    assert target.platform is not None
    platform_cfg = config.platforms.get(target.platform, PlatformConfig())

    media = _merge_model(_merge_model(config.media, platform_cfg.media), target.media)
    filters = _merge_model(config.filters, target.filters)
    rate_limit = _merge_model(config.rate_limit, platform_cfg.rate_limit)
    rate_limit = _merge_model(rate_limit, target.rate_limit)
    auth = _merge_model(platform_cfg.auth, target.auth)
    defaults = ArchiveConfig()
    if target.platform == Platform.YOUTUBE:
        defaults.comments.strategy = "top"
    archive = _merge_archive_config(defaults, platform_cfg.archive)
    archive = _merge_archive_config(archive, target.archive)
    if target.platform == Platform.YOUTUBE:
        if archive.music or archive.card_images or archive.comments.download_images:
            raise ValueError(f"目标 {target.id} 的音乐和评论图、卡片封面选项仅用于 B 站")
        if archive.comments.enabled and archive.comments.strategy == "up_and_top":
            raise ValueError(f"目标 {target.id} 的 YouTube 评论策略应为 top 或 off")
    elif archive.community or archive.comments.strategy == "top" or archive.comments.scope == "listing":
        raise ValueError(f"目标 {target.id} 的社区帖、top 及 listing 选项仅用于 YouTube")

    def validate(model: TModel, field_name: str) -> TModel:
        try:
            return type(model).model_validate(model.model_dump())
        except ValueError as exc:
            raise ValueError(f"目标 {target.id} 的 {field_name} 配置错误: {exc}") from exc

    return (
        validate(media, "media"),
        validate(filters, "filters"),
        validate(rate_limit, "rate_limit"),
        validate(auth, "auth"),
        validate(archive, "archive"),
    )


def resolve_target(config: AppConfig, target: TargetConfig, base_dir: Path) -> ResolvedTarget:
    """Resolve effective settings for a target by layering global -> platform -> target."""
    assert target.platform is not None
    platform_cfg = config.platforms.get(target.platform, PlatformConfig())
    media, filters, rate_limit, auth, archive = _resolve_models(config, target)

    if auth.cookies_file:
        auth = auth.model_copy(update={"cookies_file": str(_resolve_path(auth.cookies_file, base_dir))})

    proxy = target.proxy if "proxy" in target.model_fields_set else platform_cfg.proxy
    impersonate = target.impersonate if "impersonate" in target.model_fields_set else platform_cfg.impersonate
    js_runtime = target.js_runtime if "js_runtime" in target.model_fields_set else platform_cfg.js_runtime

    merged_extractor_args: dict[str, dict[str, list[str]]] = {
        k: {ak: list(av) for ak, av in v.items()} for k, v in platform_cfg.extractor_args.items()
    }
    if target.extractor_args:
        for ie_key, ie_val in target.extractor_args.items():
            merged_extractor_args.setdefault(ie_key, {}).update({ak: list(av) for ak, av in ie_val.items()})

    download_root = _resolve_path(config.paths.download_dir, base_dir)
    subdir = target.output_subdir or f"{target.platform.value}/{target.id}"
    download_dir = (download_root / subdir).resolve()
    state_dir = _resolve_path(config.paths.state_dir, base_dir)
    temp_dir = (base_dir / Path(config.paths.temp_dir).expanduser()).resolve() if config.paths.temp_dir else None

    url = normalize_target_url(target.source, target.platform, youtube_tab=target.youtube_tab)
    return ResolvedTarget(
        id=target.id,
        name=target.name or target.id,
        platform=target.platform,
        source=target.source,
        url=url,
        enabled=target.enabled,
        download_dir=download_dir,
        state_dir=state_dir,
        filename_template=config.paths.filename_template,
        media=media,
        filters=filters,
        auth=auth,
        rate_limit=rate_limit,
        proxy=proxy,
        impersonate=impersonate,
        js_runtime=js_runtime,
        extractor_args=merged_extractor_args,
        archive=archive,
        temp_dir=temp_dir,
    )


def offline_targets(root: Path, state: Path, selected: list[str] | None = None) -> list[ResolvedTarget]:
    """Discover only standard platform/target directories, without loading any runtime config."""
    root = root.expanduser().resolve(strict=True)
    state = state.expanduser().resolve()
    if state.is_relative_to(root) or (state / "biliyt.db").resolve().is_relative_to(root):
        raise ValueError("索引目录必须位于 downloads 之外")
    found: dict[str, ResolvedTarget] = {}
    for platform in Platform:
        base = root / platform.value
        if not base.is_dir():
            continue
        if base.resolve() != base:
            raise ValueError(f"平台目录不能是链接: {base.name}")
        for folder in sorted(base.iterdir()):
            key = folder.name
            if not folder.is_dir() or (selected and key not in selected):
                continue
            if folder.resolve() != folder or not re.fullmatch(r"[A-Za-z0-9._-]+", key):
                raise ValueError(f"非标准目标目录: {key}")
            if key in found:
                raise ValueError(f"跨平台目标 ID 重复: {key}")
            # Only the Bilibili UID is needed for legacy comments lacking up_uid.
            # The folder name need not have any relation to the creator's identity.
            source = ""
            profile = folder / "profile/profile.json"
            if platform == Platform.BILIBILI and profile.is_file():
                if not profile.resolve().is_relative_to(folder):
                    raise ValueError(f"目标主页路径越界: {key}")
                try:
                    data = json.loads(profile.read_bytes())
                    if isinstance(data, dict) and str(data.get("uid", "")).isdigit():
                        source = str(data["uid"])
                except (OSError, ValueError):
                    pass  # the rebuild reports the file error and keeps processing other data
            found[key] = ResolvedTarget(
                id=key, name=key, platform=platform, source=source, url="", enabled=False,
                download_dir=folder, state_dir=state, filename_template=PathsConfig().filename_template,
                media=MediaConfig(), filters=FilterConfig(), auth=AuthConfig(), rate_limit=RateLimitConfig(),
                proxy=None, impersonate=None, js_runtime=None, extractor_args={},
            )
    missing = set(selected or []) - found.keys()
    if missing:
        raise ValueError(f"目标目录不存在: {', '.join(sorted(missing))}")
    if not found:
        raise ValueError("未找到标准的 <平台>/<目标 ID> 目录，自定义布局请使用配置文件")
    return list(found.values())


def load_config(config_path: Path) -> tuple[AppConfig, Path]:
    """Load and validate YAML config file, returning (config, config_dir)."""
    resolved = config_path.expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"配置文件不存在: {resolved}")
    raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError("配置文件根节点必须是 YAML 映射对象")
    return AppConfig.model_validate(raw), resolved.parent
