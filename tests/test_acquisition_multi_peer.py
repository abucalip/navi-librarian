"""Focused tests for multi-peer planning, work-stealing, auto-repair, and partial assembly."""
from __future__ import annotations

from types import SimpleNamespace

from acquisition import multi_peer
from acquisition.peer_reputation import ActivePeerRegistry, PeerReputationStore


def _make_peer(username: str, folder: str, tracks: list[tuple[str, int]], *, tier: str = "flac_16_44",
               speed: int = 500_000, free_slot: bool = True, queue_len: int = 0, rank: float = 0.0):
    return {
        "username": username,
        "folder": folder,
        "files": [{"filename": f"{folder}/{name}", "size": size, "quality_tier": tier} for name, size in tracks],
        "quality_summary": [tier],
        "average_quality_rank": rank,
        "upload_speed": speed,
        "has_free_upload_slot": free_slot,
        "queue_length": queue_len,
        "confidence": 0.9,
        "clear_match": True,
    }


def test_format_lock_rejects_mixed_lossless_lossy_and_hires():
    flac_cd = _make_peer("p1", "Album", [("01 - A.flac", 20_000_000)], tier="flac_16_44")
    flac_cd2 = _make_peer("p2", "Album", [("01 - A.flac", 20_100_000)], tier="flac_cd")
    flac_hi = _make_peer("p3", "Album", [("01 - A.flac", 60_000_000)], tier="flac_hires")
    mp3_320 = _make_peer("p4", "Album", [("01 - A.mp3", 8_000_000)], tier="mp3_320")

    assert multi_peer.are_candidates_format_compatible(flac_cd, flac_cd2) is True
    assert multi_peer.are_candidates_format_compatible(flac_cd, flac_hi) is False
    assert multi_peer.are_candidates_format_compatible(flac_cd, mp3_320) is False
    assert multi_peer.is_file_size_compatible(20_000_000, 21_000_000) is True
    assert multi_peer.is_file_size_compatible(20_000_000, 2_000_000) is False


def test_build_multi_peer_plan_caps_peers_and_seeds_work_stealing_pool():
    tracks = [(f"0{i} - Track {i}.flac", 20_000_000 + i * 1000) for i in range(1, 9)]
    p1 = _make_peer("peer1", "Artist/AlbumA", tracks, speed=1_000_000)
    p2 = _make_peer("peer2", "Music/AlbumB", tracks, speed=900_000)
    p3 = _make_peer("peer3", "FLAC/AlbumC", tracks, speed=800_000)
    p4 = _make_peer("peer4", "Extra/AlbumD", tracks, speed=700_000)
    p_mp3 = _make_peer("peer_mp3", "MP3/AlbumE", [(f"0{i} - Track {i}.mp3", 7_000_000) for i in range(1, 9)], tier="mp3_320")
    p_queued = _make_peer("peer_busy", "Q/AlbumF", tracks, free_slot=False, queue_len=5)

    planned, initial_queues = multi_peer.build_multi_peer_plan(
        p1, [p_mp3, p_queued, p2, p3, p4], max_peers=3, initial_tracks_per_peer=2
    )
    assert planned["multi_peer"] is True
    # Capped at 3 peers, skipping MP3 and queued peer.
    assert set(initial_queues.keys()) == {"peer1", "peer2", "peer3"}
    assert all(len(q) == 2 for q in initial_queues.values())
    # 6 tracks seeded initially, 2 remain unassigned in the work-stealing pool.
    unassigned = [f for f in planned["files"] if f.get("unassigned")]
    assert len(unassigned) == 2


def test_assemble_partial_album_candidate_combines_compatible_partials():
    p1 = _make_peer("p1", "DirA", [
        ("01 - One.flac", 20_000_000),
        ("02 - Two.flac", 21_000_000),
        ("03 - Three.flac", 22_000_000),
    ], tier="flac_16_44")
    p2 = _make_peer("p2", "DirB", [
        ("04 - Four.flac", 23_000_000),
        ("05 - Five.flac", 24_000_000),
        ("06 - Six.flac", 25_000_000),
    ], tier="flac_cd")
    p_mp3 = _make_peer("p3", "DirC", [
        ("07 - Seven.mp3", 8_000_000),
    ], tier="mp3_320")
    for p in (p1, p2, p_mp3):
        p["clear_match"] = False

    assembled = multi_peer.assemble_partial_album_candidate(
        [p1, p2, p_mp3], expected_track_count=6
    )
    assert assembled is not None
    assert assembled["assembled_from_partials"] is True
    assert assembled["multi_peer"] is True
    assert len(assembled["files"]) == 6
    # Never pulls in the MP3 track from p3.
    assert all(f["filename"].endswith(".flac") for f in assembled["files"])
    assert set(assembled["active_peers"]) == {"p1", "p2"}


