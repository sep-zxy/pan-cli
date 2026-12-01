"""Curated sources registry, upstream PanSou sync, quality probing, and fast deduplicated add."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
import yaml
from pydantic import BaseModel, Field

from pan_cli.config import AppConfig
from pan_cli.core.normalizer import normalize_share_url
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import DriveType

ProbeFn = Callable[..., Awaitable[tuple[bool, list[DriveType], int, int]]]
_DEFAULT_PROBE_KEYWORDS = ("唐人街探案", "奥本海默")


class PluginSourceEntry(BaseModel):
    """Curated PanSou website plugin entry."""

    name: str
    enabled: bool = True
    tier: Literal["primary", "fallback"] = "primary"
    drives: list[DriveType] = Field(default_factory=list)
    quality_score: int = Field(default=50, ge=0, le=100)
    avg_ms: int = 0
    last_valid_count: int = 0
    last_checked_at: str | None = None
    origin: Literal["upstream", "custom"] = "upstream"
    compiled: bool = True


class ChannelSourceEntry(BaseModel):
    """Curated Telegram channel entry for PanSou fallback/search."""

    name: str
    enabled: bool = True
    drives: list[DriveType] = Field(default_factory=list)
    avg_ms: int = 0
    last_valid_count: int = 0
    last_checked_at: str | None = None
    origin: Literal["upstream", "custom"] = "upstream"


class CustomSiteEntry(BaseModel):
    """Curated standalone site slot entry (builtin, YAML, or custom Python)."""

    name: str
    domain_key: str
    kind: Literal["builtin", "yaml", "custom_py"] = "yaml"
    enabled: bool = True
    yaml_path: str | None = None
    origin: Literal["builtin", "custom"] = "custom"


class SourcesRegistry(BaseModel):
    """Persistent JSON registry of verified high-quality media sources."""

    version: int = 1
    upstream_repo: str = "fish2018/pansou"
    upstream_commit: str = ""
    last_synced_at: str | None = None
    ttl_hours: int = 168
    plugins: list[PluginSourceEntry] = Field(default_factory=list)
    channels: list[ChannelSourceEntry] = Field(default_factory=list)
    custom_sites: list[CustomSiteEntry] = Field(default_factory=list)

    def enabled_primary_plugins(self, limit: int = 12) -> list[str]:
        selected = [
            p.name
            for p in sorted(
                self.plugins, key=lambda x: (-x.quality_score, -x.last_valid_count, x.name)
            )
            if p.enabled and p.compiled and p.tier == "primary"
        ]
        return selected[:limit] if limit > 0 else selected

    def enabled_channels(self, limit: int = 0) -> list[str]:
        selected = [
            c.name
            for c in sorted(self.channels, key=lambda x: (-x.last_valid_count, x.name))
            if c.enabled
        ]
        return selected[:limit] if limit > 0 else selected


def canonical_domain_key(url_or_domain: str) -> str:
    """Normalize a URL or hostname into a deduplication key (e.g. 'cinemafan.org')."""
    raw = url_or_domain.strip()
    if not raw:
        return ""
    if "://" not in raw and not raw.startswith("//"):
        raw = f"https://{raw}"
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").casefold().strip(".")
    return host.removeprefix("www.")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def load_registry(path: Path) -> SourcesRegistry:
    """Load `SourcesRegistry` from disk, returning empty registry if missing."""
    if not path.is_file():
        return SourcesRegistry()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return SourcesRegistry.model_validate(raw)
    except Exception as exc:
        raise PanCliError(
            ErrorCode.CONFIG_ERROR,
            f"精选源注册表解析失败（{path}）：{exc}",
        ) from exc


def save_registry(registry: SourcesRegistry, path: Path) -> Path:
    """Atomically write `SourcesRegistry` JSON to disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(registry.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)
    return path


def is_registry_stale(registry: SourcesRegistry, *, max_age_hours: int | None = None) -> bool:
    """Return True if registry has never been synced or exceeds TTL."""
    if not registry.last_synced_at:
        return True
    try:
        synced_at = datetime.fromisoformat(registry.last_synced_at)
        if synced_at.tzinfo is None:
            synced_at = synced_at.replace(tzinfo=UTC)
    except ValueError:
        return True
    ttl = max_age_hours if max_age_hours is not None else registry.ttl_hours
    return datetime.now(UTC) - synced_at >= timedelta(hours=max(1, ttl))


