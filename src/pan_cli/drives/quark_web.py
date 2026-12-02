"""Quark Netdisk web API async client (Spec 03)."""

from __future__ import annotations

import asyncio
import logging
import posixpath
import re
import time
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from pan_cli.config import DEFAULT_USER_AGENT, QuarkDriveConfig, save_quark_cookie
from pan_cli.drives.base import DriveAdapter
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import AuthStatus, RemoteFile, ShareInspection, TransferResult

_API = "/1/clouddrive"
_SHARE = "/share/sharepage"
_PAGE_SIZE = 100
_POLL_TIMEOUT = 30
_QUARK_CAS_BASE = "https://uop.quark.cn"
_QUARK_ACCOUNT_INFO = "https://pan.quark.cn/account/info"
_QUARK_SCAN_PAGE = "https://su.quark.cn/4_eMHBJ"


def _build_quark_qr_url(token: str) -> str:
    return f"{_QUARK_SCAN_PAGE}?" + urlencode(
        {
            "token": token,
            "client_id": "532",
            "ssb": "weblogin",
            "uc_param_str": "",
            "uc_biz_str": "S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0",
        }
    )


_QUARK_AUTH_HINT = "请运行 pan-cli auth quark --wait 完成扫码登录，Cookie 将自动持久化保存。"
logger = logging.getLogger("pan_cli")
_ERROR_STATUSES = {401: ErrorCode.QUARK_COOKIE_EXPIRED, 429: ErrorCode.RATE_LIMITED}
_ERROR_CODES = {
    "31001": ErrorCode.QUARK_COOKIE_EXPIRED,
    "41001": ErrorCode.QUARK_COOKIE_EXPIRED,
    "41002": ErrorCode.QUARK_COOKIE_EXPIRED,
    "42900": ErrorCode.RATE_LIMITED,
    "41020": ErrorCode.RATE_LIMITED,
    "23006": ErrorCode.QUOTA_EXCEEDED,
    "41016": ErrorCode.QUOTA_EXCEEDED,
    "41004": ErrorCode.SHARE_EXPIRED,
    "41008": ErrorCode.SHARE_EXPIRED,
    "41010": ErrorCode.SHARE_EXPIRED,
    "41011": ErrorCode.PASSCODE_INVALID,
    "41012": ErrorCode.PASSCODE_INVALID,
}
_ERROR_MESSAGES = {
    ErrorCode.QUARK_COOKIE_EXPIRED: "夸克 Cookie 已过期，请更新 QUARK_COOKIE",
    ErrorCode.RATE_LIMITED: "夸克请求频率受限，请稍后重试",
    ErrorCode.QUOTA_EXCEEDED: "夸克网盘可用空间不足",
    ErrorCode.SHARE_EXPIRED: "夸克分享已失效",
    ErrorCode.PASSCODE_INVALID: "夸克分享提取码无效",
}
_VIDEO_EXTENSIONS = {
    ".avi",
    ".m2ts",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp4",
    ".mpeg",
    ".ts",
    ".webm",
    ".wmv",
}


def _path_parts(path: str) -> list[str]:
    parts = [part for part in path.replace("\\", "/").split("/") if part and part != "."]
    if ".." in parts:
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, "夸克网盘路径不能包含上级目录跳转")
    return parts


def _as_entry(item: dict[str, Any], parent_path: str) -> RemoteFile:
    fid, name = item.get("fid"), item.get("file_name")
    if (
        not fid
        or not isinstance(name, str)
        or name in {"", ".", ".."}
        or any(separator in name for separator in ("/", "\\", "\0"))
    ):
        raise PanCliError(ErrorCode.TRANSFER_FAILED, "夸克网盘返回了无效的文件条目")
    is_dir = str(item.get("dir")).lower() in {"true", "1"}
    is_video = not is_dir and (
        item.get("obj_category") == "video"
        or posixpath.splitext(name)[1].lower() in _VIDEO_EXTENSIONS
    )
    try:
        size = int(item.get("size") or 0)
    except (TypeError, ValueError) as exc:
        raise PanCliError(ErrorCode.TRANSFER_FAILED, "夸克网盘返回了无效的文件大小") from exc
    return RemoteFile(
        fsid=str(fid),
        name=name,
        size_bytes=size,
        is_dir=is_dir,
        is_video=is_video,
        path=posixpath.join(parent_path, name),
    )


