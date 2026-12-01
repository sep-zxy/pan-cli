"""Baidu Netdisk adapter wrapping official `bdpan` CLI (Spec 02)."""

from __future__ import annotations

import asyncio
import json
import os
import posixpath
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from pan_cli.config import BaiduDriveConfig, resolve_baidu_sandbox_path
from pan_cli.drives.base import DriveAdapter
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import AuthStatus, RemoteFile, ShareInspection, TransferResult
from pan_cli.runtime import prepare_bdpan

SubprocessRunner = Callable[..., Awaitable[tuple[int, str, str]]]
_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_AUTH_SKILL = ("--skill-name", "baidu-drive", "--skill-version", "v1.7.8", "--auth-flow", "cli")

_VIDEO_EXTENSIONS = {
    ".avi",
    ".flv",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".mpg",
    ".rmvb",
    ".ts",
    ".webm",
    ".wmv",
}
_ERROR_RULES = (
    (
        ErrorCode.BDPAN_NOT_AUTHENTICATED,
        r"not logged in|not authenticated|unauthorized|\blogin\b|token expired|"
        r"confirmation_required|authorization_required|--auth-confirmed|百度网盘授权|未登录|请登录",
        (31045, 401),
        "百度网盘未登录或令牌已过期。",
    ),
    (
        ErrorCode.PASSCODE_INVALID,
        r"passcode|password|提取码",
        (-62,),
        "百度网盘分享提取码错误或缺失。",
    ),
    (
        ErrorCode.QUOTA_EXCEEDED,
        r"quota|\bspace\b|insufficient|空间不足|容量不足",
        (),
        "百度网盘空间不足。",
    ),
    (
        ErrorCode.RATE_LIMITED,
        r"rate limit|too many|限流|频繁",
        (429,),
        "百度网盘请求过于频繁。",
    ),
    (
        ErrorCode.SHARE_EXPIRED,
        r"expired|not found|deleted|invalid share|share link status is abnormal|"
        r"分享.{0,8}(失效|过期|取消|不存在)",
        (-12, -9, 13001),
        "百度网盘分享已失效或不存在。",
    ),
)


def _command_error(diagnostic: str) -> PanCliError:
    for code, pattern, values, message in _ERROR_RULES:
        if re.search(pattern, diagnostic, re.IGNORECASE) or any(
            re.search(rf"(?<![\w-]){value}(?![\w-])", diagnostic) for value in values
        ):
            hint = (
                "请运行 pan-cli auth baidu --confirmed 启动百度官方授权。"
                if code == ErrorCode.BDPAN_NOT_AUTHENTICATED
                else None
            )
            return PanCliError(code, message, retryable=code == ErrorCode.RATE_LIMITED, hint=hint)
    return PanCliError(ErrorCode.TRANSFER_FAILED, "bdpan 操作失败，请检查网盘状态和命令参数。")


def _payload_error(payload: dict) -> str | None:
    status = str(payload.get("status", "")).casefold()
    markers = ("code", "errno", "error_code")
    has_error_code = any(
        str(payload.get(key, 0)).casefold() not in {"0", "none", "ok", "success"} for key in markers
    )
    failed = (
        has_error_code
        or bool(payload.get("error"))
        or payload.get("success") is False
        or payload.get("ok") is False
        or status in {"error", "failed", "failure", "cancelled", "canceled", "false"}
    )
    if not failed:
        return None
    fields = (*markers, "error", "message", "msg", "errmsg", "error_msg", "status")
    return " ".join(str(payload[key]) for key in fields if key in payload)


def _entry_path(entry: dict) -> str | None:
    return entry.get("path") or entry.get("remote_path") or entry.get("saved_path")


def _directory_flag(entry: dict) -> bool | None:
    for key in ("isdir", "is_dir"):
        if key in entry:
            flag = str(entry[key]).casefold()
            if flag in {"1", "true"}:
                return True
            if flag in {"0", "false"}:
                return False
    return None


