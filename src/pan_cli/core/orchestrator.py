"""Search orchestration, 4-stage funnel, rate-limited inspection, and fallback control (Spec 08)."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

import httpx

from pan_cli.config import AppConfig
from pan_cli.core.media_parser import detect_warnings, extract_media_tags, format_size_human
from pan_cli.core.normalizer import deduplicate_and_score
from pan_cli.drives.base import DriveAdapter
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import (
    CandidateItem,
    DriveFilter,
    DriveType,
    NormalizedCandidate,
    SearchData,
    SearchSummary,
    SlotStat,
)
from pan_cli.session_db import SessionStore
from pan_cli.slots.base import RawCandidate, SearchSlot

logger = logging.getLogger("pan_cli")
_STOP_DRIVE_ERRORS = {
    ErrorCode.RATE_LIMITED,
    ErrorCode.QUARK_COOKIE_EXPIRED,
    ErrorCode.BDPAN_NOT_AUTHENTICATED,
    ErrorCode.BDPAN_NOT_FOUND,
}


@dataclass
class _InspectionBatch:
    attempted: set[str] = field(default_factory=set)
    request_count: int = 0
    rejected_codes: dict[tuple[DriveType, str], str] = field(default_factory=dict)
    blocked: dict[DriveType, PanCliError] = field(default_factory=dict)
    blocked_attempts: int = 0
    items: list[CandidateItem] = field(default_factory=list)

    def raise_if_blocked(self) -> None:
        if self.blocked and self.blocked_attempts == self.request_count and not self.items:
            raise next(iter(self.blocked.values()))


class SearchOrchestrator:
    """Coordinates Tier 1 slots, 4-stage funnel, Tier 2 fallback, and --more pagination."""

    def __init__(
        self,
        config: AppConfig,
        session_store: SessionStore,
        adapters: dict[DriveType, DriveAdapter],
        slots: Sequence[SearchSlot],
        *,
        sleep_fn: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.session_store = session_store
        self.adapters = adapters
        self.slots = list(slots)
        self.sleep_fn = sleep_fn

    async def search(
        self,
        query: str,
        *,
        drive_filter: DriveFilter = "all",
        limit: int | None = None,
        use_fallback: bool = False,
        slot_names: list[str] | None = None,
    ) -> tuple[SearchData, str, bool]:
        """Run full search + funnel; return (SearchData, session_id, fallback_triggered)."""
        budget = limit or self.config.funnel.default_inspect_limit
        primary = [
            slot
            for slot in self.slots
            if slot.tier == "primary" and (slot_names is None or slot.name in slot_names)
        ]
        raw, stats = await self._run_slots(primary, query)
        candidates = self._rank(raw, query, drive_filter)
        session_id = self.session_store.create_session(
            query=query, drive_filter=drive_filter, candidates=candidates, slot_stats=stats
        )
        after_dedup = len(candidates)
        batch = _InspectionBatch()
        await self._inspect(session_id, query, budget, batch)

        fallback = [slot for slot in self.slots if slot.tier == "fallback"]
        triggered = bool(fallback) and (
            use_fallback or len(batch.items) < self.config.pansou.fallback_min_valid
        )
        if triggered:
            extra, fallback_stats = await self._run_slots(fallback, query)
            stats.extend(fallback_stats)
            raw.extend(extra)
            # A rejected share code may be corrected by a fallback source without changing its ID.
            fallback_candidates = self._rank(extra, query, drive_filter)
            alternate_codes = {
                (cand.drive_type, cand.share_id): cand.passcode
                for cand in fallback_candidates
                if cand.passcode
            }
            merged = self._rank(raw, query, drive_filter)
            for candidate in merged:
                key = (candidate.drive_type, candidate.share_id)
                if key in batch.rejected_codes and alternate_codes.get(key) != candidate.passcode:
                    candidate.passcode = alternate_codes.get(key) or candidate.passcode
            after_dedup += self.session_store.append_candidates(session_id, merged)
            batch.items = [
                self.session_store.get_candidate(item.id, session_id)[3] or item
                for item in batch.items
            ]
            self.session_store.update_session_meta(
                session_id, fallback_triggered=True, slot_stats=stats
            )
            batch.attempted.difference_update(batch.rejected_codes.values())
            await self._inspect(session_id, query, budget - batch.request_count, batch)

        batch.raise_if_blocked()
        return (
            self._result(session_id, query, stats, len(raw), after_dedup, batch),
            session_id,
            triggered,
        )

    async def search_more(
        self,
        session_id: str,
        *,
        limit: int | None = None,
    ) -> tuple[SearchData, str, bool]:
        """Inspect next batch of pending candidates from an existing session."""
        session = self.session_store.get_session(session_id)
        budget = limit or self.config.funnel.default_inspect_limit
        pending = self.session_store.count_pending(session_id)
        batch = _InspectionBatch()
        await self._inspect(session_id, session["query"], budget, batch)
        batch.raise_if_blocked()
        stats = [SlotStat.model_validate(stat) for stat in session["slot_stats"]]
        result = self._result(session_id, session["query"], stats, pending, pending, batch)
        return result, session_id, session["fallback_triggered"]

    @staticmethod
    async def _run_slots(
        slots: list[SearchSlot], query: str
    ) -> tuple[list[RawCandidate], list[SlotStat]]:
        async def run(slot: SearchSlot) -> tuple[list[RawCandidate], SlotStat]:
            start = time.perf_counter()
            try:
                candidates = await slot.search(query, limit=20)
            except (TimeoutError, httpx.TimeoutException) as exc:
                return [], SlotStat(
                    slot=slot.name,
                    status="timeout",
                    error=str(exc) or type(exc).__name__,
                    ms=int((time.perf_counter() - start) * 1000),
                )
            except Exception as exc:
                return [], SlotStat(
                    slot=slot.name,
                    status="error",
                    error=str(exc) or type(exc).__name__,
                    ms=int((time.perf_counter() - start) * 1000),
                )
            return candidates, SlotStat(
                slot=slot.name,
                status="ok",
                count=len(candidates),
                ms=int((time.perf_counter() - start) * 1000),
            )

        results = await asyncio.gather(*(run(slot) for slot in slots))
        return [item for candidates, _ in results for item in candidates], [
            stat for _, stat in results
        ]

    @staticmethod
    def _rank(
        raw: list[RawCandidate], query: str, drive_filter: DriveFilter
    ) -> list[NormalizedCandidate]:
        ranked = deduplicate_and_score(raw, query=query)
        return [cand for cand in ranked if drive_filter == "all" or cand.drive_type == drive_filter]

    async def _inspect(
        self, session_id: str, query: str, budget: int, batch: _InspectionBatch
    ) -> None:
        if budget <= 0:
            return
        fetch_limit = self.session_store.count_pending(session_id) if batch.attempted else budget
        pending = self.session_store.get_pending_candidates(session_id, limit=fetch_limit)
        selected = [
            (short_id, candidate)
            for short_id, candidate in pending
            if short_id not in batch.attempted and candidate.drive_type not in batch.blocked
        ][:budget]
        semaphores = {
            drive: asyncio.Semaphore(max(1, self.config.funnel.per_drive_concurrency))
            for drive in self.adapters
        }

        async def inspect(short_id: str, candidate: NormalizedCandidate) -> None:
            drive = candidate.drive_type
            if drive not in semaphores:
                batch.attempted.add(short_id)
                self.session_store.mark_candidate_invalid(session_id, short_id, "drive_disabled")
                return
            async with semaphores[drive]:
                if drive in batch.blocked:
                    return
                low, high = self.config.funnel.jitter_ms
                if low or high:
                    await (self.sleep_fn or asyncio.sleep)(random.randint(low, high) / 1000)
                if drive in batch.blocked:
                    return
                batch.attempted.add(short_id)
                batch.request_count += 1
                try:
                    inspection = await self.adapters[drive].inspect_share(
                        candidate.share_url, passcode=candidate.passcode
                    )
                except PanCliError as exc:
                    if exc.code in _STOP_DRIVE_ERRORS:
                        batch.blocked.setdefault(drive, exc)
                        batch.blocked_attempts += 1
                    elif exc.code in {ErrorCode.SHARE_EXPIRED, ErrorCode.PASSCODE_INVALID}:
                        if exc.code == ErrorCode.PASSCODE_INVALID:
                            batch.rejected_codes[drive, candidate.share_id] = short_id
                        self.session_store.mark_candidate_invalid(
                            session_id, short_id, exc.code.value
                        )
                    logger.warning("验活失败（%s %s）：%s", drive, short_id, exc.code.value)
                    return
                except (TimeoutError, httpx.RequestError) as exc:
                    logger.warning("验活请求失败（%s %s）：%s", drive, short_id, type(exc).__name__)
                    return

                files = inspection.files
                if not files:
                    self.session_store.mark_candidate_invalid(session_id, short_id, "empty_share")
                    return
                item = CandidateItem(
                    id=short_id,
                    drive=drive,
                    sources=candidate.sources,
                    consensus_score=candidate.consensus_score,
                    source_title=candidate.source_title,
                    share_url=candidate.share_url,
                    passcode=candidate.passcode,
                    total_size_bytes=inspection.total_size_bytes,
                    total_size_human=format_size_human(inspection.total_size_bytes),
                    video_count=inspection.video_count,
                    has_subdirs=inspection.has_subdirs,
                    media_tags=extract_media_tags(candidate.source_title, files),
                    files_preview=files[:10],
                    warnings=detect_warnings(
                        query, files, clean_video_max_mb=self.config.post_save.clean_video_max_mb
                    ),
                )
                self.session_store.mark_candidate_valid(session_id, short_id, item)
                batch.items.append(item)

        await asyncio.gather(*(inspect(short_id, candidate) for short_id, candidate in selected))

    def _result(
        self,
        session_id: str,
        query: str,
        stats: list[SlotStat],
        raw_found: int,
        after_dedup: int,
        batch: _InspectionBatch,
    ) -> SearchData:
        return SearchData(
            query=query,
            summary=SearchSummary(
                raw_found=raw_found,
                after_dedup=after_dedup,
                inspected=batch.request_count,
                valid=len(batch.items),
                remaining_uninspected=self.session_store.count_pending(session_id),
            ),
            slot_stats=stats,
            candidates=sorted(
                batch.items, key=lambda item: (-item.consensus_score, int(item.id[1:]))
            ),
        )
