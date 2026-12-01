import asyncio

from conftest import FakeDriveAdapter, FakeSearchSlot
from pan_cli.config import AppConfig
from pan_cli.core.orchestrator import SearchOrchestrator
from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import DriveType
from pan_cli.session_db import SessionStore
from pan_cli.slots.base import RawCandidate


def _raw(number: int, drive: DriveType = "quark", source: str = "sidhub") -> RawCandidate:
    host = "pan.quark.cn" if drive == "quark" else "pan.baidu.com"
    return RawCandidate(
        source=source,
        source_title="Sample Movie",
        share_url=f"https://{host}/s/film{number}",
        drive_type=drive,
    )


def _orchestrator(tmp_config: AppConfig, slots, adapters=None) -> SearchOrchestrator:
    return SearchOrchestrator(
        tmp_config,
        SessionStore(tmp_config.resolved_db_path()),
        adapters if adapters is not None else {"quark": FakeDriveAdapter()},
        slots,
    )


async def test_search_isolates_slot_errors_and_records_slot_stats(tmp_config: AppConfig):
    slots = [
        FakeSearchSlot("ready", results=[_raw(1)]),
        FakeSearchSlot("slow", error=TimeoutError("slot timed out")),
        FakeSearchSlot("pansou", error=PanCliError(ErrorCode.PANSOU_UNREACHABLE, "service down")),
    ]

    data, _, _ = await _orchestrator(tmp_config, slots).search("Sample Movie")

    assert [candidate.id for candidate in data.candidates] == ["c1"]
    assert {stat.slot: (stat.status, stat.count, stat.error) for stat in data.slot_stats} == {
        "ready": ("ok", 1, None),
        "slow": ("timeout", 0, "slot timed out"),
        "pansou": ("error", 0, "service down"),
    }


async def test_search_respects_inspect_limit_and_remaining_count(tmp_config: AppConfig):
    slot = FakeSearchSlot("sidhub", results=[_raw(i) for i in range(10)])

    data, _, _ = await _orchestrator(tmp_config, [slot]).search("Sample Movie", limit=3)

    assert data.summary.model_dump() == {
        "raw_found": 10,
        "after_dedup": 10,
        "inspected": 3,
        "valid": 3,
        "remaining_uninspected": 7,
    }

    class AliasSlot(FakeSearchSlot):
        async def search(self, keyword: str, limit: int = 20):
            return [_raw(99 if keyword == "别名" else 1)]

    aliased, _, _ = await _orchestrator(tmp_config, [AliasSlot("sidhub")]).search(
        "主片名", aliases=["别名"], limit=5
    )
    assert [c.share_url for c in aliased.candidates] == [
        "https://pan.quark.cn/s/film1",
        "https://pan.quark.cn/s/film99",
    ]


async def test_search_triggers_fallback_when_valid_below_threshold(tmp_config: AppConfig):
    fallback = FakeSearchSlot(
        "pansou_fallback",
        tier="fallback",
        results=[_raw(1, source="pansou:tg"), _raw(4)],
    )
    primary = FakeSearchSlot("sidhub", results=[_raw(1)])
    orchestrator = _orchestrator(tmp_config, [primary, fallback])

    data, sid, triggered = await orchestrator.search("Sample Movie")

    assert triggered is True
    assert orchestrator.session_store.get_session(sid)["fallback_triggered"] is True
    assert [stat.slot for stat in data.slot_stats] == ["sidhub", "pansou_fallback"]
    assert [candidate.id for candidate in data.candidates] == ["c1", "c2"]
    assert data.summary.after_dedup == 2

    primary = FakeSearchSlot("sidhub", results=[_raw(i) for i in range(1, 4)])
    data, _, triggered = await _orchestrator(tmp_config, [primary, fallback]).search("Sample Movie")

    assert triggered is False
    assert [stat.slot for stat in data.slot_stats] == ["sidhub"]
    assert data.summary.valid == 3


async def test_search_more_inspects_next_pending_batch_without_rescrape(tmp_config: AppConfig):
    slot = FakeSearchSlot("sidhub", results=[_raw(i) for i in range(6)])
    orchestrator = _orchestrator(tmp_config, [slot])
    _, sid, _ = await orchestrator.search("Sample Movie", limit=2)

    class UnavailableSlot(FakeSearchSlot):
        async def search(self, keyword: str, limit: int = 20):
            raise asyncio.CancelledError("search --more must not run a slot")

    next_invocation = _orchestrator(tmp_config, [UnavailableSlot("sidhub")])
    data, resolved, _ = await next_invocation.search_more(sid, limit=2)

    assert resolved == sid
    assert [candidate.id for candidate in data.candidates] == ["c3", "c4"]
    assert data.summary.remaining_uninspected == 2


async def test_drive_filter_limits_candidates_to_selected_drive(tmp_config: AppConfig):
    class UnavailableDrive(FakeDriveAdapter):
        async def inspect_share(self, share_url, passcode=None, sub_dir=None):
            raise AssertionError("Baidu should not be inspected with a Quark-only filter")

    slots = [FakeSearchSlot("sidhub", results=[_raw(1, "baidu"), _raw(2, "quark")])]
    adapters = {"quark": FakeDriveAdapter(), "baidu": UnavailableDrive("baidu")}

    data, _, _ = await _orchestrator(tmp_config, slots, adapters).search(
        "Sample Movie", drive_filter="quark"
    )

    assert [item.drive for item in data.candidates] == ["quark"]
    assert data.summary.after_dedup == 1


async def test_per_drive_concurrency_semaphore_never_exceeds_limit(tmp_config: AppConfig):
    ready = asyncio.Event()

    class ConcurrentDrive(FakeDriveAdapter):
        active = 0
        max_active = 0

        async def inspect_share(self, share_url, passcode=None, sub_dir=None):
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            try:
                if self.active == 2:
                    ready.set()
                await ready.wait()
                return await super().inspect_share(share_url, passcode, sub_dir)
            finally:
                self.active -= 1

    tmp_config.funnel.per_drive_concurrency = 2
    drive = ConcurrentDrive()
    slots = [FakeSearchSlot("sidhub", results=[_raw(i) for i in range(6)])]
    orchestrator = _orchestrator(tmp_config, slots, {"quark": drive})

    data, _, _ = await asyncio.wait_for(orchestrator.search("Sample Movie"), 2)

    assert data.summary.valid == 6
    assert 1 <= drive.max_active <= 2


async def test_rate_limited_stops_further_inspection_and_keeps_valid_results(tmp_config: AppConfig):
    class RateLimitedDrive(FakeDriveAdapter):
        async def inspect_share(self, share_url, passcode=None, sub_dir=None):
            if share_url.endswith("film2"):
                raise PanCliError(ErrorCode.RATE_LIMITED, "rate limited")
            if share_url.endswith("film3"):
                raise AssertionError("No further Quark request after RATE_LIMITED")
            return await super().inspect_share(share_url, passcode, sub_dir)

    slots = [FakeSearchSlot("sidhub", results=[_raw(i) for i in range(1, 4)])]
    orchestrator = _orchestrator(tmp_config, slots, {"quark": RateLimitedDrive()})

    data, _, _ = await orchestrator.search("Sample Movie")

    assert [item.id for item in data.candidates] == ["c1"]
    assert data.summary.inspected == 2
    assert data.summary.remaining_uninspected == 2
