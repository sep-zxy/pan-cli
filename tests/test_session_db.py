from pathlib import Path

import pytest

from pan_cli.errors import ErrorCode, PanCliError
from pan_cli.models import CandidateItem, NormalizedCandidate, SlotStat
from pan_cli.session_db import SessionStore


def _candidate(name: str, score: int = 50) -> NormalizedCandidate:
    return NormalizedCandidate(
        drive_type="quark",
        share_id=name,
        share_url=f"https://pan.quark.cn/s/{name}",
        passcode="1234",
        sources=["pansou:quarktv"],
        source_title=f"影片 {name}",
        consensus_score=score,
        extra_tags=["4K"],
    )


def test_create_session_assigns_sequential_short_ids_and_persists_meta(tmp_path: Path):
    path = tmp_path / "nested" / "sessions.db"
    store = SessionStore(path)
    candidates = [_candidate(name) for name in ("movie1", "movie2", "movie3")]
    stat = SlotStat(slot="pansou_primary", status="ok", count=3, ms=12)
    session_id = store.create_session(
        query="影片", drive_filter="quark", candidates=candidates, slot_stats=[stat]
    )

    restored = SessionStore(path)
    prefix, _, identifier = session_id.partition("_")
    assert prefix == "sess" and len(identifier) == 8
    assert set(identifier) <= set("0123456789abcdef")
    assert restored.count_pending(session_id) == 3
    assert restored.get_pending_candidates(session_id) == list(
        zip(["c1", "c2", "c3"], candidates, strict=True)
    )
    meta = restored.get_session(session_id)
    assert meta.pop("created_at") > 0
    assert meta == {
        "session_id": session_id,
        "query": "影片",
        "drive_filter": "quark",
        "fallback_triggered": False,
        "slot_stats": [stat.model_dump()],
    }


def test_get_pending_candidates_respects_rank_order_and_limit(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db")
    candidates = [_candidate(f"movie{i}", score) for i, score in enumerate([40, 90, 70, 48, 10])]
    session_id = store.create_session(query="影片", drive_filter="all", candidates=candidates)

    assert store.get_pending_candidates(session_id, limit=2) == [
        ("c2", candidates[1]),
        ("c3", candidates[2]),
    ]


def test_mark_valid_and_invalid_updates_pending_queue_and_get_candidate(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db")
    first, second, third = [_candidate(f"movie{i}") for i in range(3)]
    session_id = store.create_session(
        query="影片", drive_filter="all", candidates=[first, second, third]
    )
    item = CandidateItem(
        id="c1",
        drive=first.drive_type,
        sources=first.sources,
        consensus_score=first.consensus_score,
        source_title=first.source_title,
        share_url=first.share_url,
        passcode=first.passcode,
        total_size_bytes=1024**3,
        total_size_human="1.0 GB",
        video_count=1,
        has_subdirs=False,
    )

    store.mark_candidate_valid(session_id, "c1", item)
    store.mark_candidate_invalid(session_id, "c2", "share expired")

    assert store.count_pending(session_id) == 1
    assert store.get_pending_candidates(session_id) == [("c3", third)]
    assert store.get_candidate("c1") == (session_id, "valid", first, item)
    assert store.get_candidate("c2") == (session_id, "invalid", second, None)


def test_get_candidate_defaults_to_latest_session(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db")
    store.create_session(query="第一部", drive_filter="all", candidates=[_candidate("first")])
    second = _candidate("second")
    session_id = store.create_session(query="第二部", drive_filter="all", candidates=[second])

    assert store.get_candidate("c1", session_id=None) == (session_id, "pending", second, None)


def test_missing_candidate_raises_candidate_not_found(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db")
    store.create_session(query="影片", drive_filter="all", candidates=[])

    with pytest.raises(PanCliError) as exc:
        store.get_candidate("c99")
    assert exc.value.code == ErrorCode.CANDIDATE_NOT_FOUND


def test_expired_session_is_purged_and_raises_session_expired(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db", ttl_hours=0)
    session_id = store.create_session(
        query="影片", drive_filter="all", candidates=[_candidate("old")]
    )

    with pytest.raises(PanCliError) as exc:
        store.get_session(session_id)
    assert exc.value.code == ErrorCode.SESSION_EXPIRED
    assert store.count_pending(session_id) == 0

    with pytest.raises(PanCliError) as exc:
        store.get_latest_session_id()
    assert exc.value.code == ErrorCode.SESSION_EXPIRED


def test_update_session_meta_updates_fallback_and_slot_stats(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions.db")
    session_id = store.create_session(query="影片", drive_filter="all", candidates=[])
    stats = [SlotStat(slot="pansou_fallback", status="ok", count=1)]

    store.update_session_meta(session_id, fallback_triggered=True, slot_stats=stats)
    store.update_session_meta(session_id, slot_stats=stats)

    meta = store.get_session(session_id)
    assert meta["fallback_triggered"] is True
    assert meta["slot_stats"] == [stat.model_dump() for stat in stats]
