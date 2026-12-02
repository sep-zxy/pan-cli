"""Abstract base class for cloud drive adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from pan_cli.models import AuthStatus, DriveType, RemoteFile, ShareInspection, TransferResult


class DriveAdapter(ABC):
    """Unified interface for Baidu (bdpan) and Quark (web API) drive operations."""

    drive_type: DriveType

    @asynccontextmanager
    async def session_scope(self) -> AsyncIterator[None]:
        """Optional scope for reusing HTTP connections across multiple calls."""
        yield

    @abstractmethod
    async def inspect_share(
        self,
        share_url: str,
        passcode: str | None = None,
        sub_dir: str | None = None,
    ) -> ShareInspection:
        """Read share metadata and root/subdir file entries without transferring."""

    @abstractmethod
    async def transfer(
        self,
        share_url: str,
        dest_dir: str,
        passcode: str | None = None,
        fsids: list[str] | None = None,
    ) -> TransferResult:
        """Save full share or selected fsids into `dest_dir`."""

    @abstractmethod
    async def list_dir(self, path: str) -> list[RemoteFile]:
        """List files and subdirectories at `path`."""

    @abstractmethod
    async def rename(self, path: str, new_name: str) -> bool:
        """Rename a remote file or directory."""

    @abstractmethod
    async def delete(self, paths: list[str]) -> bool:
        """Delete specified remote file/directory paths."""

    @abstractmethod
    async def check_auth(self) -> AuthStatus:
        """Verify local binary/cookie availability and remote authentication."""