def _parse_channels_from_compose(compose_text: str) -> list[str]:
    match = re.search(r"^\s*-\s*CHANNELS=([a-zA-Z0-9_,]+)\s*$", compose_text, re.MULTILINE)
    if not match:
        return []
    return [c.strip() for c in match.group(1).split(",") if c.strip()]


async def fetch_upstream_inventory(
    repo: str = "fish2018/pansou",
    *,
    client: httpx.AsyncClient | None = None,
    upstream_dir: Path | None = None,
) -> tuple[str, list[str], list[str]]:
    """Fetch upstream PanSou commit SHA, plugin names, and TG channels."""
    if upstream_dir is not None:
        plugin_dir = upstream_dir / "plugin"
        compose = upstream_dir / "docker-compose.yml"
        if not plugin_dir.is_dir():
            raise PanCliError(ErrorCode.CONFIG_ERROR, f"上游源码目录缺少 plugin/: {upstream_dir}")
        plugins = sorted(
            p.name for p in plugin_dir.iterdir() if p.is_dir() and not p.name.startswith(".")
        )
        channels = _parse_channels_from_compose(
            compose.read_text(encoding="utf-8") if compose.is_file() else ""
        )
        return "local", plugins, channels

    async def _query(http: httpx.AsyncClient) -> tuple[str, list[str], list[str]]:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "pan-cli-sync"}
        commit_resp, plugins_resp, compose_resp = await asyncio.gather(
            http.get(f"https://api.github.com/repos/{repo}/commits/main", headers=headers),
            http.get(f"https://api.github.com/repos/{repo}/contents/plugin", headers=headers),
            http.get(
                f"https://raw.githubusercontent.com/{repo}/main/docker-compose.yml",
                headers={"User-Agent": "pan-cli-sync"},
            ),
        )
        commit_resp.raise_for_status()
        plugins_resp.raise_for_status()
        compose_resp.raise_for_status()
        sha = str(commit_resp.json().get("sha") or "")
        plugins = sorted(
            str(item["name"])
            for item in plugins_resp.json()
            if isinstance(item, dict) and item.get("type") == "dir" and item.get("name")
        )
        channels = _parse_channels_from_compose(compose_resp.text)
        return sha, plugins, channels

    try:
        if client is not None:
            return await _query(client)
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as http:
            return await _query(http)
    except httpx.HTTPError as exc:
        raise PanCliError(
            ErrorCode.SLOT_ERROR,
            f"同步上游源项目 {repo} 失败：{exc}",
            retryable=True,
            hint="请检查 GitHub 网络连通性，或通过 --upstream-dir 指定本地上游目录。",
        ) from exc


async def _detect_compiled_plugins(config: AppConfig) -> set[str] | None:
    """Detect plugins compiled into local PanSou via pan_cli_plugins.go or health."""
    from pan_cli.slots.pansou import PanSouPrimarySlot

    slot = PanSouPrimarySlot(config)
    if not slot._uses_local_backend():
        return None
    for candidate in Path("build/pansou").rglob("pan_cli_plugins.go"):
        try:
            text = candidate.read_text(encoding="utf-8")
            imported = re.findall(r'"pansou/plugin/([^"]+)"', text)
            if imported:
                return {name.casefold() for name in imported}
        except OSError:
            pass
    return None


