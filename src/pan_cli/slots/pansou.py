"""PanSou slots with local subprocess and HTTP backends."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx

from pan_cli.config import AppConfig
from pan_cli.core.normalizer import normalize_share_url
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.runtime import runtime_cache_dir
from pan_cli.slots.base import RawCandidate, SearchSlot
from pan_cli.slots.loader import build_slot_http_client
from pan_cli.sources import load_registry


def _bundled_binary() -> Path:
    override = os.environ.get("PAN_CLI_PANSOU_BINARY")
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise PanCliError(ErrorCode.CONFIG_ERROR, "PAN_CLI_PANSOU_BINARY 必须是绝对路径。")
        return path
    name = "pan-cli-pansou.exe" if os.name == "nt" else "pan-cli-pansou"
    adjacent = Path(sys.executable).with_name(name)
    if adjacent.is_file():
        return adjacent
    return Path(__file__).resolve().parents[3] / "build" / "pansou" / name


class _PanSouSlot(SearchSlot):
    _client: httpx.AsyncClient | None
    config: AppConfig

    def _uses_local_backend(self) -> bool:
        settings = self.config.pansou
        return self._client is None and (
            "base_url" not in settings.model_fields_set or not settings.base_url.strip()
        )

    async def _local_request(
        self, request: dict, timeout: float, *, cache_dir: Path | None = None
    ) -> dict:
        binary = _bundled_binary()
        env = {
            name: os.environ[name]
            for name in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR")
            if name in os.environ
        }
        env["PLUGIN_BACKFILL_ENABLED"] = "false"
        env["TG_BACKFILL_ENABLED"] = "false"
        if self.use_proxy and self.config.network.proxy_url:
            env["PROXY"] = self.config.network.proxy_url
        process = None
        try:
            workdir = cache_dir if cache_dir is not None else runtime_cache_dir() / "pansou"
            workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            env["CACHE_PATH"] = str(workdir / "cache")
            async with asyncio.timeout(timeout):
                process = await asyncio.create_subprocess_exec(
                    str(binary),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    cwd=workdir,
                    env=env,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                stdout, _ = await process.communicate(json.dumps(request).encode("utf-8"))
        except TimeoutError as exc:
            raise PanCliError(
                ErrorCode.PANSOU_UNREACHABLE, "本地 PanSou 执行超时。", retryable=True
            ) from exc
        except OSError as exc:
            raise PanCliError(
                ErrorCode.PANSOU_UNREACHABLE,
                f"无法启动本地 PanSou：{binary}。请构建本地程序或检查配置。",
            ) from exc
        finally:
            if process is not None and process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()
        if process.returncode != 0:
            raise PanCliError(ErrorCode.SLOT_ERROR, f"本地 PanSou 退出码为 {process.returncode}。")
        try:
            payload = json.loads(stdout)
        except (ValueError, UnicodeError) as exc:
            raise PanCliError(ErrorCode.SLOT_ERROR, "本地 PanSou 响应不是有效 JSON。") from exc
        if not isinstance(payload, dict) or payload.get("code") != 0:
            detail = payload.get("message") if isinstance(payload, dict) else None
            raise PanCliError(
                ErrorCode.SLOT_ERROR, f"本地 PanSou 响应失败：{detail or '无效响应'}。"
            )
        return payload

    @asynccontextmanager
    async def _http_client(self):
        if self._client is not None:
            yield self._client
        else:
            async with build_slot_http_client(self.config, use_proxy=self.use_proxy) as client:
                yield client

    def _resolved_primary_plugins(self) -> list[str]:
        if "primary_plugins" not in self.config.pansou.model_fields_set:
            registry_path = self.config.resolved_sources_registry_path()
            if registry_path.is_file():
                plugins = load_registry(registry_path).enabled_primary_plugins()
                if plugins:
                    return plugins
        return list(self.config.pansou.primary_plugins)

    def _resolved_fallback_channels(self) -> list[str] | None:
        registry_path = self.config.resolved_sources_registry_path()
        if registry_path.is_file():
            channels = load_registry(registry_path).enabled_channels(
                self.config.pansou.tg_channel_limit
            )
            if channels:
                return channels
        return None

    async def search(self, keyword: str, limit: int = 20) -> list[RawCandidate]:
        if limit <= 0:
            return []
        body: dict = {"kw": keyword, "cloud_types": ["baidu", "quark"]}
        timeout = self.config.network.default_timeout_sec
        if self.tier == "primary":
            plugins = self._resolved_primary_plugins()
            if not plugins:
                raise PanCliError(ErrorCode.CONFIG_ERROR, "PanSou 主搜必须至少配置一个插件。")
            # 有精选 TG 频道时用 src=all 让频道和插件一起进主搜层，不再等到兜底才查 TG。
            channels = self._resolved_fallback_channels()
            body["src"] = "all" if channels else "plugin"
            body["plugins"] = plugins
            if channels:
                body["channels"] = channels
        else:
            timeout = self.config.pansou.fallback_timeout_sec
            if channels := self._resolved_fallback_channels():
                body["channels"] = channels
        if self._uses_local_backend():
            payload = await self._local_request(
                {"src": "all", **body, "operation": "search"}, timeout
            )
        else:
            payload = await self._remote_search(body, timeout)
        return self._parse_candidates(payload, keyword, limit)

    async def _remote_search(self, body: dict, timeout: float) -> dict:
        api_key = self.config.secrets.pansou_api_key
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        url = f"{self.config.pansou.base_url.rstrip('/')}/api/search"
        try:
            async with self._http_client() as client:
                response = await client.post(url, json=body, headers=headers, timeout=timeout)
            response.raise_for_status()
            payload = response.json()
        except httpx.RequestError as exc:
            raise PanCliError(
                ErrorCode.PANSOU_UNREACHABLE, f"无法连接 PanSou：{url}", retryable=True
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise PanCliError(
                ErrorCode.SLOT_ERROR, f"PanSou 搜索返回 HTTP {exc.response.status_code}。"
            ) from exc
        except ValueError as exc:
            raise PanCliError(ErrorCode.SLOT_ERROR, "PanSou 搜索响应不是有效 JSON。") from exc
        return payload

    @staticmethod
    def _parse_candidates(payload: dict, keyword: str, limit: int) -> list[RawCandidate]:
        if not isinstance(payload, dict) or payload.get("code", 0) not in (0, 200):
            raise PanCliError(ErrorCode.SLOT_ERROR, "PanSou 搜索返回错误状态。")
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            raise PanCliError(ErrorCode.SLOT_ERROR, "PanSou 搜索响应结构无效。")
        merged = data.get("merged_by_type") or {}
        if not isinstance(merged, dict):
            raise PanCliError(ErrorCode.SLOT_ERROR, "PanSou 网盘结果结构无效。")

        needle = re.sub(r"[\W_]", "", keyword.casefold())
        results = []
        for drive in ("baidu", "quark"):
            entries = merged.get(drive) or []
            if not isinstance(entries, list):
                raise PanCliError(ErrorCode.SLOT_ERROR, "PanSou 网盘结果应为列表。")
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                    continue
                url = entry["url"]
                password = entry.get("password")
                try:
                    actual_drive, _, _, passcode = normalize_share_url(
                        url, password if isinstance(password, str) else None
                    )
                except ValueError:
                    continue
                if actual_drive != drive:
                    continue
                source = str(entry.get("source") or "unknown").strip().removeprefix("plugin:")
                prefix = "pansou:tg" if source.startswith("tg:") else f"pansou:{source}"
                note = entry.get("note") or entry.get("title")
                title = note.strip() if isinstance(note, str) and note.strip() else keyword
                if needle and needle not in re.sub(r"[\W_]", "", title.casefold()):
                    continue
                results.append(
                    RawCandidate(
                        source=prefix,
                        source_title=title,
                        share_url=url,
                        passcode=passcode,
                        drive_type=actual_drive,
                    )
                )
                if len(results) == limit:
                    return results
        return results

    async def health_check(self) -> tuple[bool, str]:
        if self._uses_local_backend():
            try:
                payload = await self._local_request(
                    {"operation": "health", "plugins": self.config.pansou.primary_plugins},
                    self.config.network.default_timeout_sec,
                )
                data = payload.get("data")
                count = data.get("plugins") if isinstance(data, dict) else None
                if type(count) is not int or count <= 0:
                    return False, "本地 PanSou 未返回有效的插件数。"
            except PanCliError as exc:
                return False, str(exc)
            return True, f"本地 PanSou 已加载 {count} 个插件"
        base_url = self.config.pansou.base_url
        try:
            async with self._http_client() as client:
                response = await client.get(f"{base_url.rstrip('/')}/api/health")
                response.raise_for_status()
        except httpx.HTTPError as exc:
            return False, str(exc)
        return True, base_url


class PanSouPrimarySlot(_PanSouSlot):
    """Tier 1 PanSou slot scoped to primary_plugins (e.g. qiwei, quarktv)."""

    name = "pansou_primary"
    tier = "primary"

    def __init__(
        self,
        config: AppConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        slot_cfg = config.slots.get("pansou_primary")
        self.priority = slot_cfg.priority if slot_cfg else 90
        self.use_proxy = slot_cfg.use_proxy if slot_cfg else False
        self._client = client


class PanSouFallbackSlot(_PanSouSlot):
    """Tier 2 PanSou fallback slot with unrestricted plugins and TG channels."""

    name = "pansou_fallback"
    tier = "fallback"
    priority = 10

    def __init__(
        self,
        config: AppConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        slot_cfg = config.slots.get(self.name)
        if slot_cfg is not None:
            self.priority = slot_cfg.priority
            self.use_proxy = slot_cfg.use_proxy
        self._client = client