def test_coordinator_work_stealing_auto_repair_queue_stall_demotion_and_straggler(tmp_path):
    tracks = [(f"0{i} - Track {i}.flac", 20_000_000) for i in range(1, 6)]
    p1 = _make_peer("peer1", "Dir1", tracks, speed=1_000_000)
    p2 = _make_peer("peer2", "Dir2", tracks, speed=900_000)
    p3 = _make_peer("peer3", "Dir3", tracks, speed=800_000)

    planned, _ = multi_peer.build_multi_peer_plan(p1, [p2, p3], max_peers=2, initial_tracks_per_peer=2)
    # 4 tracks assigned (2 on peer1, 2 on peer2), 1 track unassigned.
    rep = PeerReputationStore(tmp_path / "rep.db")
    reg = ActivePeerRegistry()
    coord = multi_peer.MultiPeerCoordinator(
        reputation=rep, active_peers=reg, job_id="a:b",
        queue_stall_seconds=20.0, demote_strikes=2,
        straggler_queue_seconds=10.0, straggler_slow_seconds=10.0,
    )

    # 1. peer1 finishes both of its tracks; peer2 has track 2 failed and track 4 queued.
    f0 = planned["files"][0]["filename"]
    f1 = planned["files"][1]["filename"]
    f2 = planned["files"][2]["filename"]
    f3 = planned["files"][3]["filename"]
    tracked = {
        "peer1": [
            {"filename": f0, "state": "Completed, Succeeded", "size": 20_000_000, "bytesTransferred": 20_000_000, "averageSpeed": 1_500_000},
            {"filename": f2, "state": "Completed, Succeeded", "size": 20_000_000, "bytesTransferred": 20_000_000, "averageSpeed": 1_600_000},
        ],
        "peer2": [
            {"filename": f1, "state": "Completed, Rejected", "size": 20_000_000, "bytesTransferred": 0},
            {"filename": f3, "state": "Queued, Remotely", "size": 20_000_000, "bytesTransferred": 0},
        ],
    }
    actions = coord.plan_actions(planned, tracked, now=100.0)
    reasons = {a["reason"] for a in actions}
    # Failed track auto-repaired (#2) AND unassigned pool track assigned to idle peer1 (#1)!
    assert "failed_auto_repair" in reasons
    assert "work_steal_pool" in reasons
    # Reputation recorded completion for peer1 and failure for peer2 (#6).
    assert rep.score_peer("peer1").observed is True
    assert rep.score_peer("peer2").observed is True

    # 2. Queue-stall escalation (#3) after 25s on peer2's queued track.
    actions_later = coord.plan_actions(planned, tracked, now=125.0)
    assert any(a["reason"] == "queue_stall" for a in actions_later)
    # Second strike demotes peer2 (#4).
    assert "peer2" in coord.demoted_peers


def test_coordinator_straggler_reassignment_on_slow_final_track():
    tracks = [(f"0{i} - Track {i}.flac", 20_000_000) for i in range(1, 4)]
    p1 = _make_peer("peer1", "Dir1", tracks)
    p2 = _make_peer("peer2", "Dir2", tracks)
    planned, _ = multi_peer.build_multi_peer_plan(p1, [p2], max_peers=2, initial_tracks_per_peer=1)
    # Assign track 3 to peer1 too so 2 tracks done on peer1, 1 slow straggler on peer2.
    planned["files"][2]["unassigned"] = False

    coord = multi_peer.MultiPeerCoordinator(straggler_slow_seconds=10.0)
    tracked = {
        "peer1": [
            {"filename": planned["files"][0]["filename"], "state": "Succeeded", "size": 20_000_000, "bytesTransferred": 20_000_000, "averageSpeed": 2_000_000},
            {"filename": planned["files"][2]["filename"], "state": "Succeeded", "size": 20_000_000, "bytesTransferred": 20_000_000, "averageSpeed": 2_000_000},
        ],
        "peer2": [
            {"filename": planned["files"][1]["filename"], "state": "InProgress", "size": 20_000_000, "bytesTransferred": 2_000_000, "averageSpeed": 120_000},
        ],
    }
    assert coord.plan_actions(planned, tracked, now=100.0) == []
    actions = coord.plan_actions(planned, tracked, now=112.0)
    assert len(actions) == 1
    assert actions[0]["reason"] == "straggler_slow"
    assert actions[0]["to_peer"] == "peer1"


def test_apply_coordinator_actions_enforces_cancel_before_move():
    candidate = {
        "username": "peer1",
        "folder": "Dir1",
        "files": [{"filename": "Dir1/01 - A.flac", "size": 1000}],
    }
    action = {
        "action": "reassign",
        "track_index": 0,
        "from_peer": "peer1",
        "to_peer": "peer2",
        "target_file": {"filename": "Dir2/01 - A.flac", "size": 1000},
        "folder": "Dir2",
        "reason": "queue_stall",
    }
    queued_calls = []

    def fake_transfers(_url, _hdrs, _peer):
        return [{"id": "tx-1", "filename": "Dir1/01 - A.flac", "state": "Queued"}]

    # Cancel returns HTTP 500 -> must NOT enqueue on peer2!
    failing_http = SimpleNamespace(delete=lambda *a, **kw: SimpleNamespace(status_code=500))
    updated, applied = multi_peer.apply_coordinator_actions(
        candidate, [action],
        base_url="http://slskd", headers={},
        download_transfer_files=fake_transfers,
        queue_files=lambda *a: queued_calls.append(a),
        http_client=failing_http,
    )
    assert applied == 0
    assert queued_calls == []

    # Cancel returns HTTP 204 -> safe to enqueue on peer2!
    ok_http = SimpleNamespace(delete=lambda *a, **kw: SimpleNamespace(status_code=204))
    updated, applied = multi_peer.apply_coordinator_actions(
        candidate, [action],
        base_url="http://slskd", headers={},
        download_transfer_files=fake_transfers,
        queue_files=lambda *a: queued_calls.append(a),
        http_client=ok_http,
    )
    assert applied == 1
    assert len(queued_calls) == 1
    assert updated["files"][0]["peer_override"] == "peer2"
    assert updated["multi_peer"] is True
