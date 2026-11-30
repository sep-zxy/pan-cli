"""Post-save cleanup and NetEase Popcorn (网易爆米花) TMDB renaming hook (Spec 05)."""

from __future__ import annotations

import posixpath

from pan_cli.config import PostSaveConfig
from pan_cli.drives.base import DriveAdapter
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import PostSaveInfo, RemoteFile, TransferResult


def _path(path: str) -> str:
    return posixpath.normpath("/" + path.lstrip("/"))


def _safe_path(path: str) -> bool:
    return (
        path.startswith("/")
        and ".." not in path.split("/")
        and not any(char in path for char in "\\\0")
    )


def _plain_name(name: str) -> bool:
    return bool(name) and name not in {".", ".."} and not any(c in name for c in "/\\\0")


def _plan_cleanup(
    files: list[tuple[str, RemoteFile]], config: PostSaveConfig, info: PostSaveInfo
) -> list[str]:
    keep = {ext.lower() for ext in config.keep_extensions}
    junk = {ext.lower() for ext in config.clean_extensions} - keep
    threshold = config.clean_video_max_mb * 1024**2
    videos = [file for _, file in files if file.is_video]
    has_main_video = any(file.size_bytes >= threshold for file in videos)
    if videos and not has_main_video:
        info.skipped_clean_reason = "all_videos_below_size_threshold"

    paths = []
    for path, file in files:
        extension = posixpath.splitext(file.name)[1].lower()
        if extension in keep or path in paths:
            continue
        if extension in junk or (
            has_main_video and file.is_video and 0 < file.size_bytes < threshold
        ):
            paths.append(path)
            info.cleaned_files.append(file.name)
    return paths


async def run_post_save(
    adapter: DriveAdapter,
    transfer_result: TransferResult,
    config: PostSaveConfig,
    *,
    clean: bool = False,
    rename_to: str | None = None,
    dry_run: bool = False,
) -> tuple[TransferResult, PostSaveInfo]:
    """Execute scoped ad-file cleanup and standard movie/series rename after transfer."""
    info = PostSaveInfo()
    if transfer_result.status == "submitted":
        info.skipped_clean_reason = "transfer_still_submitted"
        return transfer_result, info
    if not clean and not rename_to:
        return transfer_result, info

    raw_root = transfer_result.saved_root_path
    raw_dest = transfer_result.dest_dir
    root = _path(raw_root)
    dest = _path(raw_dest)
    # An existing destination can only be a container for explicitly reported saved files.
    if not (_safe_path(raw_root) and _safe_path(raw_dest)) or (
        root != dest and not root.startswith(dest.rstrip("/") + "/")
    ):
        raise PanCliError(ErrorCode.TRANSFER_FAILED, "转存结果路径超出本次目标目录。")
    flat = root == dest
    flat_paths = []
    if flat:
        flat_paths = list(
            dict.fromkeys(
                _path(path)
                for path in transfer_result.saved_files
                if _safe_path(path)
                and _plain_name(posixpath.basename(path))
                and posixpath.dirname(_path(path)) == dest
            )
        )
    if flat and not flat_paths:
        if clean:
            info.skipped_clean_reason = "no_confirmed_saved_files"
        return transfer_result, info

    cleaned = []
    if clean:
        if flat:
            # The transfer result has no size data for these files. Use extension rules only.
            entries = [
                (path, RemoteFile(fsid=path, name=posixpath.basename(path))) for path in flat_paths
            ]
        else:
            entries = [
                (posixpath.join(root, file.name), file)
                for file in await adapter.list_dir(root)
                if not file.is_dir and _plain_name(file.name)
            ]
        cleaned = _plan_cleanup(entries, config, info)
        if cleaned and not dry_run and not await adapter.delete(cleaned):
            raise PanCliError(ErrorCode.TRANSFER_FAILED, "转存已完成，但广告文件清理失败。")
        if cleaned and not dry_run:
            remaining = [path for path in transfer_result.saved_files if _path(path) not in cleaned]
            transfer_result = transfer_result.model_copy(update={"saved_files": remaining})

    rename_path = root
    if flat:
        surviving = [path for path in flat_paths if path not in cleaned]
        rename_path = surviving[0] if len(surviving) == 1 else ""
    name = (rename_to or "").replace("/", "").replace("\\", "").strip()
    if not _plain_name(name) or not rename_path:
        return transfer_result, info
    original_name = posixpath.basename(rename_path)
    if flat:
        extension = posixpath.splitext(original_name)[1]
        if extension and not name.lower().endswith(extension.lower()):
            name += extension
    if original_name == name:
        return transfer_result, info

    info.renamed_from = original_name
    info.renamed_to = name
    if dry_run:
        return transfer_result, info
    if not await adapter.rename(rename_path, name):
        raise PanCliError(ErrorCode.TRANSFER_FAILED, "转存已完成，但重命名失败。")

    new_path = posixpath.join(posixpath.dirname(rename_path), name)
    files = []
    for path in transfer_result.saved_files:
        normalized = _path(path)
        if normalized == rename_path or normalized.startswith(rename_path + "/"):
            files.append(new_path + normalized[len(rename_path) :])
        else:
            files.append(path)
    root_path = transfer_result.saved_root_path if flat else new_path
    return transfer_result.model_copy(
        update={"saved_root_path": root_path, "saved_files": files}
    ), info
