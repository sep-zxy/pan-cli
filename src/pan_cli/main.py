"""Typer CLI entry point with global JSON envelope and stderr-only logging."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from importlib.metadata import version
from typing import Any

import typer

from pan_cli import commands
from pan_cli.config import AppConfig, load_config
from pan_cli.drives.baidu_bdpan import BaiduDriveAdapter
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import CliEnvelope, DriveFilter, EnvelopeMeta, ErrorDetail

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("pan_cli")

app = typer.Typer(
    name="pan-cli",
    help="Agent-first aggregated media search and cloud drive transfer CLI.",
    add_completion=False,
    pretty_exceptions_enable=False,
    no_args_is_help=True,
)


def _show_version(value: bool) -> None:
    if value:
        typer.echo(f"pan-cli {version('pan-cli')}")
        raise typer.Exit()


@app.callback()
def app_options(
    show_version: bool = typer.Option(
        False, "--version", is_eager=True, callback=_show_version, help="显示版本。"
    ),
) -> None:
    """聚合搜索和管理网盘资源。"""
    del show_version


def emit_envelope(envelope: CliEnvelope) -> None:
    """Write strict JSON envelope to stdout."""
    typer.echo(envelope.model_dump_json(indent=2))


def execute_json_command(
    command_name: str,
    config_path: str | None,
    coro_factory: Callable[[AppConfig], Awaitable[tuple[Any, EnvelopeMeta]]],
) -> None:
    """Run an async command and enforce strict JSON envelope output on success or failure."""
    start = time.perf_counter()
    try:
        config = load_config(config_path)
        data, meta = asyncio.run(coro_factory(config))
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        meta.elapsed_ms = elapsed_ms
        emit_envelope(
            CliEnvelope(
                ok=True,
                command=command_name,
                data=data,
                error=None,
                meta=meta,
            )
        )
    except PanCliError as exc:
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        emit_envelope(
            CliEnvelope(
                ok=False,
                command=command_name,
                data=None,
                error=ErrorDetail(
                    code=exc.code.value,
                    message=exc.message,
                    retryable=exc.retryable,
                    hint=exc.hint,
                ),
                meta=EnvelopeMeta(elapsed_ms=elapsed_ms),
            )
        )
        raise typer.Exit(code=1) from None
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        logger.exception("Unhandled error during command %s", command_name)
        emit_envelope(
            CliEnvelope(
                ok=False,
                command=command_name,
                data=None,
                error=ErrorDetail(
                    code=ErrorCode.INTERNAL_ERROR.value,
                    message=str(exc) or exc.__class__.__name__,
                    retryable=False,
                ),
                meta=EnvelopeMeta(elapsed_ms=elapsed_ms),
            )
        )
        raise typer.Exit(code=1) from None


@app.command("search")
def search_cmd(
    keyword: str | None = typer.Argument(None, help="影视搜索关键词（与 --more 二选一）"),
    more: str | None = typer.Option(None, "--more", help="继续验活指定会话的待检队列"),
    drive: DriveFilter = typer.Option("all", "--drive", help="目标网盘过滤: all|baidu|quark"),
    limit: int = typer.Option(8, "--limit", min=1, max=30, help="单次验活数量上限"),
    fallback: bool = typer.Option(False, "--fallback", help="强制触发 PanSou 全量兜底"),
    slots: str | None = typer.Option(None, "--slots", help="逗号分隔的指定插槽名"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """并发检索精选源、四级漏斗验活并缓存会话。"""
    del json_output
    slot_names = [s.strip() for s in slots.split(",") if s.strip()] if slots else None
    execute_json_command(
        "search",
        config,
        lambda cfg: commands.handle_search(
            cfg,
            keyword=keyword,
            more_session_id=more,
            drive=drive,
            limit=limit,
            fallback=fallback,
            slot_names=slot_names,
        ),
    )


@app.command("inspect")
def inspect_cmd(
    candidate_id: str = typer.Argument(..., help="候选短 ID（如 c1）"),
    session: str | None = typer.Option(None, "--session", help="会话 ID（默认取最近会话）"),
    dir_path: str | None = typer.Option(None, "--dir", help="钻取的子目录路径"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """钻取候选资源子目录文件清单。"""
    del json_output
    execute_json_command(
        "inspect",
        config,
        lambda cfg: commands.handle_inspect(
            cfg,
            candidate_id=candidate_id,
            session_id=session,
            sub_dir=dir_path,
        ),
    )


@app.command("save")
def save_cmd(
    candidate_id: str = typer.Argument(..., help="候选短 ID（如 c1）"),
    dest: str | None = typer.Option(None, "--dest", help="网盘目标目录"),
    session: str | None = typer.Option(None, "--session", help="会话 ID（默认取最近会话）"),
    fsids: str | None = typer.Option(None, "--fsids", help="逗号分隔的选定文件 fsid"),
    clean: bool = typer.Option(False, "--clean", help="转存后清理广告垃圾文件"),
    rename: str | None = typer.Option(None, "--rename", help="转存后按 TMDB 规范重命名"),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅预演不执行实际写入"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """将候选资源转存至指定网盘目录并可选执行爆米花后处理。"""
    del json_output
    fsid_list = [f.strip() for f in fsids.split(",") if f.strip()] if fsids else None
    execute_json_command(
        "save",
        config,
        lambda cfg: commands.handle_save(
            cfg,
            candidate_id=candidate_id,
            dest=dest,
            session_id=session,
            fsids=fsid_list,
            clean=clean,
            rename=rename,
            dry_run=dry_run,
        ),
    )


@app.command("ls")
def ls_cmd(
    drive: str | None = typer.Option(None, "--drive", help="目标网盘: baidu|quark"),
    path: str | None = typer.Option(None, "--path", help="网盘目录路径"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """列出指定网盘目录内容。"""
    del json_output
    execute_json_command(
        "ls",
        config,
        lambda cfg: commands.handle_ls(cfg, drive=drive, path=path),
    )


@app.command("doctor")
def doctor_cmd(
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """检查 PanSou、双网盘凭证与各插槽健康状态。"""
    del json_output
    execute_json_command(
        "doctor",
        config,
        lambda cfg: commands.handle_doctor(cfg),
    )


@app.command("auth")
def auth_cmd(
    drive: str = typer.Argument(..., help="待授权网盘，目前支持 baidu。"),
    confirmed: bool = typer.Option(False, "--confirmed", help="当前授权已获得用户明确同意。"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封。"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """检查或继续百度网盘的官方授权。"""
    del json_output

    async def authorize(cfg: AppConfig) -> tuple[dict, EnvelopeMeta]:
        if drive != "baidu" or not cfg.drives.baidu.enabled:
            raise PanCliError(ErrorCode.INVALID_ARGUMENT, "请选择已启用的 baidu 网盘。")
        result = await BaiduDriveAdapter(cfg.drives.baidu).authorize(confirmed=confirmed)
        return result, EnvelopeMeta()

    execute_json_command("auth", config, authorize)


if __name__ == "__main__":
    app()
