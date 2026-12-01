"""CLI command service handlers wired by main.py (Spec 09)."""

from __future__ import annotations

import asyncio
import posixpath
from collections.abc import Sequence
from typing import cast

from pan_cli.config import AppConfig, resolve_baidu_sandbox_path
from pan_cli.core.media_parser import detect_warnings, extract_media_tags, format_size_human
from pan_cli.core.orchestrator import SearchOrchestrator
from pan_cli.core.post_save import run_post_save
from pan_cli.drives.baidu_bdpan import BaiduDriveAdapter
from pan_cli.drives.base import DriveAdapter
from pan_cli.drives.quark_web import QuarkDriveAdapter
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import (
    DoctorCheckItem,
    DoctorData,
    DriveFilter,
    DriveType,
    EnvelopeMeta,
    InspectData,
    LsData,
    MediaTypeFilter,
    NormalizedCandidate,
    RemoteFile,
    SaveData,
    SearchData,
    TransferResult,
)
from pan_cli.session_db import SessionStore
from pan_cli.slots.base import SearchSlot
from pan_cli.slots.loader import load_slots
from pan_cli.slots.pansou import PanSouPrimarySlot


def build_default_adapters(config: AppConfig) -> dict[DriveType, DriveAdapter]:
    adapters: dict[DriveType, DriveAdapter] = {}
    if config.drives.baidu.enabled:
        adapters["baidu"] = BaiduDriveAdapter(config.drives.baidu)
    if config.drives.quark.enabled:
        adapters["quark"] = QuarkDriveAdapter(config.drives.quark, config.get_quark_cookie())
    return adapters


def _store(config: AppConfig, injected: SessionStore | None) -> SessionStore:
    return (
        injected
        if injected is not None
        else SessionStore(config.resolved_db_path(), ttl_hours=config.session.ttl_hours)
    )


def _adapter(
    config: AppConfig, injected: dict[DriveType, DriveAdapter] | None, drive: DriveType
) -> DriveAdapter:
    adapters = injected if injected is not None else build_default_adapters(config)
    if drive not in adapters:
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, f"未启用 {drive} 网盘。")
    return adapters[drive]


def _destination(config: AppConfig, drive: DriveType, path: str) -> str:
    if drive == "baidu":
        resolved = resolve_baidu_sandbox_path(
            path,
            sandbox_root=config.drives.baidu.sandbox_root,
            library_root=config.drives.baidu.library_root,
        )
        return resolve_baidu_sandbox_path(resolved)
    if ".." in path.split("/") or "\\" in path or "\0" in path:
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, "夸克网盘目录包含非法路径段。")
    return posixpath.normpath("/" + path.lstrip("/"))


class _PreviewListing:
    """Expose only the hypothetical transfer's listing to the cleanup planner."""

    def __init__(self, path: str, files: list[RemoteFile]) -> None:
        self.path = path
        self.files = files

    async def list_dir(self, path: str) -> list[RemoteFile]:
        return self.files if path == self.path else []


async def _preview_transfer(
    adapter: DriveAdapter, candidate: NormalizedCandidate, dest: str, fsids: list[str] | None
) -> tuple[TransferResult, DriveAdapter]:
    inspection = await adapter.inspect_share(candidate.share_url, passcode=candidate.passcode)
    selected = set(fsids or [])
    files = [file for file in inspection.files if not selected or file.fsid in selected]
    if selected - {file.fsid for file in files}:
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, "分享根目录中找不到部分所选文件，无法预演。")
    files = [
        file
        for file in files
        if file.name and file.name not in {".", ".."} and not any(c in file.name for c in "/\\\0")
    ]
    root = dest
    if len(files) == 1 and files[0].is_dir:
        root = posixpath.join(dest, files[0].name)
        inspection = await adapter.inspect_share(
            candidate.share_url, passcode=candidate.passcode, sub_dir=f"/{files[0].name}"
        )
        files = inspection.files
    transfer = TransferResult(
        status="completed",
        drive=candidate.drive_type,
        dest_dir=dest,
        saved_root_path=root,
        saved_files=[
            posixpath.join(root, file.name)
            for file in files
            if not file.is_dir
            and file.name
            and file.name not in {".", ".."}
            and not any(c in file.name for c in "/\\\0")
        ],
    )
    return transfer, cast(DriveAdapter, _PreviewListing(root, files))


async def handle_search(
    config: AppConfig,
    *,
    keyword: str | None,
    more_session_id: str | None,
    drive: DriveFilter,
    limit: int,
    fallback: bool,
    slot_names: list[str] | None,
    aliases: list[str] | None = None,
    media_type: MediaTypeFilter = "all",
    session_store: SessionStore | None = None,
    adapters: dict[DriveType, DriveAdapter] | None = None,
    slots: Sequence[SearchSlot] | None = None,
) -> tuple[SearchData, EnvelopeMeta]:
    if keyword is not None and more_session_id is not None:
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, "请在搜索关键词和 --more 会话之间二选一。")
    keyword = keyword.strip() if keyword is not None else None
    more_session_id = more_session_id.strip() if more_session_id is not None else None
    if not keyword and not more_session_id:
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, "请在搜索关键词和 --more 会话之间二选一。")
    store = _store(config, session_store)
    orchestrator = SearchOrchestrator(
        config,
        store,
        adapters if adapters is not None else build_default_adapters(config),
        slots
        if slots is not None
        else (load_slots(config, include_fallback=True) if keyword else []),
    )
    if more_session_id:
        data, sid, triggered = await orchestrator.search_more(more_session_id, limit=limit)
    else:
        data, sid, triggered = await orchestrator.search(
            keyword or "",
            aliases=aliases,
            drive_filter=drive,
            media_type=media_type,
            limit=limit,
            use_fallback=fallback,
            slot_names=slot_names,
        )
    return data, EnvelopeMeta(session_id=sid, fallback_triggered=triggered)


