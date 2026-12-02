"""Typer CLI entry point with global JSON envelope and stderr-only logging."""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from collections.abc import Awaitable, Callable
from importlib.metadata import version
from pathlib import Path
from typing import Any, Literal

import typer

from pan_cli import commands, sources, worker
from pan_cli.config import AppConfig, load_config
from pan_cli.drives.baidu_bdpan import BaiduDriveAdapter
from pan_cli.drives.quark_web import QuarkDriveAdapter
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import CliEnvelope, DriveFilter, EnvelopeMeta, ErrorDetail, MediaTypeFilter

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
    alias: list[str] | None = typer.Option(
        None, "--alias", help="关联别名/衍生片名（可重复传入并聚合去重）"
    ),
    media_type: MediaTypeFilter = typer.Option(
        "all", "--type", help="作品类型: all|movie|series|anime|variety"
    ),
    drive: DriveFilter = typer.Option("all", "--drive", help="目标网盘过滤: all|baidu|quark"),
    limit: int = typer.Option(
        10, "--limit", min=1, max=30, help="单次返回的有效结果数（不足时自动继续验活）"
    ),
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
            aliases=alias,
            media_type=media_type,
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
    drive: str = typer.Argument(..., help="待授权网盘，支持 baidu 或 quark。"),
    confirmed: bool = typer.Option(False, "--confirmed", help="百度授权已获得用户明确同意。"),
    token: str | None = typer.Option(None, "--token", help="夸克扫码登录返回的 token。"),
    request_id: str | None = typer.Option(None, "--request-id", help="夸克扫码登录 request_id。"),
    wait: bool = typer.Option(False, "--wait", help="等待手机夸克扫码确认并自动持久化保存。"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封。"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """检查或完成百度官方授权与夸克扫码持久化登录。"""
    del json_output

    async def authorize(cfg: AppConfig) -> tuple[dict, EnvelopeMeta]:
        if drive == "baidu":
            if not cfg.drives.baidu.enabled:
                raise PanCliError(ErrorCode.INVALID_ARGUMENT, "百度网盘已在配置中禁用。")
            result = await BaiduDriveAdapter(cfg.drives.baidu).authorize(confirmed=confirmed)
            return result, EnvelopeMeta()
        if drive == "quark":
            if not cfg.drives.quark.enabled:
                raise PanCliError(ErrorCode.INVALID_ARGUMENT, "夸克网盘已在配置中禁用。")
            result = await QuarkDriveAdapter(cfg.drives.quark, cfg.get_quark_cookie()).authorize(
                token=token,
                request_id=request_id,
                wait=wait,
            )
            return result, EnvelopeMeta()
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, "请选择受支持的网盘: baidu 或 quark。")

    execute_json_command("auth", config, authorize)


sources_app = typer.Typer(
    name="sources",
    help="管理精选源清单 JSON、同步上游 PanSou 源及快速去重扩展。",
    no_args_is_help=True,
)
app.add_typer(sources_app, name="sources")


@sources_app.command("list")
def sources_list_cmd(
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封。"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """查看当前维护的高质量源注册表摘要与明细。"""
    del json_output

    async def _run(cfg: AppConfig) -> tuple[dict, EnvelopeMeta]:
        reg_path = cfg.resolved_sources_registry_path()
        registry = sources.load_registry(reg_path)
        return {
            "registry_path": str(reg_path),
            "stale": sources.is_registry_stale(registry),
            "last_synced_at": registry.last_synced_at,
            "upstream_commit": registry.upstream_commit,
            "enabled_primary_plugins": registry.enabled_primary_plugins(),
            "enabled_channels": registry.enabled_channels(),
            "plugins": [p.model_dump() for p in registry.plugins],
            "channels": [c.model_dump() for c in registry.channels],
            "custom_sites": [s.model_dump() for s in registry.custom_sites],
        }, EnvelopeMeta()

    execute_json_command("sources list", config, _run)


@sources_app.command("sync")
def sources_sync_cmd(
    if_stale: bool = typer.Option(False, "--if-stale", help="仅在超过同步 TTL 时执行更新。"),
    force: bool = typer.Option(False, "--force", help="强制重新探测已有源质量。"),
    max_probes: int = typer.Option(
        25, "--max-probes", min=0, help="单次最多探测源数量（0=不限）。"
    ),
    probe_keywords: str | None = typer.Option(
        None, "--probe-keywords", help="逗号分隔的探测片名关键词"
    ),
    upstream_dir: str | None = typer.Option(None, "--upstream-dir", help="本地 PanSou 源码目录"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封。"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """从上游同步最新网站插件与 TG 频道并筛选高质量源写入 JSON。"""
    del json_output
    keywords = (
        [k.strip() for k in probe_keywords.split(",") if k.strip()] if probe_keywords else None
    )

    async def _run(cfg: AppConfig) -> tuple[dict, EnvelopeMeta]:
        result = await sources.sync_sources(
            cfg,
            registry_path=cfg.resolved_sources_registry_path(for_write=True),
            probe_keywords=keywords,
            if_stale=if_stale,
            force_reprobe=force,
            max_probes=max_probes,
            upstream_dir=Path(upstream_dir) if upstream_dir else None,
        )
        return result, EnvelopeMeta()

    execute_json_command("sources sync", config, _run)


@sources_app.command("add")
def sources_add_cmd(
    kind: Literal["plugin", "channel", "site"] = typer.Option(
        ..., "--kind", help="源类型: plugin|channel|site"
    ),
    name: str = typer.Option(..., "--name", help="源名称或站点标识"),
    domain: str | None = typer.Option(None, "--domain", help="站点根域名（site 类型必填）"),
    search_url: str | None = typer.Option(
        None, "--search-url", help="搜索 URL 模板（含 {domain} 与 {keyword}）"
    ),
    mode: Literal["html", "json"] = typer.Option("html", "--mode", help="站点解析模式"),
    item_selector: str | None = typer.Option(None, "--item-selector", help="HTML 列表选择器"),
    title_selector: str | None = typer.Option(None, "--title-selector", help="HTML 标题选择器"),
    detail_url_selector: str | None = typer.Option(
        None, "--detail-url-selector", help="HTML 详情链接选择器"
    ),
    content_selector: str | None = typer.Option(
        None, "--content-selector", help="HTML 详情正文选择器"
    ),
    items_path: str | None = typer.Option(None, "--items-path", help="JSON 结果列表路径"),
    title_field: str | None = typer.Option(None, "--title-field", help="JSON 标题字段名"),
    url_field: str | None = typer.Option(None, "--url-field", help="JSON 链接字段名"),
    passcode_field: str | None = typer.Option(None, "--passcode-field", help="JSON 提取码字段名"),
    no_probe: bool = typer.Option(False, "--no-probe", help="跳过连通与网盘链接实测探针"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封。"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """快速去重并新增插件、TG 频道或站点插槽到精选 JSON。"""
    del json_output

    async def _run(cfg: AppConfig) -> tuple[dict, EnvelopeMeta]:
        result = await sources.add_source(
            cfg,
            kind=kind,
            name=name,
            registry_path=cfg.resolved_sources_registry_path(for_write=True),
            domain=domain,
            search_url=search_url,
            mode=mode,
            item_selector=item_selector,
            title_selector=title_selector,
            detail_url_selector=detail_url_selector,
            content_selector=content_selector,
            items_path=items_path,
            title_field=title_field,
            url_field=url_field,
            passcode_field=passcode_field,
            probe=not no_probe,
        )
        return result, EnvelopeMeta()

    execute_json_command("sources add", config, _run)


@sources_app.command("enable")
def sources_enable_cmd(
    name: str = typer.Argument(..., help="要启用的源名称"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封。"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """启用精选源清单中的指定源。"""
    del json_output

    async def _run(cfg: AppConfig) -> tuple[dict, EnvelopeMeta]:
        return (
            sources.set_source_enabled(
                name, enabled=True, registry_path=cfg.resolved_sources_registry_path(for_write=True)
            ),
            EnvelopeMeta(),
        )

    execute_json_command("sources enable", config, _run)


@sources_app.command("disable")
def sources_disable_cmd(
    name: str = typer.Argument(..., help="要停用的源名称"),
    json_output: bool = typer.Option(True, "--json/--no-json", help="输出严格 JSON 信封。"),
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """停用精选源清单中的指定源。"""
    del json_output

    async def _run(cfg: AppConfig) -> tuple[dict, EnvelopeMeta]:
        return (
            sources.set_source_enabled(
                name,
                enabled=False,
                registry_path=cfg.resolved_sources_registry_path(for_write=True),
            ),
            EnvelopeMeta(),
        )

    execute_json_command("sources disable", config, _run)


@app.command("worker", hidden=True)
def worker_cmd(
    config: str | None = typer.Option(None, "--config", help="配置文件路径"),
) -> None:
    """运行常驻 stdio JSON-lines 工作进程（复用连接池与运行时）。"""
    worker.run_worker(config)


if __name__ == "__main__":
    app()