async def probe_pansou_source(
    config: AppConfig,
    *,
    kind: Literal["plugin", "channel"],
    name: str,
    keywords: list[str],
    timeout_sec: float = 8.0,
) -> tuple[bool, list[DriveType], int, int]:
    """Probe a PanSou plugin or TG channel and count valid Baidu/Quark share links."""
    from pan_cli.slots.pansou import PanSouPrimarySlot

    slot = PanSouPrimarySlot(config)
    drives_found: set[DriveType] = set()
    total_valid = 0
    total_ms = 0
    expected_source = name.casefold() if kind == "plugin" else f"tg:{name.casefold()}"

    with tempfile.TemporaryDirectory(prefix="pan_cli_single_probe_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        for kw in keywords:
            start = time.perf_counter()
            req: dict[str, Any] = {"kw": kw, "cloud_types": ["baidu", "quark"]}
            if kind == "plugin":
                req["src"] = "plugin"
                req["plugins"] = [name]
            else:
                req["src"] = "all"
                req["channels"] = [name]

            try:
                if slot._uses_local_backend():
                    payload = await slot._local_request(
                        {"operation": "search", **req}, timeout_sec, cache_dir=tmp_path
                    )
                else:
                    payload = await slot._remote_search(req, timeout_sec)
            except PanCliError:
                total_ms += int((time.perf_counter() - start) * 1000)
                continue

            total_ms += int((time.perf_counter() - start) * 1000)
            merged = (payload.get("data") or {}).get("merged_by_type") or {}
            if not isinstance(merged, dict):
                continue
            for drive in ("baidu", "quark"):
                for entry in merged.get(drive) or []:
                    if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                        continue
                    src = str(entry.get("source") or "").strip().removeprefix("plugin:").casefold()
                    if src and src != expected_source:
                        continue
                    try:
                        actual_drive, _, _, _ = normalize_share_url(
                            entry["url"],
                            entry.get("password")
                            if isinstance(entry.get("password"), str)
                            else None,
                        )
                    except ValueError:
                        continue
                    drives_found.add(actual_drive)
                    total_valid += 1

    avg_ms = total_ms // max(1, len(keywords))
    return total_valid > 0, sorted(drives_found), total_valid, avg_ms


async def _batch_probe_plugins(
    config: AppConfig,
    plugin_names: list[str],
    keywords: list[str],
    timeout_sec: float = 20.0,
) -> dict[str, tuple[list[DriveType], int, int]]:
    """Probe all compiled plugins in one isolated temp-cache batch call per keyword."""
    from pan_cli.slots.pansou import PanSouPrimarySlot

    if not plugin_names:
        return {}
    slot = PanSouPrimarySlot(config)
    drives_by_plugin: dict[str, set[DriveType]] = {p.casefold(): set() for p in plugin_names}
    counts_by_plugin: dict[str, int] = {p.casefold(): 0 for p in plugin_names}
    total_ms = 0

    with tempfile.TemporaryDirectory(prefix="pan_cli_probe_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        for kw in keywords:
            start = time.perf_counter()
            req = {
                "kw": kw,
                "cloud_types": ["baidu", "quark"],
                "src": "plugin",
                "plugins": plugin_names,
            }
            try:
                if slot._uses_local_backend():
                    payload = await slot._local_request(
                        {"operation": "search", **req}, timeout_sec, cache_dir=tmp_path
                    )
                else:
                    payload = await slot._remote_search(req, timeout_sec)
            except PanCliError:
                total_ms += int((time.perf_counter() - start) * 1000)
                continue

            total_ms += int((time.perf_counter() - start) * 1000)
            merged = (payload.get("data") or {}).get("merged_by_type") or {}
            if not isinstance(merged, dict):
                continue
            for drive in ("baidu", "quark"):
                for entry in merged.get(drive) or []:
                    if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                        continue
                    src = str(entry.get("source") or "").strip().removeprefix("plugin:").casefold()
                    if src not in counts_by_plugin:
                        continue
                    try:
                        actual_drive, _, _, _ = normalize_share_url(
                            entry["url"],
                            entry.get("password")
                            if isinstance(entry.get("password"), str)
                            else None,
                        )
                    except ValueError:
                        continue
                    drives_by_plugin[src].add(actual_drive)
                    counts_by_plugin[src] += 1

    avg_ms = total_ms // max(1, len(keywords))
    return {p: (sorted(drives_by_plugin[p]), counts_by_plugin[p], avg_ms) for p in counts_by_plugin}


async def _batch_probe_channels(
    config: AppConfig,
    channel_names: list[str],
    keywords: list[str],
    timeout_sec: float = 15.0,
) -> dict[str, tuple[list[DriveType], int, int]]:
    """Probe all TG channels in a single isolated PanSou batch call per keyword."""
    from pan_cli.slots.pansou import PanSouPrimarySlot

    if not channel_names:
        return {}
    slot = PanSouPrimarySlot(config)
    drives_by_channel: dict[str, set[DriveType]] = {c.casefold(): set() for c in channel_names}
    counts_by_channel: dict[str, int] = {c.casefold(): 0 for c in channel_names}
    total_ms = 0

    with tempfile.TemporaryDirectory(prefix="pan_cli_tg_probe_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        for kw in keywords:
            start = time.perf_counter()
            req = {
                "kw": kw,
                "cloud_types": ["baidu", "quark"],
                "src": "all",
                "channels": channel_names,
            }
            try:
                if slot._uses_local_backend():
                    payload = await slot._local_request(
                        {"operation": "search", **req}, timeout_sec, cache_dir=tmp_path
                    )
                else:
                    payload = await slot._remote_search(req, timeout_sec)
            except PanCliError:
                total_ms += int((time.perf_counter() - start) * 1000)
                continue

            total_ms += int((time.perf_counter() - start) * 1000)
            merged = (payload.get("data") or {}).get("merged_by_type") or {}
            if not isinstance(merged, dict):
                continue
            for drive in ("baidu", "quark"):
                for entry in merged.get(drive) or []:
                    if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                        continue
                    src = str(entry.get("source") or "").strip().casefold()
                    if not src.startswith("tg:"):
                        continue
                    ch_key = src.removeprefix("tg:")
                    if ch_key not in counts_by_channel:
                        continue
                    try:
                        actual_drive, _, _, _ = normalize_share_url(
                            entry["url"],
                            entry.get("password")
                            if isinstance(entry.get("password"), str)
                            else None,
                        )
                    except ValueError:
                        continue
                    drives_by_channel[ch_key].add(actual_drive)
                    counts_by_channel[ch_key] += 1

    avg_ms = total_ms // max(1, len(keywords))
    return {
        ch: (sorted(drives_by_channel[ch]), counts_by_channel[ch], avg_ms)
        for ch in counts_by_channel
    }


def _score_plugin(valid_count: int, drives: list[DriveType], avg_ms: int) -> int:
    if valid_count <= 0:
        return 0
    score = 50 + min(30, valid_count) + (10 if len(drives) >= 2 else 0)
    if avg_ms <= 2000:
        score += 10
    elif avg_ms <= 5000:
        score += 5
    return min(100, score)


async def sync_sources(
    config: AppConfig,
    *,
    registry_path: Path,
    plugins_dir: Path | str = "plugins",
    probe_keywords: list[str] | None = None,
    if_stale: bool = False,
    force_reprobe: bool = False,
    max_probes: int = 25,
    client: httpx.AsyncClient | None = None,
    upstream_dir: Path | None = None,
    probe_fn: ProbeFn | None = None,
) -> dict[str, Any]:
    """Sync upstream plugins & TG channels, deduplicate, probe quality, and persist JSON."""
    registry = load_registry(registry_path)
    if if_stale and not is_registry_stale(registry):
        return {
            "synced": False,
            "skipped": True,
            "reason": "registry_fresh",
            "registry_path": str(registry_path),
            "last_synced_at": registry.last_synced_at,
            "enabled_plugins": len(registry.enabled_primary_plugins()),
            "enabled_channels": len(registry.enabled_channels()),
        }

    keywords = probe_keywords or list(_DEFAULT_PROBE_KEYWORDS)
    sha, up_plugins, up_channels = await fetch_upstream_inventory(
        registry.upstream_repo, client=client, upstream_dir=upstream_dir
    )
    compiled_set = await _detect_compiled_plugins(config)
    probe = probe_fn or (
        lambda **kw: probe_pansou_source(
            config,
            kind=kw["kind"],
            name=kw["name"],
            keywords=kw["keywords"],
        )
    )

    plugin_map = {p.name.casefold(): p for p in registry.plugins}
    channel_map = {c.name.casefold(): c for c in registry.channels}
    added_plugins: list[str] = []
    added_channels: list[str] = []
    uncompiled: list[str] = []

    for name in up_plugins:
        key = name.casefold()
        is_compiled = True if compiled_set is None else (key in compiled_set)
        if not is_compiled:
            uncompiled.append(name)
        if key not in plugin_map:
            entry = PluginSourceEntry(name=name, enabled=False, compiled=is_compiled)
            plugin_map[key] = entry
            registry.plugins.append(entry)
            added_plugins.append(name)
        else:
            plugin_map[key].compiled = is_compiled

    for name in up_channels:
        clean_name = name.lstrip("@").strip()
        key = clean_name.casefold()
        if key and key not in channel_map:
            entry = ChannelSourceEntry(name=clean_name, enabled=False)
            channel_map[key] = entry
            registry.channels.append(entry)
            added_channels.append(clean_name)

    probed_count = 0
    now = _now_iso()
    probe_limit = max_probes if max_probes > 0 else 10**9

    plugins_to_probe = [
        p for p in registry.plugins if p.compiled and (force_reprobe or p.last_checked_at is None)
    ][:probe_limit]
    channels_to_probe = [c for c in registry.channels if force_reprobe or c.last_checked_at is None]

    sem = asyncio.Semaphore(6)

    async def _run_plugin_probe(entry: PluginSourceEntry) -> None:
        async with sem:
            ok, drives, valid_count, avg_ms = await probe(
                kind="plugin", name=entry.name, keywords=keywords
            )
        entry.last_checked_at = now
        entry.drives = drives
        entry.last_valid_count = valid_count
        entry.avg_ms = avg_ms
        entry.enabled = ok and valid_count > 0
        entry.quality_score = _score_plugin(valid_count, drives, avg_ms)

    if plugins_to_probe:
        if probe_fn is not None:
            await asyncio.gather(*(_run_plugin_probe(p) for p in plugins_to_probe))
            probed_count += len(plugins_to_probe)
        else:
            batch_plugin_results = await _batch_probe_plugins(
                config, [p.name for p in plugins_to_probe], keywords
            )
            for p in plugins_to_probe:
                drives, valid_count, avg_ms = batch_plugin_results.get(
                    p.name.casefold(), ([], 0, 0)
                )
                p.last_checked_at = now
                p.drives = drives
                p.last_valid_count = valid_count
                p.avg_ms = avg_ms
                p.enabled = valid_count > 0
                p.quality_score = _score_plugin(valid_count, drives, avg_ms)
            probed_count += len(plugins_to_probe)

    if channels_to_probe:
        if probe_fn is not None:
            for c in channels_to_probe[:probe_limit]:
                ok, drives, valid_count, avg_ms = await probe(
                    kind="channel", name=c.name, keywords=keywords
                )
                c.last_checked_at = now
                c.drives = drives
                c.last_valid_count = valid_count
                c.avg_ms = avg_ms
                c.enabled = ok and valid_count > 0
                probed_count += 1
        else:
            batch_results = await _batch_probe_channels(
                config, [c.name for c in channels_to_probe], keywords
            )
            for c in channels_to_probe:
                drives, valid_count, avg_ms = batch_results.get(c.name.casefold(), ([], 0, 0))
                c.last_checked_at = now
                c.drives = drives
                c.last_valid_count = valid_count
                c.avg_ms = avg_ms
                c.enabled = valid_count > 0
            probed_count += len(channels_to_probe)

    # Also register any YAML sites currently in plugins/yaml/ if absent
    _sync_local_yaml_sites(registry, Path(plugins_dir))

    registry.upstream_commit = sha or registry.upstream_commit
    registry.last_synced_at = now
    save_registry(registry, registry_path)
    return {
        "synced": True,
        "skipped": False,
        "registry_path": str(registry_path),
        "upstream_commit": registry.upstream_commit,
        "added_plugins": added_plugins,
        "added_channels": added_channels,
        "probed": probed_count,
        "enabled_plugins": registry.enabled_primary_plugins(),
        "enabled_channels": registry.enabled_channels(),
        "uncompiled_plugins": uncompiled,
    }


def _sync_local_yaml_sites(registry: SourcesRegistry, plugins_dir: Path) -> None:
    existing_domains = {s.domain_key for s in registry.custom_sites if s.domain_key}
    existing_names = {s.name.casefold() for s in registry.custom_sites}
    yaml_dir = plugins_dir / "yaml"
    if not yaml_dir.is_dir():
        return
    for yaml_file in sorted(yaml_dir.glob("*.yaml")):
        try:
            raw = yaml.safe_load(yaml_file.read_text(encoding="utf-8")) or {}
        except Exception:
            continue
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        name = str(raw["name"])
        domains = raw.get("domains") or []
        domain_key = canonical_domain_key(str(domains[0])) if domains else ""
        if name.casefold() in existing_names or (domain_key and domain_key in existing_domains):
            continue
        registry.custom_sites.append(
            CustomSiteEntry(
                name=name,
                domain_key=domain_key or name.casefold(),
                kind="yaml",
                enabled=bool(raw.get("enabled", False)),
                yaml_path=str(yaml_file.as_posix()),
                origin="custom",
            )
        )
        existing_names.add(name.casefold())
        if domain_key:
            existing_domains.add(domain_key)


async def add_source(
    config: AppConfig,
    *,
    kind: Literal["plugin", "channel", "site"],
    name: str,
    registry_path: Path,
    plugins_dir: Path | str = "plugins",
    domain: str | None = None,
    search_url: str | None = None,
    mode: Literal["html", "json"] = "html",
    item_selector: str | None = None,
    title_selector: str | None = None,
    detail_url_selector: str | None = None,
    content_selector: str | None = None,
    items_path: str | None = None,
    title_field: str | None = None,
    url_field: str | None = None,
    passcode_field: str | None = None,
    probe: bool = True,
    probe_keyword: str = "唐人街探案",
    probe_fn: ProbeFn | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Deduplicate and add a new plugin, TG channel, or YAML site to the curated registry."""
    clean_name = name.strip().lstrip("@")
    if not clean_name:
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, "源名称不能为空。")

    registry = load_registry(registry_path)
    plugins_path = Path(plugins_dir)
    _sync_local_yaml_sites(registry, plugins_path)

    if kind == "plugin":
        for existing in registry.plugins:
            if existing.name.casefold() == clean_name.casefold():
                return {"added": False, "duplicate": True, "kind": kind, "name": existing.name}
        probe_callable = probe_fn or (
            lambda **kw: probe_pansou_source(
                config, kind="plugin", name=kw["name"], keywords=kw["keywords"]
            )
        )
        drives: list[DriveType] = []
        valid_count = 0
        avg_ms = 0
        if probe:
            ok, drives, valid_count, avg_ms = await probe_callable(
                kind="plugin", name=clean_name, keywords=[probe_keyword]
            )
            if not ok:
                raise PanCliError(
                    ErrorCode.SLOT_ERROR,
                    f"插件 {clean_name} 探测未返回有效百度/夸克网盘链接，已拒绝收录。",
                )
        entry = PluginSourceEntry(
            name=clean_name,
            enabled=True,
            tier="primary",
            drives=drives,
            quality_score=_score_plugin(max(1, valid_count), drives, avg_ms),
            avg_ms=avg_ms,
            last_valid_count=valid_count,
            last_checked_at=_now_iso() if probe else None,
            origin="custom",
        )
        registry.plugins.append(entry)
        save_registry(registry, registry_path)
        return {"added": True, "duplicate": False, "kind": kind, "entry": entry.model_dump()}

    if kind == "channel":
        for existing in registry.channels:
            if existing.name.casefold() == clean_name.casefold():
                return {"added": False, "duplicate": True, "kind": kind, "name": existing.name}
        probe_callable = probe_fn or (
            lambda **kw: probe_pansou_source(
                config, kind="channel", name=kw["name"], keywords=kw["keywords"]
            )
        )
        drives = []
        valid_count = 0
        avg_ms = 0
        if probe:
            ok, drives, valid_count, avg_ms = await probe_callable(
                kind="channel", name=clean_name, keywords=[probe_keyword]
            )
            if not ok:
                raise PanCliError(
                    ErrorCode.SLOT_ERROR,
                    f"TG 频道 {clean_name} 探测未返回有效百度/夸克网盘链接，已拒绝收录。",
                )
        entry = ChannelSourceEntry(
            name=clean_name,
            enabled=True,
            drives=drives,
            avg_ms=avg_ms,
            last_valid_count=valid_count,
            last_checked_at=_now_iso() if probe else None,
            origin="custom",
        )
        registry.channels.append(entry)
        save_registry(registry, registry_path)
        return {"added": True, "duplicate": False, "kind": kind, "entry": entry.model_dump()}

    # kind == "site"
    if not domain or not search_url:
        raise PanCliError(
            ErrorCode.INVALID_ARGUMENT, "新增站点源必须提供 --domain 和 --search-url。"
        )
    domain_key = canonical_domain_key(domain)
    if not domain_key:
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, f"无效站点域名：{domain}")

    for site in registry.custom_sites:
        if site.name.casefold() == clean_name.casefold() or site.domain_key == domain_key:
            return {
                "added": False,
                "duplicate": True,
                "kind": kind,
                "name": site.name,
                "domain_key": site.domain_key,
            }

    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", clean_name).strip("_").lower() or "site"
    yaml_file = plugins_path / "yaml" / f"{slug}.yaml"
    yaml_file.parent.mkdir(parents=True, exist_ok=True)
    search_section: dict[str, Any] = {"url": search_url, "method": "GET"}
    if mode == "json":
        search_section.update(
            {
                "mode": "json",
                "items_path": items_path or "data",
                "title_field": title_field or "title",
                "url_field": url_field or "url",
                "passcode_field": passcode_field,
            }
        )
        detail_section: dict[str, Any] = {"content_selector": "body", "custom_link_regex": None}
    else:
        search_section.update(
            {
                "mode": "html",
                "item_selector": item_selector or ".movie-list .item",
                "title_selector": title_selector or "a::text",
                "detail_url_selector": detail_url_selector or "a::attr(href)",
                "max_details": 5,
            }
        )
        detail_section = {
            "content_selector": content_selector or "body",
            "custom_link_regex": None,
        }

    payload = {
        "name": clean_name,
        "enabled": True,
        "priority": 75,
        "use_proxy": False,
        "domains": [domain.rstrip("/")],
        "search": search_section,
        "detail": detail_section,
    }
    yaml_file.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    from pan_cli.slots.yaml_slot import YamlSearchSlot

    try:
        slot = YamlSearchSlot(yaml_file, config, client=client)
        if probe:
            try:
                results = await slot.search(probe_keyword, limit=5)
            except httpx.HTTPError as exc:
                raise PanCliError(
                    ErrorCode.SLOT_ERROR, f"站点 {clean_name} 探测失败：{exc}"
                ) from exc
            if not results:
                raise PanCliError(
                    ErrorCode.SLOT_ERROR,
                    f"站点 {clean_name} 探测未返回有效百度/夸克链接，已回滚。",
                )
    except Exception:
        yaml_file.unlink(missing_ok=True)
        raise

    site_entry = CustomSiteEntry(
        name=clean_name,
        domain_key=domain_key,
        kind="yaml",
        enabled=True,
        yaml_path=str(yaml_file.as_posix()),
        origin="custom",
    )
    registry.custom_sites.append(site_entry)
    save_registry(registry, registry_path)
    return {
        "added": True,
        "duplicate": False,
        "kind": kind,
        "entry": site_entry.model_dump(),
    }


def set_source_enabled(
    name: str,
    *,
    enabled: bool,
    registry_path: Path,
) -> dict[str, Any]:
    """Enable or disable a curated plugin, channel, or custom site by name."""
    registry = load_registry(registry_path)
    key = name.strip().lstrip("@").casefold()
    updated: list[str] = []
    for collection in (registry.plugins, registry.channels, registry.custom_sites):
        for entry in collection:
            if entry.name.casefold() == key:
                entry.enabled = enabled
                updated.append(entry.name)
    if not updated:
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, f"未在精选源清单中找到：{name}")
    save_registry(registry, registry_path)
    return {"name": name, "enabled": enabled, "updated": updated}