async def handle_inspect(
    config: AppConfig,
    *,
    candidate_id: str,
    session_id: str | None,
    sub_dir: str | None,
    session_store: SessionStore | None = None,
    adapters: dict[DriveType, DriveAdapter] | None = None,
) -> tuple[InspectData, EnvelopeMeta]:
    store = _store(config, session_store)
    sid, _, candidate, _ = store.get_candidate(candidate_id, session_id)
    adapter = _adapter(config, adapters, candidate.drive_type)
    inspection = await adapter.inspect_share(
        candidate.share_url, passcode=candidate.passcode, sub_dir=sub_dir
    )
    data = InspectData(
        candidate_id=candidate_id,
        drive=candidate.drive_type,
        share_url=candidate.share_url,
        sub_dir=inspection.sub_dir,
        total_size_bytes=inspection.total_size_bytes,
        total_size_human=format_size_human(inspection.total_size_bytes),
        video_count=inspection.video_count,
        files=inspection.files,
        media_tags=extract_media_tags(candidate.source_title, inspection.files),
        warnings=detect_warnings(
            store.get_session(sid)["query"],
            inspection.files,
            clean_video_max_mb=config.post_save.clean_video_max_mb,
        ),
    )
    return data, EnvelopeMeta(session_id=sid)


async def handle_save(
    config: AppConfig,
    *,
    candidate_id: str,
    dest: str | None,
    session_id: str | None,
    fsids: list[str] | None,
    clean: bool,
    rename: str | None,
    dry_run: bool,
    session_store: SessionStore | None = None,
    adapters: dict[DriveType, DriveAdapter] | None = None,
) -> tuple[SaveData, EnvelopeMeta]:
    if dest is None or not dest.strip():
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, "请通过 --dest 指定网盘目标目录。")
    sid, _, candidate, _ = _store(config, session_store).get_candidate(candidate_id, session_id)
    dest = _destination(config, candidate.drive_type, dest.strip())
    adapter = _adapter(config, adapters, candidate.drive_type)
    if dry_run:
        transferred, post_save_adapter = await _preview_transfer(adapter, candidate, dest, fsids)
    else:
        transferred = await adapter.transfer(
            candidate.share_url, dest, passcode=candidate.passcode, fsids=fsids
        )
        post_save_adapter = adapter
    transferred, post_save = await run_post_save(
        post_save_adapter,
        transferred,
        config.post_save,
        clean=clean,
        rename_to=rename,
        dry_run=dry_run,
    )
    return SaveData(
        candidate_id=candidate_id,
        drive=candidate.drive_type,
        status="dry_run" if dry_run else transferred.status,
        dest_dir=transferred.dest_dir,
        saved_root_path=transferred.saved_root_path,
        saved_files=transferred.saved_files,
        post_save=post_save,
    ), EnvelopeMeta(session_id=sid)


async def handle_ls(
    config: AppConfig,
    *,
    drive: str | None,
    path: str | None,
    adapters: dict[DriveType, DriveAdapter] | None = None,
) -> tuple[LsData, EnvelopeMeta]:
    if drive not in ("baidu", "quark") or path is None or not path.strip():
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, "请指定 --drive baidu|quark 和 --path。")
    path = _destination(config, drive, path.strip())
    files = await _adapter(config, adapters, drive).list_dir(path)
    return LsData(drive=drive, path=path, files=files), EnvelopeMeta()


async def handle_doctor(
    config: AppConfig,
    *,
    adapters: dict[DriveType, DriveAdapter] | None = None,
    slots: Sequence[SearchSlot] | None = None,
) -> tuple[DoctorData, EnvelopeMeta]:
    adapters = adapters if adapters is not None else build_default_adapters(config)
    slots = slots if slots is not None else load_slots(config)
    pansou = next((slot for slot in slots if slot.name == "pansou_primary"), None)
    if pansou is None:
        pansou = PanSouPrimarySlot(config)

    async def check_slot(slot: SearchSlot) -> DoctorCheckItem:
        try:
            ok, detail = await slot.health_check()
        except Exception as exc:
            ok, detail = False, str(exc) or type(exc).__name__
        return DoctorCheckItem(name=slot.name, ok=ok, detail=detail)

    async def check_drive(drive: DriveType, adapter: DriveAdapter) -> DoctorCheckItem:
        try:
            auth = await adapter.check_auth()
        except PanCliError as exc:
            return DoctorCheckItem(name=drive, ok=False, detail=f"{exc.code.value}: {exc.message}")
        except Exception as exc:
            return DoctorCheckItem(name=drive, ok=False, detail=str(exc) or type(exc).__name__)
        return DoctorCheckItem(name=drive, ok=auth.authenticated, detail=auth.message)

    other_slots = [slot for slot in slots if slot is not pansou]
    pan_status, drive_statuses, slot_statuses = await asyncio.gather(
        check_slot(pansou),
        asyncio.gather(*(check_drive(drive, adapter) for drive, adapter in adapters.items())),
        asyncio.gather(*(check_slot(slot) for slot in other_slots)),
    )
    statuses = {status.name: status for status in [pan_status, *slot_statuses]}
    return DoctorData(
        pansou=pan_status,
        drives={status.name: status for status in drive_statuses},
        slots=[statuses[slot.name] for slot in slots],
    ), EnvelopeMeta()
