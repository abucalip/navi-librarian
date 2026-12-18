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

    state = "Queued"

    def fake_transfers(_url, _hdrs, _peer):
        if _peer != "peer1":
            return []
        return [{"id": "tx-1", "filename": "Dir1/01 - A.flac", "state": state}]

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

    # A successful HTTP response alone does not establish cancellation.
    for state in ("Queued", "Completed, Succeeded"):
        _, applied = multi_peer.apply_coordinator_actions(
            candidate, [action], base_url="http://slskd", headers={},
            download_transfer_files=fake_transfers, queue_files=lambda *a: queued_calls.append(a),
            http_client=SimpleNamespace(delete=lambda *a, **kw: SimpleNamespace(status_code=204)),
        )
        assert applied == 0 and not queued_calls

    state = "Queued"

    def cancel(*args, **kwargs):
        nonlocal state
        state = "Completed, Cancelled"
        return SimpleNamespace(status_code=204)

    ok_http = SimpleNamespace(delete=cancel)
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


def test_overlapping_titles_keep_original_positions_through_import(tmp_path):
    from acquisition.import_files import import_matched_album_files
    from acquisition.multi_peer_staging import inspect_multi_peer_album

    titles = ["Love", "Love Again", "Rain", "End"]
    primary = _make_peer("A", "A", [(f"{i:02} {name}.flac", 4) for i, name in enumerate(titles, 1)])
    helper = _make_peer("B", "B", [(f"{i} {name}.flac", 4) for i, name in enumerate(titles, 1)])
    plan, queues = multi_peer.build_multi_peer_plan(primary, [helper])
    assert queues["B"][0]["filename"] == "B/2 Love Again.flac"
    assert plan["intended_tracks"] == multi_peer.album_keys(primary["files"])
    root = tmp_path / "downloads"
    for index, item in enumerate(plan["files"]):
        path = root / item["filename"]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes([index]) * 4)
    source = inspect_multi_peer_album(root, plan)["path"]
    destination = tmp_path / "album"
    import_matched_album_files(source, destination, plan)
    assert {p.name for p in destination.glob("*.flac")} == {
        "01 Love.flac", "2 Love Again.flac", "03 Rain.flac", "4 End.flac"}


def test_position_title_disc_and_unicode_must_agree_uniquely():
    target = {"filename": "A/1-02 حب.flac", "size": 100}
    good = dict(target, filename="B/01-2 حب.flac")
    for name in ["2-02 حب", "1-01 حب", "1-02 حبك", "1-02 غرام", "02 حب"]:
        assert multi_peer.match_track_in_files(target, [dict(target, filename=name + ".flac")]) is None
    assert multi_peer.match_track_in_files(target, [good]) == good
    assert multi_peer.match_track_in_files(target, [good, target]) is None


def test_partial_assembly_requires_all_positions():
    first = _make_peer("A", "A", [(f"{i} Song {i}.flac", 100) for i in range(1, 5)])
    second = _make_peer("B", "B", [(f"{i} Song {i}.flac", 100) for i in range(5, 8)])
    assert multi_peer.assemble_partial_album_candidate([first, second], expected_track_count=10) is None
    assert multi_peer.assemble_partial_album_candidate([first, second], expected_track_count=7)
    second["files"][-1]["filename"] = "B/08 Other.flac"
    assert multi_peer.assemble_partial_album_candidate([first, second], expected_track_count=7) is None


def test_pool_uses_only_primary_inventory_after_helper_failure():
    primary = _make_peer("A", "A", [("01 One.flac", 100), ("02 Two.flac", 100)])
    helper = _make_peer("B", "B", [("1 One.flac", 100), ("2 Two.flac", 100)])
    plan, _ = multi_peer.build_multi_peer_plan(primary, [helper])
    plan["files"][1]["unassigned"] = True
    plan["active_peers"] = ["A"]
    coordinator = multi_peer.MultiPeerCoordinator()
    tracked = {"A": [dict(primary["files"][0], state="Succeeded")]}
    actions = coordinator.plan_actions(plan, tracked, now=1)
    assert actions[0]["target_file"]["filename"] == "A/02 Two.flac"
    plan["peer_inventories"]["a"].pop()
    assert not coordinator.plan_actions(plan, tracked, now=2)