class QuarkDriveAdapter(DriveAdapter):
    """Direct async HTTP client against drive-pc.quark.cn (trust_env=False)."""

    drive_type = "quark"
    BASE_URL = "https://drive-pc.quark.cn"

    def __init__(
        self,
        config: QuarkDriveConfig,
        cookie: str,
        *,
        client: httpx.AsyncClient | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.cookie = cookie
        self._client = client
        self._sleep_fn = sleep_fn
        self._pooled_client: httpx.AsyncClient | None = None
        self._client_depth = 0
        self._share_cache: (
            dict[tuple[str, str], tuple[str, dict[str, list[dict[str, Any]]]]] | None
        ) = None
        self._share_depth = 0

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Cookie": self.cookie,
            "Referer": "https://pan.quark.cn/",
            "User-Agent": DEFAULT_USER_AGENT,
        }

    @asynccontextmanager
    async def client_scope(self) -> AsyncIterator[None]:
        """Keep a pooled httpx.AsyncClient alive across multiple drive operations."""
        self._client_depth += 1
        created = False
        if self._client is None and self._pooled_client is None:
            self._pooled_client = httpx.AsyncClient(
                base_url=self.BASE_URL, trust_env=False, headers=self._headers
            )
            created = True
        try:
            yield
        finally:
            self._client_depth -= 1
            if created and self._client_depth == 0 and self._pooled_client is not None:
                await self._pooled_client.aclose()
                self._pooled_client = None

    @asynccontextmanager
    async def session_scope(self) -> AsyncIterator[None]:
        """Reuse HTTP connections and per-share tokens/root listings within one search."""
        async with self.client_scope():
            self._share_depth += 1
            created_cache = self._share_cache is None
            if created_cache:
                self._share_cache = {}
            try:
                yield
            finally:
                self._share_depth -= 1
                if created_cache and self._share_depth == 0:
                    self._share_cache = None

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[httpx.AsyncClient]:
        if not self.cookie.strip():
            raise PanCliError(
                ErrorCode.QUARK_COOKIE_EXPIRED, "QUARK_COOKIE 未配置", hint=_QUARK_AUTH_HINT
            )
        if self._client is not None:
            yield self._client
        elif self._pooled_client is not None:
            yield self._pooled_client
        else:
            async with httpx.AsyncClient(
                base_url=self.BASE_URL, trust_env=False, headers=self._headers
            ) as client:
                yield client

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        endpoint: str,
        *,
        params: dict[str, str | int] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            response = await client.request(
                method,
                self.BASE_URL + _API + endpoint,
                params={"pr": "ucpro", "fr": "pc", **(params or {})},
                json=body,
                headers=self._headers,
                follow_redirects=False,
            )
        except httpx.RequestError as exc:
            raise PanCliError(
                ErrorCode.TRANSFER_FAILED, "夸克网盘请求失败", retryable=True
            ) from exc

        status = response.status_code
        error = _ERROR_STATUSES.get(status)
        if error:
            raise PanCliError(
                error, _ERROR_MESSAGES[error], retryable=error == ErrorCode.RATE_LIMITED
            )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise PanCliError(
                ErrorCode.TRANSFER_FAILED,
                f"夸克网盘响应无效（HTTP {status}）",
                retryable=status >= 500,
            )

        business_status, business_code = (
            str(payload.get("status", 200)),
            str(payload.get("code", 0)),
        )
        error = _ERROR_CODES.get(business_code) or next(
            (code for status, code in _ERROR_STATUSES.items() if business_status == str(status)),
            None,
        )
        if error is not None:
            raise PanCliError(
                error, _ERROR_MESSAGES[error], retryable=error == ErrorCode.RATE_LIMITED
            )
        if not response.is_success or business_status != "200" or business_code not in {"0", "200"}:
            raise PanCliError(
                ErrorCode.TRANSFER_FAILED,
                f"夸克网盘操作失败（HTTP {status}）",
                retryable=status >= 500,
            )
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    async def _get_token(
        self, client: httpx.AsyncClient, share_url: str, passcode: str | None
    ) -> tuple[str, str]:
        try:
            parsed = urlsplit(share_url)
        except ValueError as exc:
            raise PanCliError(ErrorCode.INVALID_ARGUMENT, "无效的夸克分享链接") from exc
        match = re.fullmatch(r"/s/([a-zA-Z0-9_-]+)/?", parsed.path)
        if not match or parsed.hostname != "pan.quark.cn" or parsed.scheme not in {"http", "https"}:
            raise PanCliError(ErrorCode.INVALID_ARGUMENT, "无效的夸克分享链接")
        pwd_id = match[1]
        data = await self._request(
            client,
            "POST",
            f"{_SHARE}/token",
            body={
                "pwd_id": pwd_id,
                "passcode": passcode or parse_qs(parsed.query).get("pwd", [""])[0],
            },
        )
        stoken = data.get("stoken")
        if not isinstance(stoken, str) or not stoken:
            raise PanCliError(ErrorCode.TRANSFER_FAILED, "夸克网盘未返回分享令牌")
        return pwd_id, stoken

    async def _list_items(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        fid: str,
        **params: str,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        page = 1
        while True:
            data = await self._request(
                client,
                "GET",
                endpoint,
                params={**params, "pdir_fid": fid, "_page": page, "_size": _PAGE_SIZE},
            )
            batch = data.get("list")
            if not isinstance(batch, list) or any(not isinstance(item, dict) for item in batch):
                raise PanCliError(ErrorCode.TRANSFER_FAILED, "夸克网盘未返回有效的文件列表")
            fresh = [item for item in batch if str(item.get("fid")) not in seen]
            items.extend(fresh)
            if len(batch) < _PAGE_SIZE or not fresh:
                return items
            seen.update(str(item.get("fid")) for item in fresh)
            page += 1

    async def _share_items(
        self, client: httpx.AsyncClient, pwd_id: str, stoken: str, fid: str
    ) -> list[dict[str, Any]]:
        return await self._list_items(client, f"{_SHARE}/detail", fid, pwd_id=pwd_id, stoken=stoken)

    async def _find_share_items(
        self,
        client: httpx.AsyncClient,
        pwd_id: str,
        stoken: str,
        root_items: list[dict[str, Any]],
        fsids: list[str],
    ) -> tuple[str, list[dict[str, Any]]]:
        ids = set(fsids)
        directories = deque(["0"])
        visited = {"0"}
        while directories:
            fid = directories.popleft()
            items = (
                root_items if fid == "0" else await self._share_items(client, pwd_id, stoken, fid)
            )
            by_id = {str(item.get("fid")): item for item in items}
            if ids <= by_id.keys():
                return fid, [by_id[item] for item in dict.fromkeys(fsids)]
            if ids & by_id.keys():
                # The save API takes one source parent fid for a selection.
                break
            for item in items:
                entry = _as_entry(item, "/")
                if entry.is_dir and entry.fsid not in visited:
                    visited.add(entry.fsid)
                    directories.append(entry.fsid)
        raise PanCliError(ErrorCode.INVALID_ARGUMENT, "指定的文件不存在，或不属于同一个分享目录")

    async def _list_files(
        self, client: httpx.AsyncClient, fid: str, parent_path: str
    ) -> list[RemoteFile]:
        return [
            _as_entry(item, parent_path)
            for item in await self._list_items(client, "/file/sort", fid)
        ]

    async def _resolve_path(
        self,
        client: httpx.AsyncClient,
        parts: list[str],
        *,
        directory_only: bool = True,
        create: bool = False,
    ) -> str:
        fid, path = "0", "/"
        for index, part in enumerate(parts):
            is_dir = directory_only or index < len(parts) - 1
            entries = await self._list_files(client, fid, path)
            matches = [entry for entry in entries if entry.name == part]
            match = next((entry for entry in matches if entry.is_dir or not is_dir), None)
            if match is not None:
                fid = match.fsid
            elif create and not matches:
                data = await self._request(
                    client,
                    "POST",
                    "/file",
                    body={
                        "pdir_fid": fid,
                        "file_name": part,
                        "dir_init_lock": False,
                        "dir_path": "",
                    },
                )
                if not data.get("fid"):
                    raise PanCliError(ErrorCode.TRANSFER_FAILED, "夸克网盘未返回新目录 ID")
                fid = str(data["fid"])
            else:
                raise PanCliError(
                    ErrorCode.INVALID_ARGUMENT, f"夸克网盘路径不存在或类型不符：{path}{part}"
                )
            path += part + "/"
        return fid

    async def check_auth(self) -> AuthStatus:
        try:
            async with self._session() as client:
                await self._request(
                    client, "GET", "/file/sort", params={"pdir_fid": "0", "_size": 1}
                )
        except PanCliError as exc:
            return AuthStatus(drive=self.drive_type, authenticated=False, message=exc.message)
        return AuthStatus(drive=self.drive_type, authenticated=True)

    async def _resolve_share_token(
        self, client: httpx.AsyncClient, share_url: str, passcode: str | None
    ) -> tuple[str, str, tuple[str, str] | None, dict[str, list[dict[str, Any]]] | None]:
        if self._share_cache is None:
            pwd_id, stoken = await self._get_token(client, share_url, passcode)
            return pwd_id, stoken, None, None
        cache_key = (share_url, passcode or "")
        cached = self._share_cache.get(cache_key)
        if cached is not None:
            pwd_id = urlsplit(share_url).path.rstrip("/").rsplit("/", 1)[-1]
            return pwd_id, cached[0], cache_key, cached[1]
        pwd_id, stoken = await self._get_token(client, share_url, passcode)
        dirs: dict[str, list[dict[str, Any]]] = {}
        self._share_cache[cache_key] = (stoken, dirs)
        return pwd_id, stoken, cache_key, dirs

    async def _cached_share_items(
        self,
        client: httpx.AsyncClient,
        pwd_id: str,
        stoken: str,
        fid: str,
        cache_key: tuple[str, str] | None,
        cached_dirs: dict[str, list[dict[str, Any]]] | None,
    ) -> list[dict[str, Any]]:
        if cached_dirs is not None and fid in cached_dirs:
            return cached_dirs[fid]
        try:
            rows = await self._share_items(client, pwd_id, stoken, fid)
        except PanCliError:
            if cache_key is not None and self._share_cache is not None:
                self._share_cache.pop(cache_key, None)
            raise
        if cached_dirs is not None:
            cached_dirs[fid] = rows
        return rows

    async def inspect_share(
        self,
        share_url: str,
        passcode: str | None = None,
        sub_dir: str | None = None,
    ) -> ShareInspection:
        parts = _path_parts(sub_dir) if sub_dir is not None else []
        async with self._session() as client:
            pwd_id, stoken, cache_key, cached_dirs = await self._resolve_share_token(
                client, share_url, passcode
            )
            rows = await self._cached_share_items(
                client, pwd_id, stoken, "0", cache_key, cached_dirs
            )
            path = "/"
            files = [_as_entry(item, path) for item in rows]
            root_name = files[0].name if len(files) == 1 and files[0].is_dir else None
            for part in parts:
                match = next((file for file in files if file.is_dir and file.name == part), None)
                if match is None:
                    raise PanCliError(
                        ErrorCode.INVALID_ARGUMENT, f"夸克分享子目录不存在：{path}{part}"
                    )
                path = posixpath.join(path, part)
                rows = await self._cached_share_items(
                    client, pwd_id, stoken, match.fsid, cache_key, cached_dirs
                )
                files = [_as_entry(item, path) for item in rows]
        return ShareInspection(
            share_url=share_url,
            drive=self.drive_type,
            root_name=root_name,
            sub_dir=sub_dir,
            files=files,
            total_size_bytes=sum(file.size_bytes for file in files),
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
        if not dest_dir.strip():
            raise PanCliError(ErrorCode.INVALID_ARGUMENT, "夸克转存目录不能为空")
        parts = _path_parts(dest_dir)
        destination = "/" + "/".join(parts)
        async with self._session() as client:
            pwd_id, stoken = await self._get_token(client, share_url, passcode)
            rows = await self._share_items(client, pwd_id, stoken, "0")
            source_fid = "0"
            if fsids:
                source_fid, rows = await self._find_share_items(client, pwd_id, stoken, rows, fsids)
            if not rows:
                raise PanCliError(ErrorCode.INVALID_ARGUMENT, "夸克分享中没有可转存的文件")
            entries = [_as_entry(item, destination) for item in rows]
            tokens = [item.get("share_fid_token") for item in rows]
            if not all(isinstance(token, str) and token for token in tokens):
                raise PanCliError(ErrorCode.TRANSFER_FAILED, "夸克网盘未返回转存所需的文件令牌")
            target_fid = await self._resolve_path(client, parts, create=True)
            before = await self._list_files(client, target_fid, destination)
            saved = await self._request(
                client,
                "POST",
                f"{_SHARE}/save",
                body={
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "fid_list": [entry.fsid for entry in entries],
                    "fid_token_list": tokens,
                    "to_pdir_fid": target_fid,
                    "pdir_fid": source_fid,
                },
            )
            task_id = saved.get("task_id")
            if not task_id:
                raise PanCliError(ErrorCode.TRANSFER_FAILED, "夸克网盘未返回转存任务 ID")
            task = await self._poll_task(client, str(task_id))
            saved_entries = []
            if task is not None:
                save_as = task.get("save_as")
                target_fids = save_as.get("save_as_top_fids") if isinstance(save_as, dict) else None
                target_ids = (
                    {str(fid) for fid in target_fids} if isinstance(target_fids, list) else set()
                )
                previous_ids = {entry.fsid for entry in before}
                previous_names = {entry.name for entry in before}
                expected_files = {entry.name for entry in entries if not entry.is_dir}
                after = await self._list_files(client, target_fid, destination)
                name_counts = Counter(entry.name for entry in after)
                for entry in after:
                    if (
                        entry.fsid in previous_ids
                        or entry.name in previous_names
                        or name_counts[entry.name] > 1
                    ):
                        continue
                    # Only a task-reported ID establishes ownership of an entire directory.
                    if target_ids:
                        confirmed = entry.fsid in target_ids
                    else:
                        confirmed = not entry.is_dir and entry.name in expected_files
                    if confirmed:
                        saved_entries.append(entry)

        saved_root = destination
        if len(rows) == len(saved_entries) == 1 and saved_entries[0].is_dir:
            saved_root = saved_entries[0].path or destination
        paths = [entry.path for entry in saved_entries if not entry.is_dir and entry.path]
        return TransferResult(
            status="completed" if task is not None else "submitted",
            drive=self.drive_type,
            dest_dir=destination,
            saved_root_path=saved_root,
            saved_files=paths,
            task_id=str(task_id),
        )

    async def _poll_task(self, client: httpx.AsyncClient, task_id: str) -> dict[str, Any] | None:
        sleep = self._sleep_fn or asyncio.sleep
        try:
            async with asyncio.timeout(_POLL_TIMEOUT):
                for retry_index in range(_POLL_TIMEOUT):
                    data = await self._request(
                        client,
                        "GET",
                        "/task",
                        params={"task_id": task_id, "retry_index": retry_index},
                    )
                    if str(data.get("status")) == "2":
                        return data
                    if retry_index + 1 < _POLL_TIMEOUT:
                        await sleep(1.0)
        except TimeoutError:
            return None
        return None

    async def list_dir(self, path: str) -> list[RemoteFile]:
        parts = _path_parts(path)
        async with self._session() as client:
            fid = await self._resolve_path(client, parts)
            return await self._list_files(client, fid, "/" + "/".join(parts))

    async def rename(self, path: str, new_name: str) -> bool:
        parts = _path_parts(path)
        if (
            not parts
            or not new_name.strip()
            or new_name in {".", ".."}
            or re.search(r"[/\\]", new_name)
        ):
            raise PanCliError(ErrorCode.INVALID_ARGUMENT, "夸克重命名路径或文件名无效")
        async with self._session() as client:
            fid = await self._resolve_path(client, parts, directory_only=False)
            await self._request(
                client, "POST", "/file/rename", body={"fid": fid, "file_name": new_name}
            )
        return True

    async def authorize(
        self,
        *,
        token: str | None = None,
        request_id: str | None = None,
        wait: bool = False,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        """Run Quark official QR login and persist the resulting session cookie."""
        if self.cookie.strip() and not token:
            status = await self.check_auth()
            if status.authenticated:
                return {"status": "authenticated", "message": "夸克网盘已登录。"}

        @asynccontextmanager
        async def auth_client() -> AsyncIterator[httpx.AsyncClient]:
            if self._client is not None:
                yield self._client
                return
            async with httpx.AsyncClient(
                trust_env=False,
                headers={"User-Agent": DEFAULT_USER_AGENT, "Referer": "https://pan.quark.cn/"},
            ) as client:
                yield client

        sleep = self._sleep_fn or asyncio.sleep
        req_id = request_id or str(int(time.time() * 1000))
        async with auth_client() as client:
            if not token:
                resp = await client.get(
                    f"{_QUARK_CAS_BASE}/cas/ajax/getTokenForQrcodeLogin",
                    params={"client_id": "532", "v": "1.2", "request_id": req_id},
                )
                resp.raise_for_status()
                data = resp.json()
                token = (data.get("data") or {}).get("members", {}).get("token")
                if data.get("status") != 2000000 or not isinstance(token, str) or not token:
                    raise PanCliError(
                        ErrorCode.QUARK_COOKIE_EXPIRED,
                        "获取夸克登录二维码失败。",
                        retryable=True,
                    )
                qr_url = _build_quark_qr_url(token)
                if not wait:
                    return {
                        "status": "authorization_required",
                        "token": token,
                        "request_id": req_id,
                        "qr_url": qr_url,
                        "message": "请用夸克 App 扫描 qr_url 授权后，再带 --token 完成登录。",
                    }
                logger.info("请用手机夸克 App 扫码或打开确认登录: %s", qr_url)

            deadline = time.monotonic() + timeout_sec
            while True:
                poll_resp = await client.get(
                    f"{_QUARK_CAS_BASE}/cas/ajax/getServiceTicketByQrcodeToken",
                    params={
                        "client_id": "532",
                        "v": "1.2",
                        "token": token,
                        "request_id": str(int(time.time() * 1000)),
                    },
                )
                poll_resp.raise_for_status()
                poll_data = poll_resp.json()
                code = poll_data.get("status")
                if code == 2000000:
                    ticket = (poll_data.get("data") or {}).get("members", {}).get("service_ticket")
                    if not isinstance(ticket, str) or not ticket:
                        raise PanCliError(
                            ErrorCode.QUARK_COOKIE_EXPIRED, "夸克扫码未返回 service_ticket。"
                        )
                    break
                if code == 50004001:
                    if not wait:
                        return {
                            "status": "authorization_required",
                            "token": token,
                            "request_id": req_id,
                            "qr_url": _build_quark_qr_url(token),
                            "message": "等待手机夸克扫码确认。",
                        }
                    if time.monotonic() >= deadline:
                        raise PanCliError(
                            ErrorCode.QUARK_COOKIE_EXPIRED,
                            "夸克扫码登录超时，请重新获取二维码。",
                            retryable=True,
                            hint=_QUARK_AUTH_HINT,
                        )
                    await sleep(2.0)
                    continue
                raise PanCliError(
                    ErrorCode.QUARK_COOKIE_EXPIRED,
                    "夸克登录二维码已失效，请重新获取。",
                    retryable=True,
                    hint=_QUARK_AUTH_HINT,
                )

            info_resp = await client.get(
                _QUARK_ACCOUNT_INFO, params={"st": ticket, "lw": "scan"}, follow_redirects=False
            )
            info_resp.raise_for_status()
            info_json = info_resp.json()
            if not info_json.get("success"):
                raise PanCliError(
                    ErrorCode.QUARK_COOKIE_EXPIRED,
                    f"夸克换取会话失败：{info_json.get('msg') or '未知错误'}",
                )
            await client.get(
                f"{self.BASE_URL}{_API}/file/sort",
                params={"pr": "ucpro", "fr": "pc", "pdir_fid": "0", "_size": "1"},
                follow_redirects=False,
            )
            cookies = {k: v for k, v in client.cookies.items() if v}
            if not cookies:
                raise PanCliError(ErrorCode.QUARK_COOKIE_EXPIRED, "夸克登录后未获取到有效 Cookie。")
            cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
            self.cookie = cookie_str
            saved_path = save_quark_cookie(cookie_str)
            return {
                "status": "authenticated",
                "cookie_path": str(saved_path),
                "message": "夸克网盘登录成功，Cookie 已持久化保存。",
            }

    async def delete(self, paths: list[str]) -> bool:
        parts = [_path_parts(path) for path in paths]
        if any(not path for path in parts):
            raise PanCliError(ErrorCode.INVALID_ARGUMENT, "夸克网盘根目录不能删除")
        async with self._session() as client:
            fids = [await self._resolve_path(client, path, directory_only=False) for path in parts]
            if fids:
                await self._request(
                    client,
                    "POST",
                    "/file/delete",
                    body={"action_type": 2, "filelist": fids, "exclude_fids": []},
                )
        return True
