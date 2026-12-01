"""Shared lightweight test fixtures and protocol fakes for pan-cli."""

from __future__ import annotations

from pathlib import Path

import pytest

from pan_cli.config import AppConfig
from pan_cli.drives.base import DriveAdapter
from pan_cli.models import (
    AuthStatus,
    DriveType,
    RemoteFile,
    ShareInspection,
    TransferResult,
)
from pan_cli.slots.base import RawCandidate, SearchSlot


class FakeDriveAdapter(DriveAdapter):
    """In-memory DriveAdapter double for unit testing post-save, orchestrator, and CLI."""

    def __init__(
        self,
        drive_type: DriveType = "quark",
        *,
        auth_ok: bool = True,
        inspections: dict[str, ShareInspection] | None = None,
        dirs: dict[str, list[RemoteFile]] | None = None,
        transfer_result: TransferResult | None = None,
        inspect_error: Exception | None = None,
    ) -> None:
        self.drive_type = drive_type
        self.auth_ok = auth_ok
        self.inspections = inspections or {}
        self.dirs = dirs or {}
        self.transfer_result = transfer_result
        self.inspect_error = inspect_error
        self.deleted_paths: list[list[str]] = []
        self.renamed_calls: list[tuple[str, str]] = []
        self.transfer_calls: list[dict] = []

    async def inspect_share(
        self,
        share_url: str,
        passcode: str | None = None,
        sub_dir: str | None = None,
    ) -> ShareInspection:
        if self.inspect_error is not None:
            raise self.inspect_error
        key = f"{share_url}|{sub_dir or ''}"
        if key in self.inspections:
            return self.inspections[key]
        if share_url in self.inspections:
            return self.inspections[share_url]
        return ShareInspection(
            share_url=share_url,
            drive=self.drive_type,
            root_name="SampleMovie",
            sub_dir=sub_dir,
            files=[
                RemoteFile(
                    fsid="fid_1",
                    name="Sample.Movie.2024.2160p.mkv",
                    size_bytes=8 * 1024**3,
                    is_dir=False,
                    is_video=True,
                )
            ],
            total_size_bytes=8 * 1024**3,
            video_count=1,
            has_subdirs=False,
        )

    async def transfer(
        self,
        share_url: str,
        dest_dir: str,
        passcode: str | None = None,
        fsids: list[str] | None = None,
    ) -> TransferResult:
        self.transfer_calls.append(
            {
                "share_url": share_url,
                "dest_dir": dest_dir,
                "passcode": passcode,
                "fsids": fsids,
            }
        )
        if self.transfer_result is not None:
            return self.transfer_result
        return TransferResult(
            status="completed",
            drive=self.drive_type,
            dest_dir=dest_dir,
            saved_root_path=f"{dest_dir.rstrip('/')}/SampleMovie",
            saved_files=[f"{dest_dir.rstrip('/')}/SampleMovie/Sample.Movie.2024.2160p.mkv"],
        )

    async def list_dir(self, path: str) -> list[RemoteFile]:
        return list(self.dirs.get(path, []))

    async def rename(self, path: str, new_name: str) -> bool:
        self.renamed_calls.append((path, new_name))
        return True

    async def delete(self, paths: list[str]) -> bool:
        self.deleted_paths.append(list(paths))
        return True

    async def check_auth(self) -> AuthStatus:
        return AuthStatus(
            drive=self.drive_type,
            authenticated=self.auth_ok,
            account="tester" if self.auth_ok else None,
            message="ok" if self.auth_ok else "unauthenticated",
        )


class FakeSearchSlot(SearchSlot):
    """In-memory SearchSlot double for orchestrator and CLI tests."""

    def __init__(
        self,
        name: str,
        *,
        tier: str = "primary",
        priority: int = 50,
        results: list[RawCandidate] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.name = name
        self.tier = tier  # type: ignore[assignment]
        self.priority = priority
        self._results = results or []
        self._error = error

    async def search(self, keyword: str, limit: int = 20) -> list[RawCandidate]:
        if self._error is not None:
            raise self._error
        return self._results[:limit]


@pytest.fixture
def tmp_config(tmp_path: Path) -> AppConfig:
    """Isolated AppConfig pointing session DB to pytest tmp_path."""
    cfg = AppConfig()
    cfg.session.db_path = str(tmp_path / "sessions.db")
    cfg.pansou.sources_registry_path = str(tmp_path / "sources_registry.json")
    cfg.funnel.jitter_ms = (0, 0)
    return cfg
