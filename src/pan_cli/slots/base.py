"""Abstract base class and RawCandidate model for search slots."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal

from pydantic import BaseModel, Field

from pan_cli.models import DriveType


class RawCandidate(BaseModel):
    """Unverified raw link candidate yielded by a SearchSlot."""

    source: str
    source_title: str
    share_url: str
    passcode: str | None = None
    drive_type: DriveType
    page_url: str | None = None
    extra_tags: list[str] = Field(default_factory=list)


class SearchSlot(ABC):
    """Base contract for all built-in, PanSou, YAML, and custom Python search slots."""

    name: str
    tier: Literal["primary", "fallback"] = "primary"
    priority: int = 50
    use_proxy: bool = False

    @abstractmethod
    async def search(self, keyword: str, limit: int = 20) -> list[RawCandidate]:
        """Execute search and return raw candidates; errors are isolated by orchestrator."""

    async def health_check(self) -> tuple[bool, str]:
        """Return (is_healthy, diagnostic_message)."""
        return True, "ok"