def _remote_entries(payload: list | dict) -> list[RemoteFile]:
    if isinstance(payload, list):
        entries = payload
    else:
        entries = next((payload[k] for k in ("files", "list", "items") if k in payload), None)
    if not isinstance(entries, list):
        raise PanCliError(ErrorCode.TRANSFER_FAILED, "bdpan 未返回有效的文件列表。")

    files = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise PanCliError(ErrorCode.TRANSFER_FAILED, "bdpan 返回了无效的文件条目。")
        path = _entry_path(entry)
        fsid = entry.get("fsid") or entry.get("fs_id")
        name = entry.get("filename") or entry.get("server_filename") or entry.get("name")
        if not name and isinstance(path, str):
            name = posixpath.basename(path.rstrip("/"))
        if fsid is None or not isinstance(name, str) or not name:
            raise PanCliError(ErrorCode.TRANSFER_FAILED, "bdpan 文件条目缺少 ID 或名称。")
        try:
            size = int(entry.get("size", entry.get("size_bytes")) or 0)
        except (ValueError, TypeError) as exc:
            raise PanCliError(ErrorCode.TRANSFER_FAILED, "bdpan 返回了无效的文件大小。") from exc
        is_dir = _directory_flag(entry) is True
        files.append(
            RemoteFile(
                fsid=str(fsid),
                name=name,
                size_bytes=size,
                path=path if isinstance(path, str) else None,
                is_dir=is_dir,
                is_video=not is_dir and posixpath.splitext(name.casefold())[1] in _VIDEO_EXTENSIONS,
            )
        )
    return files


