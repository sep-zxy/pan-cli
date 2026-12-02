"""Persistent stdio JSON-lines worker for zero-cold-start integration calls."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import Any

from pan_cli import commands, sources
from pan_cli.config import AppConfig, load_config
from pan_cli.drives.base import DriveAdapter
from pan_cli.drives.quark_web import QuarkDriveAdapter
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import CliEnvelope, DriveType, EnvelopeMeta, ErrorDetail

logger = logging.getLogger("pan_cli")


class _WorkerState:
    def __init__(self, initial_config: str | None) -> None:
        self.default_config = initial_config
        self._cache: dict[str | None, tuple[AppConfig, dict[DriveType, DriveAdapter]]] = {}
        self._stack = AsyncExitStack()

    async def __aenter__(self) -> _WorkerState:
        await self._stack.__aenter__()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self._stack.aclose()

    async def runtime(
        self, config_path: str | None
    ) -> tuple[AppConfig, dict[DriveType, DriveAdapter]]:
        key = config_path if config_path is not None else self.default_config
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        cfg = load_config(key)
        adapters = commands.build_default_adapters(cfg)
        for adapter in adapters.values():
            if isinstance(adapter, QuarkDriveAdapter):
                await self._stack.enter_async_context(adapter.client_scope())
        self._cache[key] = (cfg, adapters)
        return cfg, adapters


async def _dispatch_command(
    state: _WorkerState, command: str, args: dict[str, Any], config_path: str | None
) -> tuple[Any, EnvelopeMeta]:
    if command == "ping":
        return {"ready": True}, EnvelopeMeta()

    cfg, adapters = await state.runtime(config_path)
    if command == "search":
        return await commands.handle_search(
            cfg,
            keyword=args.get("keyword"),
            more_session_id=args.get("more"),
            aliases=args.get("aliases"),
            media_type=args.get("type", "all"),
            drive=args.get("drive", "all"),
            limit=int(args.get("limit", 10)),
            fallback=bool(args.get("fallback", False)),
            slot_names=args.get("slots"),
            adapters=adapters,
        )
    if command == "inspect":
        return await commands.handle_inspect(
            cfg,
            candidate_id=str(args.get("candidate_id") or ""),
            session_id=args.get("session"),
            sub_dir=args.get("dir"),
            adapters=adapters,
        )
    if command == "save":
        return await commands.handle_save(
            cfg,
            candidate_id=str(args.get("candidate_id") or ""),
            dest=args.get("dest"),
            session_id=args.get("session"),
            fsids=args.get("fsids"),
            clean=bool(args.get("clean", False)),
            rename=args.get("rename"),
            dry_run=bool(args.get("dry_run", False)),
            adapters=adapters,
        )
    if command == "ls":
        return await commands.handle_ls(
            cfg,
            drive=args.get("drive"),
            path=args.get("path"),
            adapters=adapters,
        )
    if command == "doctor":
        return await commands.handle_doctor(cfg, adapters=adapters)
    if command == "sources sync":
        result = await sources.sync_sources(
            cfg,
            registry_path=cfg.resolved_sources_registry_path(for_write=True),
            probe_keywords=args.get("probe_keywords"),
            if_stale=bool(args.get("if_stale", False)),
            force_reprobe=bool(args.get("force", False)),
            max_probes=int(args.get("max_probes", 25)),
            upstream_dir=Path(args["upstream_dir"]) if args.get("upstream_dir") else None,
        )
        return result, EnvelopeMeta()
    if command == "sources list":
        reg_path = cfg.resolved_sources_registry_path()
        registry = sources.load_registry(reg_path)
        return {
            "registry_path": str(reg_path),
            "stale": sources.is_registry_stale(registry),
            "last_synced_at": registry.last_synced_at,
            "upstream_commit": registry.upstream_commit,
            "enabled_primary_plugins": registry.enabled_primary_plugins(),
            "enabled_channels": registry.enabled_channels(),
        }, EnvelopeMeta()

    raise PanCliError(ErrorCode.INVALID_ARGUMENT, f"不支持的 worker 命令: {command}")


async def _handle_line(state: _WorkerState, raw_line: str) -> dict[str, Any]:
    req_id: Any = None
    command = "unknown"
    start = time.perf_counter()
    try:
        payload = json.loads(raw_line)
        if not isinstance(payload, dict):
            raise PanCliError(ErrorCode.INVALID_ARGUMENT, "worker 请求必须是 JSON 对象。")
        req_id = payload.get("id")
        command = str(payload.get("command") or "")
        args = payload.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise PanCliError(ErrorCode.INVALID_ARGUMENT, "worker 请求 args 必须是对象。")
        config_path = payload.get("config")
        if config_path is not None and not isinstance(config_path, str):
            raise PanCliError(ErrorCode.INVALID_ARGUMENT, "worker 请求 config 必须是字符串。")
        data, meta = await _dispatch_command(state, command, args, config_path)
        meta.elapsed_ms = int((time.perf_counter() - start) * 1000)
        envelope = CliEnvelope(ok=True, command=command, data=data, error=None, meta=meta)
    except PanCliError as exc:
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        envelope = CliEnvelope(
            ok=False,
            command=command,
            data=None,
            error=ErrorDetail(
                code=exc.code.value,
                message=exc.message,
                retryable=exc.retryable,
                hint=exc.hint,
            ),
            meta=EnvelopeMeta(elapsed_ms=elapsed_ms),
        )
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        logger.exception("Unhandled error in worker command %s", command)
        envelope = CliEnvelope(
            ok=False,
            command=command,
            data=None,
            error=ErrorDetail(
                code=ErrorCode.INTERNAL_ERROR.value,
                message=str(exc) or exc.__class__.__name__,
                retryable=False,
            ),
            meta=EnvelopeMeta(elapsed_ms=elapsed_ms),
        )
    return {"id": req_id, "envelope": envelope.model_dump(mode="json")}


async def _serve_stdio(config_path: str | None) -> None:
    async with _WorkerState(config_path) as state:
        # Pre-warm default config/adapters if readable so first call is instant.
        with suppress(PanCliError):
            await state.runtime(None)
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue
            response = await _handle_line(state, stripped)
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def run_worker(config_path: str | None = None) -> None:
    """Run persistent stdio JSON-lines worker until stdin EOF."""
    asyncio.run(_serve_stdio(config_path))
