"""Search orchestration, 4-stage funnel, rate-limited inspection, and fallback control (Spec 08)."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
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
    MediaTypeFilter,
    NormalizedCandidate,
    RemoteFile,
    SearchData,
    SearchSummary,
    ShareInspection,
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
        aliases: list[str] | None = None,
        drive_filter: DriveFilter = "all",
        media_type: MediaTypeFilter = "all",
        limit: int | None = None,
        use_fallback: bool = False,
        slot_names: list[str] | None = None,
    ) -> tuple[SearchData, str, bool]:
        """Run full search + funnel; return (SearchData, session_id, fallback_triggered)."""
        budget = limit or self.config.funnel.default_inspect_limit
        terms = list(dict.fromkeys([query, *(a.strip() for a in (aliases or []) if a.strip())]))
        primary = [
            slot
            for slot in self.slots
            if slot.tier == "primary" and (slot_names is None or slot.name in slot_names)
        ]
        fallback = [slot for slot in self.slots if slot.tier == "fallback"]
        aggregate = bool(fallback) and (use_fallback or self.config.funnel.aggregate)
        if aggregate:
            # 聚合源与自建源并行抓取，避免"有效数够了就不查聚合源"。
            (raw, stats), (extra, fallback_stats) = await asyncio.gather(
                self._run_slots_multi(primary, terms),
                self._run_slots_multi(fallback, terms),
            )
            stats.extend(fallback_stats)
            raw.extend(extra)
        else:
            raw, stats = await self._run_slots_multi(primary, terms)

        candidates = self._rank(raw, query, drive_filter, media_type)
        session_id = self.session_store.create_session(
            query=query,
            drive_filter=drive_filter,
            candidates=candidates,
            fallback_triggered=aggregate,
            slot_stats=stats,
        )
        after_dedup = len(candidates)
        batch = _InspectionBatch()
        async with AsyncExitStack() as stack:
            for adapter in self.adapters.values():
                await stack.enter_async_context(adapter.session_scope())
            await self._inspect(session_id, query, budget, batch, media_type)

            triggered = aggregate
            if not aggregate:
                triggered = bool(fallback) and (
                    use_fallback or len(batch.items) < self.config.pansou.fallback_min_valid
                )
            if triggered and not aggregate:
                extra, fallback_stats = await self._run_slots_multi(fallback, terms)
                stats.extend(fallback_stats)
                raw.extend(extra)
                # A rejected share code may be corrected by a fallback source without changing ID.
                fallback_candidates = self._rank(extra, query, drive_filter, media_type)
                alternate_codes = {
                    (cand.drive_type, cand.share_id): cand.passcode
                    for cand in fallback_candidates
                    if cand.passcode
                }
                merged = self._rank(raw, query, drive_filter, media_type)
                for candidate in merged:
                    key = (candidate.drive_type, candidate.share_id)
                    if (
                        key in batch.rejected_codes
                        and alternate_codes.get(key) != candidate.passcode
                    ):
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
                await self._inspect(
                    session_id, query, budget - batch.request_count, batch, media_type
                )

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
        async with AsyncExitStack() as stack:
            for adapter in self.adapters.values():
                await stack.enter_async_context(adapter.session_scope())
            await self._inspect(session_id, session["query"], budget, batch)
        batch.raise_if_blocked()
        stats = [SlotStat.model_validate(stat) for stat in session["slot_stats"]]
        result = self._result(session_id, session["query"], stats, pending, pending, batch)
        return result, session_id, session["fallback_triggered"]

    async def _run_slots_multi(
        self, slots: list[SearchSlot], terms: list[str]
    ) -> tuple[list[RawCandidate], list[SlotStat]]:
        if len(terms) <= 1:
            return await self._run_slots(slots, terms[0])
        per_term = await asyncio.gather(*(self._run_slots(slots, term) for term in terms))
        merged_raw = [cand for raw, _ in per_term for cand in raw]
        aggregated: dict[str, SlotStat] = {}
        for _, stats in per_term:
            for stat in stats:
                prev = aggregated.get(stat.slot)
                if prev is None:
                    aggregated[stat.slot] = stat.model_copy()
                else:
                    prev.count += stat.count
                    prev.ms += stat.ms
                    if stat.status == "ok":
                        prev.status = "ok"
                        prev.error = None
                    elif prev.status != "ok" and stat.error:
                        prev.error = stat.error
        return merged_raw, list(aggregated.values())

    @staticmethod
    async def _run_slots(
        slots: list[SearchSlot], query: str
    ) -> tuple[list[RawCandidate], list[SlotStat]]:
        async def run(slot: SearchSlot) -> tuple[list[RawCandidate], SlotStat]:
            start = time.perf_counter()
            try:
                candidates = await slot.search(query, limit=100)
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
        raw: list[RawCandidate],
        query: str,
        drive_filter: DriveFilter,
        media_type: MediaTypeFilter = "all",
    ) -> list[NormalizedCandidate]:
        ranked = deduplicate_and_score(raw, query=query, media_type=media_type)
        return [cand for cand in ranked if drive_filter == "all" or cand.drive_type == drive_filter]

    @staticmethod
    def _aggregated(candidate: NormalizedCandidate) -> bool:
        return any(source.startswith("pansou") for source in candidate.sources)

    def _select_balanced(
        self, available: list[tuple[str, NormalizedCandidate]], budget: int
    ) -> list[tuple[str, NormalizedCandidate]]:
        """Pick the inspect batch honoring the featured:aggregated mix (e.g. 6:4)."""
        if budget <= 0:
            return []
        featured_share, aggregated_share = self.config.funnel.source_mix
        total = featured_share + aggregated_share
        if total <= 0:
            return available[:budget]
        featured = [item for item in available if not self._aggregated(item[1])]
        aggregated = [item for item in available if self._aggregated(item[1])]
        quota = min(budget, round(budget * featured_share / total))
        selected = featured[:quota]
        selected.extend(aggregated[: budget - len(selected)])
        if len(selected) < budget:
            chosen = {short_id for short_id, _ in selected}
            leftovers = [item for item in available if item[0] not in chosen]
            selected.extend(leftovers[: budget - len(selected)])
        return selected

    @staticmethod
    def _best_quality_files(files: list[RemoteFile]) -> list[RemoteFile]:
        """Put the highest-resolution video first so media tags reflect the real quality."""
        videos = [file for file in files if file.is_video]
        if len(videos) <= 1:
            return files

        def weight(file: RemoteFile) -> int:
            name = file.name.casefold()
            if "2160p" in name or "4k" in name:
                return 3
            if "1080p" in name:
                return 2
            if "720p" in name:
                return 1
            return 0

        best = max(videos, key=weight)
        return [best, *(file for file in files if file is not best)]

    async def _expand_nested(
        self,
        adapter: DriveAdapter,
        candidate: NormalizedCandidate,
        inspection: ShareInspection,
    ) -> ShareInspection:
        """Drill into root folders so the candidate carries real files and quality info."""
        if any(file.is_video for file in inspection.files):
            return inspection
        folders = [file for file in inspection.files if file.is_dir][:3]
        if not folders:
            return inspection

        expanded: list[RemoteFile] = []
        budget = [4]

        async def walk(folder_path: str, depth: int) -> None:
            if budget[0] <= 0:
                return
            budget[0] -= 1
            try:
                inner = await adapter.inspect_share(
                    candidate.share_url,
                    passcode=candidate.passcode,
                    sub_dir=folder_path,
                )
            except PanCliError as exc:
                if exc.code in _STOP_DRIVE_ERRORS:
                    raise
                return
            for entry in inner.files:
                path = f"{folder_path}/{entry.name}"
                expanded.append(entry.model_copy(update={"path": path}))
                if entry.is_dir and depth > 1:
                    await walk(path, depth - 1)

        for folder in folders:
            await walk(f"/{folder.name}", 2)
        if not expanded:
            return inspection
        return inspection.model_copy(
            update={
                "files": expanded,
                "total_size_bytes": sum(file.size_bytes for file in expanded if not file.is_dir),
                "video_count": sum(1 for file in expanded if file.is_video),
                "has_subdirs": any(file.is_dir for file in expanded),
            }
        )

    async def _inspect(
        self,
        session_id: str,
        query: str,
        budget: int,
        batch: _InspectionBatch,
        media_type: MediaTypeFilter = "all",
    ) -> None:
        if budget <= 0:
            return
        target = len(batch.items) + budget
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
                    inspection = await self._expand_nested(
                        self.adapters[drive], candidate, inspection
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
                    else:
                        # 其他失败（如 TRANSFER_FAILED）也要出队，否则会卡住待检队列。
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
                if not any(file.is_video for file in files) and not any(
                    file.size_bytes for file in files
                ):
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
                    media_tags=extract_media_tags(
                        candidate.source_title, self._best_quality_files(files)
                    ),
                    files_preview=files[:10],
                    warnings=detect_warnings(
                        query, files, clean_video_max_mb=self.config.post_save.clean_video_max_mb
                    ),
                )
                if media_type == "movie" and (item.video_count == 0 or item.video_count > 5):
                    self.session_store.mark_candidate_invalid(
                        session_id, short_id, "media_type_mismatch"
                    )
                    return
                self.session_store.mark_candidate_valid(session_id, short_id, item)
                batch.items.append(item)

        while (
            len(batch.items) < target and batch.request_count < self.config.funnel.max_inspections
        ):
            pending_count = self.session_store.count_pending(session_id)
            if pending_count <= 0:
                break
            needed = target - len(batch.items)
            fetch_limit = min(pending_count, max(needed * 3, needed))
            pending = self.session_store.get_pending_candidates(session_id, limit=fetch_limit)
            available = [
                (short_id, candidate)
                for short_id, candidate in pending
                if short_id not in batch.attempted and candidate.drive_type not in batch.blocked
            ]
            if not available:
                break
            selected = self._select_balanced(available, needed)
            before_requests = batch.request_count
            await asyncio.gather(
                *(inspect(short_id, candidate) for short_id, candidate in selected)
            )
            if batch.request_count == before_requests:
                break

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