class BaiduDriveAdapter(DriveAdapter):
    """Wraps `bdpan` subprocess calls strictly inside `sandbox_root`."""

    drive_type = "baidu"

    def __init__(
        self,
        config: BaiduDriveConfig,
        *,
        runner: SubprocessRunner | None = None,
    ) -> None:
        self.config = config
        self._runner = runner if runner is not None else self._run_subprocess

    @staticmethod
    async def _resolve_binary(binary: str) -> str:
        if binary != "bdpan":
            return binary
        name = "bdpan.exe" if os.name == "nt" else "bdpan"
        local = _PROJECT_ROOT / "build" / "bdpan" / name
        if local.is_file() and os.access(local, os.X_OK):
            return str(local)
        return str(await asyncio.to_thread(prepare_bdpan))

    @staticmethod
    async def _run_subprocess(binary: str, *args: str) -> tuple[int, str, str]:
        process = await asyncio.create_subprocess_exec(
            await BaiduDriveAdapter._resolve_binary(binary),
            *args,
            "--no-check-update",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await process.communicate()
        except asyncio.CancelledError:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()
            raise
        return (
            process.returncode,
            stdout.decode("utf-8-sig", errors="replace"),
            stderr.decode("utf-8-sig", errors="replace"),
        )

    async def _execute(self, *args: str) -> tuple[int, str, str]:
        try:
            return await self._runner(self.config.bdpan_bin, *args)
        except FileNotFoundError as exc:
            raise PanCliError(
                ErrorCode.BDPAN_NOT_FOUND,
                "未找到 bdpan 可执行文件。",
                hint="请在 build/bdpan/ 中准备官方程序，或配置 drives.baidu.bdpan_bin。",
            ) from exc
        except OSError as exc:
            raise PanCliError(ErrorCode.TRANSFER_FAILED, "无法启动 bdpan 可执行文件。") from exc

    async def _invoke(self, *args: str) -> dict | list:
        returncode, stdout, stderr = await self._execute(*args)
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            if returncode:
                raise _command_error(f"{stderr}\n{stdout}") from exc
            raise PanCliError(ErrorCode.TRANSFER_FAILED, "bdpan 未返回有效的 JSON。") from exc

        nested = None
        diagnostics = []
        if isinstance(payload, dict):
            nested = payload.get("data")
            envelopes = (payload, nested) if isinstance(nested, dict) else (payload,)
            diagnostics = [
                error for item in envelopes if (error := _payload_error(item)) is not None
            ]
        if returncode or diagnostics:
            if not diagnostics:
                if isinstance(payload, dict):
                    diagnostics = [str(payload.get("message") or payload.get("msg") or "")]
                elif isinstance(payload, str):
                    diagnostics = [payload]
            raise _command_error("\n".join((stderr, *diagnostics)))

        if isinstance(payload, dict):
            if isinstance(nested, dict):
                return {**payload, **nested}
            if isinstance(nested, list):
                return nested
        if isinstance(payload, (dict, list)):
            return payload
        raise PanCliError(ErrorCode.TRANSFER_FAILED, "bdpan 返回了无法识别的 JSON 结构。")

    def _safe_path(self, path: str) -> str:
        resolved = resolve_baidu_sandbox_path(
            path, sandbox_root=self.config.sandbox_root, library_root=self.config.library_root
        )
        return resolve_baidu_sandbox_path(resolved)

    def _saved_path(self, path: object, dest_dir: str) -> str | None:
        if not isinstance(path, str) or not path.strip():
            return None
        sandbox = self._safe_path(self.config.sandbox_root)
        display_root = f"我的应用数据/{posixpath.basename(sandbox)}"
        if path == display_root or path.startswith(display_root + "/"):
            path = sandbox + path[len(display_root) :]
        try:
            safe_path = self._safe_path(path)
        except PanCliError:
            return None
        if safe_path == dest_dir or safe_path.startswith(dest_dir + "/"):
            return safe_path
        return None

    async def _existing_names(self, dest_dir: str) -> set[str] | None:
        try:
            files = await self.list_dir(dest_dir)
        except PanCliError:
            # A transfer may create the destination itself. Without a listing,
            # leave post-save with no paths it can safely modify.
            return None
        return {file.name.casefold() for file in files}

    async def check_auth(self) -> AuthStatus:
        try:
            payload = await self._invoke("whoami", "--json")
        except PanCliError as exc:
            if exc.code != ErrorCode.BDPAN_NOT_AUTHENTICATED:
                raise
            return AuthStatus(drive="baidu", authenticated=False, message=exc.message)

        if not isinstance(payload, dict):
            raise PanCliError(ErrorCode.TRANSFER_FAILED, "bdpan 未返回有效的账号状态。")
        account = payload.get("username") or payload.get("account") or payload.get("name")
        account = account if isinstance(account, str) else None
        authenticated = payload.get("authenticated", bool(account)) is True
        authenticated = authenticated and payload.get("has_valid_token", True) is True
        return AuthStatus(
            drive="baidu",
            authenticated=authenticated,
            account=account if authenticated else None,
            message="ok" if authenticated else "百度网盘未登录或令牌已过期。",
        )

    async def authorize(self, confirmed: bool = False) -> dict:
        """Prepare the official OAuth flow, releasing only its user-facing fields."""
        args = ["login", "--json", *_AUTH_SKILL]
        if confirmed:
            args.append("--auth-confirmed")
        returncode, stdout, _ = await self._execute(*args)

        try:
            payload = json.loads(stdout)
        except ValueError as exc:
            raise PanCliError(
                ErrorCode.BDPAN_NOT_AUTHENTICATED,
                "bdpan 未返回有效的授权结果。",
                hint="自定义 bdpan 必须支持 3.9.0 的授权协议。",
            ) from exc
        data = payload.get("data") if isinstance(payload, dict) else None
        data = data if isinstance(data, dict) else {}
        status = data.get("status")
        code = payload.get("code") if isinstance(payload, dict) else None
        authenticated = code == 0 and returncode == 0 and status == "authenticated"
        pending = (
            code == 2
            and returncode != 0
            and status in ("confirmation_required", "authorization_required")
        )
        if type(code) is not int or not (authenticated or pending):
            hint = "请检查网络与 bdpan 版本，再执行授权命令。"
            if status == "upgrade_required":
                hint = "请换用支持统一授权流程的 bdpan 3.9.0 或以上版本。"
            raise PanCliError(
                ErrorCode.BDPAN_NOT_AUTHENTICATED, "暂时无法完成百度网盘授权。", hint=hint
            )

        result = {"status": status}
        if status == "authorization_required":
            url = data.get("auth_url")
            try:
                parsed = urlsplit(url) if isinstance(url, str) else None
                host = parsed.hostname if parsed is not None else None
            except ValueError:
                parsed, host = None, None
            if (
                parsed is None
                or parsed.scheme != "https"
                or parsed.username is not None
                or host is None
                or not host.endswith(".baidu.com")
            ):
                raise PanCliError(
                    ErrorCode.BDPAN_NOT_AUTHENTICATED, "bdpan 未返回有效的百度授权链接。"
                )
            result["auth_url"] = url
        if isinstance(message := data.get("message"), str):
            result["message"] = message
        if isinstance(examples := data.get("examples"), list):
            result["examples"] = [example for example in examples if isinstance(example, str)]
        return result

    async def inspect_share(
        self,
        share_url: str,
        passcode: str | None = None,
        sub_dir: str | None = None,
    ) -> ShareInspection:
        args = ["transfer", "list", share_url]
        if passcode:
            args.extend(("-p", passcode))
        if sub_dir:
            args.extend(("--source-dir", sub_dir))
        args.extend(("--page", "1", "--page-size", "100", "--json"))
        payload = await self._invoke(*args)
        files = _remote_entries(payload)
        root_name = payload.get("root_name") if isinstance(payload, dict) else None
        return ShareInspection(
            share_url=share_url,
            drive="baidu",
            root_name=root_name,
            sub_dir=sub_dir,
            files=files,
            total_size_bytes=sum(file.size_bytes for file in files if not file.is_dir),
            video_count=sum(file.is_video for file in files),
            has_subdirs=any(file.is_dir for file in files),
        )

    async def transfer(
        self,
        share_url: str,
        dest_dir: str,
        passcode: str | None = None,
        fsids: list[str] | None = None,
    ) -> TransferResult:
        safe_dest = self._safe_path(dest_dir)
        existing_names = await self._existing_names(safe_dest)
        if fsids:
            args = ["transfer", "select", share_url, "--fsid", ",".join(fsids), "-d", safe_dest]
        else:
            args = ["transfer", share_url, "-d", safe_dest]
        args.append("--json")
        if passcode:
            args.extend(("-p", passcode))
        payload = await self._invoke(*args)
        if not isinstance(payload, dict):
            raise PanCliError(ErrorCode.TRANSFER_FAILED, "bdpan 未返回有效的转存结果。")

        task_id = payload.get("task_id")
        status = payload.get("status")
        if status == "submitted":
            return TransferResult(
                status="submitted",
                drive="baidu",
                dest_dir=safe_dest,
                saved_root_path=safe_dest,
                task_id=str(task_id) if task_id is not None else None,
            )
        if status not in (None, "completed", "ok", "success"):
            raise PanCliError(ErrorCode.TRANSFER_FAILED, "bdpan 返回了无法识别的转存状态。")

        entries = payload.get("files", [])
        if not isinstance(entries, list):
            raise PanCliError(ErrorCode.TRANSFER_FAILED, "bdpan 返回了无效的转存文件列表。")

        def new_artifact(raw_path: object) -> str | None:
            if existing_names is None:
                return None
            path = self._saved_path(raw_path, safe_dest)
            if path is None or path == safe_dest:
                return None
            top_name = path.removeprefix(safe_dest + "/").partition("/")[0]
            if top_name.casefold() in existing_names:
                return None
            return path

        saved_root = new_artifact(payload.get("saved_root_path")) or safe_dest
        if saved_root == safe_dest and len(entries) == 1 and isinstance(entries[0], dict):
            entry = entries[0]
            if _directory_flag(entry) is True:
                saved_root = new_artifact(_entry_path(entry)) or safe_dest

        explicit_files = payload.get("saved_files")
        if isinstance(explicit_files, list):
            file_paths = explicit_files
        else:
            file_paths = [
                _entry_path(entry)
                for entry in entries
                if isinstance(entry, dict) and _directory_flag(entry) is False
            ]
        saved_files = []
        for raw_path in file_paths:
            path = new_artifact(raw_path)
            if path is not None and path.startswith(saved_root + "/") and path not in saved_files:
                saved_files.append(path)
        return TransferResult(
            status="completed",
            drive="baidu",
            dest_dir=safe_dest,
            saved_root_path=saved_root,
            saved_files=saved_files,
            task_id=str(task_id) if task_id is not None else None,
        )

    async def list_dir(self, path: str) -> list[RemoteFile]:
        safe_path = self._safe_path(path)
        return _remote_entries(await self._invoke("ls", safe_path, "--json"))

    async def rename(self, path: str, new_name: str) -> bool:
        safe_path = self._safe_path(path)
        if safe_path == "/apps/bdpan":
            raise PanCliError(ErrorCode.PATH_OUT_OF_SANDBOX, "禁止重命名百度网盘沙箱根目录。")
        if (
            new_name.strip() in {"", "."}
            or any(token in new_name for token in ("/", "\\", ".."))
            or new_name.startswith("-")
        ):
            raise PanCliError(ErrorCode.INVALID_ARGUMENT, "重命名参数必须是有效的单个文件名。")
        await self._invoke("rename", safe_path, new_name, "--json")
        return True

    async def delete(self, paths: list[str]) -> bool:
        if not paths:
            return True
        library_root = self._safe_path(self.config.library_root)
        safe_paths = [self._safe_path(path) for path in paths]
        if any(not path.startswith(library_root + "/") for path in safe_paths):
            raise PanCliError(
                ErrorCode.PATH_OUT_OF_SANDBOX,
                "只允许删除百度网盘媒体库的子目录或文件。",
            )
        await self._invoke("rm", *safe_paths, "--force", "--json")
        return True