def test_assignment_cannot_reuse_track_or_queue_existing_transfer():
    candidate = _make_peer("A", "A", [("01 One.flac", 100), ("02 Two.flac", 100)])
    candidate["files"][1]["unassigned"] = True
    queued = []
    for name, state in [("1 One", ""), ("2 Two", "InProgress"), ("2 Two", "Completed, Succeeded")]:
        target = {"filename": f"B/{name}.flac", "size": 100}
        action = dict(action="assign", track_index=1, target_file=target, to_peer="B", reason="work_steal_pool")
        _, count = multi_peer.apply_coordinator_actions(
            candidate, [action], base_url="", headers={}, http_client=None,
            download_transfer_files=lambda *a: [dict(target, state=state)] if state else [],
            queue_files=lambda *a: queued.append(a))
        assert count == 0
    assert not queued


def test_queue_timeout_keeps_new_owner_for_monitoring():
    import httpx

    candidate = _make_peer("A", "A", [("01 One.flac", 100)])
    candidate["files"][0]["unassigned"] = True
    target = {"filename": "B/1 One.flac", "size": 100}
    action = dict(action="assign", track_index=0, target_file=target, to_peer="B", reason="work_steal_pool")

    def timeout(*args):
        raise httpx.ReadTimeout("unknown outcome")

    updated, count = multi_peer.apply_coordinator_actions(
        candidate, [action], base_url="", headers={}, http_client=None,
        download_transfer_files=lambda *args: [], queue_files=timeout)
    assert count == 1
    assert updated["files"][0]["peer_override"] == "B"
    assert not updated["files"][0]["unassigned"]
    assert multi_peer.valid_inventory(updated)


def test_coordinator_records_ttfb_on_completion():
    recorded = []

    class FakeReputation:
        def record_completion(self, peer, *, speed_bps=0, ttfb_seconds=None):
            recorded.append((peer, speed_bps, ttfb_seconds))

    candidate = _make_peer("A", "A", [("01 One.flac", 100)])
    coord = multi_peer.MultiPeerCoordinator(reputation=FakeReputation())
    coord.plan_actions(candidate, {"A": [{"filename": "A/01 One.flac", "size": 100, "state": "Queued, Remotely"}]}, now=10.0)
    coord.plan_actions(candidate, {"A": [{"filename": "A/01 One.flac", "size": 100, "state": "InProgress", "averageSpeed": 50}]}, now=25.0)
    coord.plan_actions(candidate, {"A": [{"filename": "A/01 One.flac", "size": 100, "state": "Completed, Succeeded", "averageSpeed": 50}]}, now=40.0)
    assert len(recorded) == 1
    assert recorded[0][0] == "A"
    assert recorded[0][2] == 15.0


def test_definite_queue_failure_after_cancel_marks_track_unassigned():
    import httpx
    from types import SimpleNamespace

    candidate = _make_peer("A", "A", [("01 One.flac", 100), ("02 Two.flac", 100)])
    candidate["files"][1]["peer_override"] = "C"
    target = {"filename": "B/2 Two.flac", "size": 100}
    action = dict(
        action="reassign", track_index=1, from_peer="C",
        target_file=target, to_peer="B", reason="straggler_slow",
    )

    class FakeHTTP:
        def __init__(self):
            self.cancelled = False

        def delete(self, *args, **kwargs):
            self.cancelled = True
            return SimpleNamespace(status_code=204)

    http = FakeHTTP()

    def lookup(_base, _headers, peer):
        if peer == "C":
            state = "Completed, Cancelled" if http.cancelled else "Queued, Remotely"
            return [{"id": "t-1", "filename": "A/02 Two.flac", "size": 100, "state": state}]
        return []

    def reject(*args):
        request = httpx.Request("POST", "http://slskd/api/v0/transfers/downloads/B")
        response = httpx.Response(404, request=request)
        raise httpx.HTTPStatusError("not found", request=request, response=response)

    updated, count = multi_peer.apply_coordinator_actions(
        candidate, [action], base_url="http://slskd", headers={}, http_client=http,
        download_transfer_files=lookup, queue_files=reject)
    assert count == 1
    assert updated["files"][1]["unassigned"] is True
    assert "peer_override" not in updated["files"][1]
