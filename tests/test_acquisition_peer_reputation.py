"""Focused tests for peer reputation memory and cross-job peer spreading."""
from __future__ import annotations

from acquisition.peer_reputation import (
    DECAY_HALF_LIFE_SECONDS,
    ActivePeerRegistry,
    PeerReputationStore,
    rank_candidates,
)


def test_peer_reputation_tracks_ema_speed_and_reliability(tmp_path):
    db_path = tmp_path / "discovery.db"
    now = 1_700_000_000.0
    store = PeerReputationStore(db_path, clock=lambda: now)

    store.record_completion("PeerFast", speed_bps=1_000_000, ttfb_seconds=2.0, now=now)
    store.record_completion("PeerFast", speed_bps=2_000_000, ttfb_seconds=4.0, now=now + 10)

    score = store.score_peer("peerfast", advertised_speed=50_000, now=now + 20)
    assert score.observed is True
    assert score.in_cooldown is False
    # Observed EMA (~1.35 MB/s) overrides stale advertised 50 KB/s.
    assert score.effective_speed_bps > 1_200_000
    assert score.reliability > 0.7

    peers = store.list_peers(now=now + 20)
    assert len(peers) == 1
    assert peers[0]["username"] == "PeerFast"
    assert peers[0]["in_cooldown"] is False


def test_peer_reputation_cooldown_and_decay(tmp_path):
    db_path = tmp_path / "discovery.db"
    now = 1_700_000_000.0
    store = PeerReputationStore(db_path, clock=lambda: now)

    store.record_failure("PeerFlaky", now=now)
    assert store.score_peer("PeerFlaky", now=now).in_cooldown is False

    store.record_failure("PeerFlaky", now=now + 5)
    score = store.score_peer("PeerFlaky", now=now + 10)
    assert score.in_cooldown is True
    assert score.cooldown_remaining_seconds > 0

    # After cooldown expires and half-life passes, cooldown clears and failures decay.
    later = now + DECAY_HALF_LIFE_SECONDS
    later_score = store.score_peer("PeerFlaky", now=later)
    assert later_score.in_cooldown is False

    # A clean completion immediately clears active cooldown.
    store.record_failure("PeerFlaky", now=later)
    store.record_failure("PeerFlaky", now=later + 1)
    assert store.score_peer("PeerFlaky", now=later + 2).in_cooldown is True
    store.record_completion("PeerFlaky", speed_bps=800_000, now=later + 3)
    assert store.score_peer("PeerFlaky", now=later + 4).in_cooldown is False


def test_active_peer_registry_spreads_concurrent_jobs(tmp_path):
    db_path = tmp_path / "discovery.db"
    now = 1_700_000_000.0
    rep = PeerReputationStore(db_path, clock=lambda: now)
    registry = ActivePeerRegistry()

    registry.acquire_peer("artist1:album1", "SuperSeeder")
    assert registry.active_job_count("superseeder") == 1
    assert registry.active_job_count("superseeder", exclude_job="artist1:album1") == 0
    assert "superseeder" in registry.busy_peers(exclude_job="artist2:album2")

    candidates = [
        {"username": "SuperSeeder", "average_quality_rank": 0, "upload_speed": 5_000_000, "clear_match": True},
        {"username": "IdlePeer", "average_quality_rank": 0, "upload_speed": 1_000_000, "clear_match": True},
    ]
    ranked = rank_candidates(
        candidates, reputation=rep, active_peers=registry, exclude_job="artist2:album2", now=now
    )
    assert [c["username"] for c in ranked] == ["IdlePeer", "SuperSeeder"]

    registry.release_job("artist1:album1")
    assert registry.active_job_count("SuperSeeder") == 0


def test_rank_candidates_prefers_observed_speed_and_demotes_cooldown(tmp_path):
    db_path = tmp_path / "discovery.db"
    now = 1_700_000_000.0
    rep = PeerReputationStore(db_path, clock=lambda: now)

    rep.record_failure("CooldownPeer", now=now)
    rep.record_failure("CooldownPeer", now=now + 1)
    rep.record_completion("ProvenFast", speed_bps=2_500_000, now=now + 2)
    rep.record_slow_switch("ThrottledPeer", speed_bps=40_000, now=now + 2)

    candidates = [
        {"username": "CooldownPeer", "average_quality_rank": 0, "upload_speed": 9_000_000, "clear_match": True},
        {"username": "ThrottledPeer", "average_quality_rank": 0, "upload_speed": 8_000_000, "clear_match": True},
        {"username": "ProvenFast", "average_quality_rank": 0, "upload_speed": 100_000, "clear_match": True},
        {"username": "LowerQuality", "average_quality_rank": 2, "upload_speed": 9_000_000, "clear_match": True},
    ]
    ranked = rank_candidates(candidates, reputation=rep, now=now + 5)
    # Quality tier stays primary, observed fast beats throttled, cooldown goes last.
    assert [c["username"] for c in ranked] == [
        "ProvenFast",
        "ThrottledPeer",
        "LowerQuality",
        "CooldownPeer",
    ]
