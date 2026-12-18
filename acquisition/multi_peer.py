"""Multi-peer acquisition planning, format lock, work-stealing, and partial assembly."""
from __future__ import annotations

import os
import re
import unicodedata
from statistics import median
from typing import Any, Callable
from urllib.parse import quote

import httpx

from acquisition.lifecycle import queue_failure_action
from acquisition.peer_reputation import ActivePeerRegistry, PeerReputationStore
from integrations.slskd import transfers

MAX_CONCURRENT_PEERS_PER_ALBUM = 3
INITIAL_TRACKS_PER_PEER = 2
QUEUE_STALL_SECONDS = 25.0
PEER_DEMOTE_STRIKES = 2
STRAGGLER_REMAINING_THRESHOLD = 2
STRAGGLER_QUEUE_SECONDS = 15.0
STRAGGLER_SLOW_SECONDS = 15.0
STRAGGLER_MAX_SPEED_BPS = 307_200  # 300 KB/s
STRAGGLER_SPEED_RATIO = 0.35
STRAGGLER_MAX_PERCENT = 70.0
MIN_SIZE_RATIO = 0.45
MAX_SIZE_RATIO = 2.2

_COMPLETED_STATES = {"succeeded", "completed"}
_ACTIVE_STATES = {"inprogress", "transferring", "downloading"}
_QUEUED_STATES = {"queued", "requested", "initializing"}


def basename_key(filename: Any) -> str:
    return str(filename or "").replace("\\", "/").rsplit("/", 1)[-1].casefold()


def _file_extension(filename: Any) -> str:
    base = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    if "." not in base:
        return ""
    return "." + base.rsplit(".", 1)[-1].casefold()


def _remote_folder_name(filename: Any) -> str:
    raw = str(filename or "").replace("\\", "/").rstrip("/")
    if "/" not in raw:
        return ""
    return raw.rsplit("/", 1)[0].rsplit("/", 1)[-1]


def _is_safe_relative_remote_path(filename: Any) -> bool:
    raw = str(filename or "").replace("\\", "/")
    if not raw or "/" not in raw or raw.startswith("/") or re.match(r"^[a-zA-Z]:", raw):
        return False
    parts = raw.split("/")
    return not any(part in ("", ".", "..") for part in parts)


def _parse_track_parts(filename: Any) -> tuple[str, str]:
    base = str(filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = unicodedata.normalize("NFKC", os.path.splitext(base)[0]).casefold().strip()
    disc = re.match(r"^(?:(?:cd|disc)\s*)?(\d{1,2})[-._](\d{1,3})[-._)\s]+(.+)$", stem)
    if disc:
        return f"{int(disc[1])}:{int(disc[2])}", disc[3]
    track = re.match(r"^(\d{1,3})(?:[-._)\s]+(.+))?$", stem)
    if track:
        return str(int(track[1])), track[2] or ""
    return "", stem


def title_words(title):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", title).casefold()))


def track_key(filename: str) -> str:
    """Keep disc/track position and the entire Unicode title independent of peer paths."""
    position, title = _parse_track_parts(filename)
    words = title_words(title)
    return f"{position}|{words}" if position or words else ""


def album_keys(files):
    return [track_key(item.get("filename")) for item in files]


def valid_inventory(candidate):
    """Compare the transfer inventory with the original selection, including after recovery."""
    files = candidate.get("files") or []
    keys = album_keys(files)
    if not keys or not all(keys) or len(set(keys)) != len(keys):
        return False
    if "intended_tracks" in candidate and sorted(keys) != sorted(candidate["intended_tracks"]):
        return False
    try:
        expected = int(candidate.get("expected_track_count") or 0)
    except (ValueError, TypeError):
        return False
    if expected and len(keys) != expected:
        return False
    positions = [key.split("|", 1)[0] for key in keys]
    numbered = [pos for pos in positions if pos]
    if len(set(numbered)) != len(numbered):
        return False
    if numbered and (expected or "intended_tracks" in candidate or candidate.get("assembled_from_partials")):
        if len(numbered) != len(keys):
            return False
        discs = {}
        for pos in numbered:
            disc, _, number = pos.rpartition(":")
            discs.setdefault(disc, set()).add(int(number))
        if "" in discs and len(discs) > 1:
            return False
        if "" not in discs and set(discs) != {str(i + 1) for i in range(len(discs))}:
            return False
        return all(nums == set(range(1, len(nums) + 1)) for nums in discs.values())
    return True


def _canonical_tier(tier: str) -> str:
    text = str(tier or "").strip().casefold()
    # Treat flac_16_44 and flac_cd as the same CD-lossless family,
    # while keeping flac_hires distinct from CD lossless and never mixing lossless/lossy.
    if text in {"flac_16_44", "flac_cd"}:
        return "flac_cd"
    return text


def candidate_format_signature(candidate: dict[str, Any]) -> tuple[str, str]:
    """Return a strict (extension, quality_family) signature for edition/format locking."""
    files = candidate.get("files") or []
    exts = {_file_extension(item.get("filename")) for item in files if item.get("filename")}
    exts.discard("")
    ext = next(iter(exts)) if len(exts) == 1 else (sorted(exts)[0] if exts else "")

    raw_tiers = [
        _canonical_tier(t)
        for t in (candidate.get("quality_summary") or [])
        if str(t or "").strip()
    ]
    if not raw_tiers:
        raw_tiers = [
            _canonical_tier(item.get("quality_tier"))
            for item in files
            if item.get("quality_tier")
        ]
    unique_tiers = sorted(set(raw_tiers))
    tier = unique_tiers[0] if len(unique_tiers) == 1 else (",".join(unique_tiers) if unique_tiers else "")
    return ext, tier


def are_candidates_format_compatible(primary: dict[str, Any], other: dict[str, Any]) -> bool:
    """True only when both candidates share the same audio extension and quality tier."""
    ext_a, tier_a = candidate_format_signature(primary)
    ext_b, tier_b = candidate_format_signature(other)
    if not ext_a or not ext_b or ext_a != ext_b:
        return False
    if tier_a and tier_b and tier_a != tier_b:
        return False
    # Never mix lossless and lossy even if one side lacks quality_summary.
    lossless_exts = {".flac", ".wav", ".aiff", ".ape"}
    if (ext_a in lossless_exts) != (ext_b in lossless_exts):
        return False
    return True


def is_file_size_compatible(size_a: int, size_b: int) -> bool:
    """Guard against mixing wildly different editions or corrupt stubs."""
    if size_a <= 0 or size_b <= 0:
        return False
    ratio = size_b / size_a
    return MIN_SIZE_RATIO <= ratio <= MAX_SIZE_RATIO


def match_track_in_files(
    target_file: dict[str, Any],
    peer_files: list[dict[str, Any]],
    *,
    require_same_ext: bool = True,
    require_size_compat: bool = True,
) -> dict[str, Any] | None:
    """Find a format- and size-compatible matching track in another peer's file list."""
    target_name = str(target_file.get("filename") or "")
    target_key = track_key(target_name)
    target_ext = _file_extension(target_name)
    target_size = max(0, int(target_file.get("size") or 0))

    def _compatible(cand: dict[str, Any]) -> bool:
        cand_name = str(cand.get("filename") or "")
        if not cand_name:
            return False
        if require_same_ext and target_ext and _file_extension(cand_name) != target_ext:
            return False
        cand_size = max(0, int(cand.get("size") or 0))
        if require_size_compat and target_size > 0 and not is_file_size_compatible(target_size, cand_size):
            return False
        return True

    matches = [cand for cand in peer_files if target_key
               and track_key(cand.get("filename")) == target_key and _compatible(cand)]
    return matches[0] if len(matches) == 1 else None


def _extract_speed_bps(item: dict[str, Any]) -> int:
    for key in ("averageSpeed", "speed", "bytesPerSecond"):
        val = item.get(key)
        if val is not None:
            try:
                return max(0, int(float(val)))
            except (TypeError, ValueError):
                pass
    return 0


def _extract_transferred(item: dict[str, Any], size: int, is_done: bool) -> int:
    transferred = 0
    for key in ("bytesTransferred", "bytesDownloaded", "downloadedBytes", "transferredBytes"):
        if item.get(key) is not None:
            try:
                transferred = max(0, int(item[key]))
                break
            except (TypeError, ValueError):
                pass
    if is_done and size:
        return size
    return min(transferred, size) if size else transferred


def build_multi_peer_plan(
    primary: dict[str, Any],
    fallback_candidates: list[dict[str, Any]],
    *,
    max_peers: int = MAX_CONCURRENT_PEERS_PER_ALBUM,
    initial_tracks_per_peer: int = INITIAL_TRACKS_PER_PEER,
    reputation: PeerReputationStore | None = None,
    active_peers: ActivePeerRegistry | None = None,
    exclude_job: str | None = None,
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """Build an initial work-stealing multi-peer download plan with format lock.

    Returns ``(prepared_candidate, initial_queues_by_peer)``.
    When fewer than 2 format-compatible peers with free slots are available,
    returns a standard single-peer plan queueing all files on the primary peer.
    """
    primary_user = str(primary.get("username") or "").strip()
    primary_files = [
        {"filename": item["filename"], "size": int(item.get("size") or 0)}
        for item in (primary.get("files") or [])
    ]
    primary = dict(primary, intended_tracks=primary.get("intended_tracks", album_keys(primary_files)))
    if not valid_inventory(primary):
        raise ValueError("Incomplete or ambiguous album inventory")
    if not primary_user or len(primary_files) <= 1 or max_peers <= 1:
        selected = dict(primary)
        selected["files"] = primary_files
        selected["quality_summary"] = list(primary.get("quality_summary") or [])
        selected["fallback_candidates"] = list(fallback_candidates)
        return selected, {primary_user: list(primary_files)}

    # Pick up to max_peers - 1 format-compatible helper peers with free slots and no cooldown.
    helper_peers: list[dict[str, Any]] = []
    seen_users = {primary_user.casefold()}
    for peer in fallback_candidates:
        if len(helper_peers) >= max_peers - 1:
            break
        username = str(peer.get("username") or "").strip()
        if not username or username.casefold() in seen_users:
            continue
        if not bool(peer.get("has_free_upload_slot", True)):
            continue
        if int(peer.get("queue_length") or 0) > 0:
            continue
        if reputation is not None:
            score = reputation.score_peer(username, advertised_speed=float(peer.get("upload_speed") or 0))
            if score.in_cooldown:
                continue
        if active_peers is not None and active_peers.active_job_count(username, exclude_job=exclude_job) > 0:
            continue
        if not are_candidates_format_compatible(primary, peer):
            continue
        # Ensure the helper peer matches at least 2 tracks (or all tracks on tiny releases).
        peer_files = peer.get("files") or []
        matched_count = sum(1 for item in primary_files if match_track_in_files(item, peer_files) is not None)
        if matched_count < min(2, len(primary_files)):
            continue
        seen_users.add(username.casefold())
        helper_peers.append(peer)

    if not helper_peers:
        selected = dict(primary)
        selected["files"] = primary_files
        selected["quality_summary"] = list(primary.get("quality_summary") or [])
        selected["fallback_candidates"] = list(fallback_candidates)
        return selected, {primary_user: list(primary_files)}

    selected_peers = [primary, *helper_peers]
    peer_folders = {
        str(p.get("username") or "").strip().casefold(): str(p.get("folder") or "")
        for p in selected_peers
        if str(p.get("username") or "").strip()
    }
    peer_inventories = {
        str(p.get("username") or "").strip().casefold(): [
            {"filename": f["filename"], "size": int(f.get("size") or 0)}
            for f in (p.get("files") or [])
        ]
        for p in selected_peers
        if str(p.get("username") or "").strip()
    }

    # Seed each peer with up to initial_tracks_per_peer tracks round-robin.
    # Remaining tracks stay unassigned for dynamic work-stealing.
    planned_files: list[dict[str, Any]] = [dict(item) for item in primary_files]
    initial_queues: dict[str, list[dict[str, Any]]] = {
        str(p["username"]).strip(): [] for p in selected_peers
    }
    assigned_indices: set[int] = set()
    used_basenames: set[str] = set()

    for _round in range(max(1, initial_tracks_per_peer)):
        for peer in selected_peers:
            peer_name = str(peer["username"]).strip()
            peer_files = peer_inventories[peer_name.casefold()]
            for idx, item in enumerate(planned_files):
                if idx in assigned_indices:
                    continue
                if peer_name.casefold() == primary_user.casefold():
                    match = item
                else:
                    match = match_track_in_files(item, peer_files)
                if match is None:
                    continue
                cand_base = basename_key(match["filename"])
                if cand_base in used_basenames:
                    continue
                assigned_indices.add(idx)
                used_basenames.add(cand_base)
                entry = {
                    "filename": match["filename"],
                    "size": int(match.get("size") or item.get("size") or 0),
                    "unassigned": False,
                }
                if peer_name.casefold() != primary_user.casefold():
                    entry["peer_override"] = peer_name
                    entry["note"] = f"Multi-peer ({peer_name})"
                planned_files[idx] = entry
                initial_queues[peer_name].append({
                    "filename": entry["filename"],
                    "size": entry["size"],
                })
                break

    for idx, item in enumerate(planned_files):
        if idx not in assigned_indices:
            item["unassigned"] = True
            item["note"] = "Waiting for fastest peer"

    # Drop any peer that didn't get an initial track.
    initial_queues = {k: v for k, v in initial_queues.items() if v}
    active_peer_names = list(initial_queues.keys())
    is_multi = len(active_peer_names) > 1

    prepared = dict(primary)
    prepared["files"] = planned_files
    prepared["quality_summary"] = list(primary.get("quality_summary") or [])
    prepared["fallback_candidates"] = list(fallback_candidates)
    prepared["multi_peer"] = is_multi
    prepared["active_peers"] = active_peer_names
    prepared["peer_folders"] = peer_folders
    prepared["peer_inventories"] = peer_inventories
    return prepared, initial_queues


def assemble_partial_album_candidate(
    candidates: list[dict[str, Any]],
    *,
    expected_track_count: int | None = None,
    max_peers: int = MAX_CONCURRENT_PEERS_PER_ALBUM,
    track_identity: Callable[[str], str] | None = None,
) -> dict[str, Any] | None:
    """Assemble a complete multi-peer album candidate when no single peer has all tracks."""
    if not candidates:
        return None
    minimum_required = int(expected_track_count or 5)

    def _track_id(filename: str) -> str:
        if track_identity is not None:
            return track_identity(filename)
        return track_key(filename)

    # Filter to candidates with real album/artist evidence and valid files.
    eligible = [
        c for c in candidates
        if float(c.get("confidence") or 0.0) >= 0.65
        and c.get("artist_match", True)
        and c.get("username")
        and c.get("files")
        and valid_inventory({"files": c["files"]})
    ]
    if len(eligible) < 2:
        return None

    # Group by strict (extension, quality_tier) so we never mix formats/editions.
    by_sig: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for cand in eligible:
        sig = candidate_format_signature(cand)
        if not sig[0] or any(_file_extension(f["filename"]) != sig[0] for f in cand["files"]):
            continue
        by_sig.setdefault(sig, []).append(cand)

    # Sort format groups by best average_quality_rank.
    ordered_groups = sorted(
        by_sig.values(),
        key=lambda grp: min(float(c.get("average_quality_rank") or 99.0) for c in grp),
    )

    for group in ordered_groups:
        # Greedily pick up to max_peers peers that maximize unique track coverage.
        chosen_peers: list[dict[str, Any]] = []
        covered_tracks: dict[str, tuple[str, dict[str, Any], str]] = {}
        used_basenames: set[str] = set()
        used_users: set[str] = set()

        for _ in range(max_peers):
            best_peer = None
            best_gain: list[tuple[str, dict[str, Any]]] = []
            for cand in group:
                uname = str(cand.get("username") or "").strip()
                if not uname or uname.casefold() in used_users:
                    continue
                gain: list[tuple[str, dict[str, Any]]] = []
                for item in cand.get("files") or []:
                    fname = str(item.get("filename") or "")
                    size = max(0, int(item.get("size") or 0))
                    if size <= 0 or not _is_safe_relative_remote_path(fname):
                        continue
                    tid = _track_id(fname)
                    bkey = basename_key(fname)
                    position, title = track_key(fname).split("|", 1)
                    if any((position and old.partition("|")[0] == position)
                           or (title and old.partition("|")[2] == title)
                           for old in covered_tracks):
                        continue
                    if not tid or tid in covered_tracks or bkey in used_basenames:
                        continue
                    gain.append((tid, item))
                if len(gain) > len(best_gain):
                    best_peer = cand
                    best_gain = gain
            if best_peer is None or not best_gain:
                break
            uname = str(best_peer["username"]).strip()
            used_users.add(uname.casefold())
            chosen_peers.append(best_peer)
            for tid, item in best_gain:
                covered_tracks[tid] = (uname, item, str(best_peer.get("folder") or _remote_folder_name(item["filename"])))
                used_basenames.add(basename_key(item["filename"]))
            if len(covered_tracks) >= minimum_required and (
                expected_track_count is None or len(covered_tracks) >= int(expected_track_count)
            ):
                break

        if len(chosen_peers) >= 2 and len(covered_tracks) >= minimum_required:
            primary = chosen_peers[0]
            primary_user = str(primary["username"]).strip()
            assembled_files: list[dict[str, Any]] = []
            peer_folders: dict[str, str] = {}
            peer_inventories: dict[str, list[dict[str, Any]]] = {}
            for peer in chosen_peers:
                uname = str(peer["username"]).strip()
                peer_folders[uname.casefold()] = str(peer.get("folder") or "")
                peer_inventories[uname.casefold()] = [
                    {"filename": f["filename"], "size": int(f.get("size") or 0)}
                    for f in (peer.get("files") or [])
                ]
            for _tid, (uname, item, _folder) in covered_tracks.items():
                entry: dict[str, Any] = {
                    "filename": item["filename"],
                    "size": int(item.get("size") or 0),
                    "unassigned": False,
                }
                if uname.casefold() != primary_user.casefold():
                    entry["peer_override"] = uname
                    entry["note"] = f"Assembled from {uname}"
                assembled_files.append(entry)

            assembled_files.sort(key=lambda f: basename_key(f["filename"]))
            if not valid_inventory({
                "files": assembled_files, "expected_track_count": expected_track_count,
                "assembled_from_partials": True,
            }):
                continue
            remaining_fallbacks = [
                c for c in candidates
                if str(c.get("username") or "").strip().casefold() not in used_users
            ]
            return {
                "username": primary_user,
                "folder": primary.get("folder") or "",
                "file_count": len(assembled_files),
                "unique_track_count": len(assembled_files),
                "expected_track_count": expected_track_count,
                "complete_enough": True,
                "files": assembled_files,
                "intended_tracks": album_keys(assembled_files),
                "average_quality_rank": primary.get("average_quality_rank", 1.0),
                "upload_speed": max((int(p.get("upload_speed") or 0) for p in chosen_peers), default=0),
                "has_free_upload_slot": any(bool(p.get("has_free_upload_slot", True)) for p in chosen_peers),
                "queue_length": min((int(p.get("queue_length") or 0) for p in chosen_peers), default=0),
                "confidence": round(min(float(p.get("confidence") or 0.72) for p in chosen_peers), 3),
                "clear_match": True,
                "eligibility_reason": "assembled from format-compatible partial peers",
                "quality_summary": list(primary.get("quality_summary") or []),
                "multi_peer": True,
                "assembled_from_partials": True,
                "active_peers": [str(p["username"]).strip() for p in chosen_peers],
                "peer_folders": peer_folders,
                "peer_inventories": peer_inventories,
                "fallback_candidates": remaining_fallbacks,
            }
    return None


class MultiPeerCoordinator:
    """Stateful per-job controller for work-stealing, auto-repair, queue stalls, demotion, and stragglers."""

    def __init__(
        self,
        *,
        reputation: PeerReputationStore | None = None,
        active_peers: ActivePeerRegistry | None = None,
        job_id: str = "",
        queue_stall_seconds: float = QUEUE_STALL_SECONDS,
        demote_strikes: int = PEER_DEMOTE_STRIKES,
        straggler_queue_seconds: float = STRAGGLER_QUEUE_SECONDS,
        straggler_slow_seconds: float = STRAGGLER_SLOW_SECONDS,
        max_peers: int = MAX_CONCURRENT_PEERS_PER_ALBUM,
    ) -> None:
        self._reputation = reputation
        self._active_peers = active_peers
        self._job_id = job_id
        self._queue_stall_seconds = queue_stall_seconds
        self._demote_strikes = demote_strikes
        self._straggler_queue_seconds = straggler_queue_seconds
        self._straggler_slow_seconds = straggler_slow_seconds
        self._max_peers = max_peers

        self._queued_since: dict[tuple[str, str], float] = {}
        self._active_since: dict[tuple[str, str], float] = {}
        self._slow_straggler_since: dict[tuple[str, str], float] = {}
        self._recorded_completions: set[tuple[str, str]] = set()
        self._recorded_failures: set[tuple[str, str]] = set()
        self._peer_strikes: dict[str, int] = {}
        self._demoted_peers: set[str] = set()
        self._peer_completed_speeds: dict[str, list[int]] = {}
        self._reassigned_from: dict[str, set[str]] = {}

    @property
    def demoted_peers(self) -> set[str]:
        return set(self._demoted_peers)

    def record_external_strike(self, peer: str, *, speed_bps: int = 0) -> bool:
        """Record a strike (e.g. from slow-track auto-switch) and return True if peer is now demoted."""
        pkey = peer.strip().casefold()
        if not pkey:
            return False
        self._peer_strikes[pkey] = self._peer_strikes.get(pkey, 0) + 1
        if self._reputation is not None:
            self._reputation.record_slow_switch(peer, speed_bps=speed_bps)
        if self._peer_strikes[pkey] >= self._demote_strikes:
            self._demoted_peers.add(pkey)
            return True
        return False

    def _candidate_pool_peers(self, candidate: dict[str, Any]) -> list[dict[str, Any]]:
        """Return all known format-compatible peers (active + fallbacks) with their file lists."""
        primary_user = str(candidate.get("username") or "").strip()
        inventories = candidate.get("peer_inventories") or {}
        folders = candidate.get("peer_folders") or {}
        peers: dict[str, dict[str, Any]] = {}

        if primary_user:
            pkey = primary_user.casefold()
            peers[pkey] = {
                "username": primary_user,
                "folder": folders.get(pkey) or candidate.get("folder") or "",
                "files": inventories.get(pkey) or candidate.get("files") or [],
                "has_free_upload_slot": True,
                "queue_length": 0,
                "upload_speed": int(candidate.get("upload_speed") or 0),
                "quality_summary": list(candidate.get("quality_summary") or []),
            }

        for peer_name in candidate.get("active_peers") or []:
            uname = str(peer_name or "").strip()
            pkey = uname.casefold()
            if uname and pkey not in peers and pkey in inventories:
                peers[pkey] = {
                    "username": uname,
                    "folder": folders.get(pkey) or "",
                    "files": inventories[pkey],
                    "has_free_upload_slot": True,
                    "queue_length": 0,
                    "upload_speed": 0,
                    "quality_summary": list(candidate.get("quality_summary") or []),
                }

        for fb in candidate.get("fallback_candidates") or []:
            uname = str(fb.get("username") or "").strip()
            pkey = uname.casefold()
            if not uname or pkey in peers:
                continue
            if not are_candidates_format_compatible(candidate, fb):
                continue
            peers[pkey] = {
                "username": uname,
                "folder": str(fb.get("folder") or ""),
                "files": fb.get("files") or [],
                "has_free_upload_slot": bool(fb.get("has_free_upload_slot", True)),
                "queue_length": max(0, int(fb.get("queue_length") or 0)),
                "upload_speed": int(fb.get("upload_speed") or 0),
                "quality_summary": list(fb.get("quality_summary") or []),
            }
        return list(peers.values())

    def _pick_best_peer_for_track(
        self,
        candidate: dict[str, Any],
        target_file: dict[str, Any],
        *,
        exclude_peers: set[str],
        active_peer_loads: dict[str, int],
        prefer_proven: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Select the best compatible non-demoted peer that has a matching file for target_file."""
        pool = self._candidate_pool_peers(candidate)
        track_key = basename_key(target_file.get("filename"))
        prior_bad = self._reassigned_from.get(track_key, set())
        options: list[tuple[tuple[Any, ...], dict[str, Any], dict[str, Any]]] = []

        for peer in pool:
            uname = peer["username"]
            pkey = uname.casefold()
            if pkey in exclude_peers or pkey in self._demoted_peers or pkey in prior_bad:
                continue
            match = match_track_in_files(target_file, peer.get("files") or [])
            if match is None:
                continue
            score = (
                self._reputation.score_peer(uname, advertised_speed=float(peer.get("upload_speed") or 0))
                if self._reputation is not None
                else None
            )
            in_cooldown = score.in_cooldown if score else False
            eff_speed = score.effective_speed_bps if score else float(peer.get("upload_speed") or 0)
            proven_speeds = self._peer_completed_speeds.get(pkey) or []
            proven_median = median(proven_speeds) if proven_speeds else 0.0
            busy_other_jobs = (
                self._active_peers.active_job_count(uname, exclude_job=self._job_id)
                if self._active_peers is not None
                else 0
            )
            current_load = active_peer_loads.get(pkey, 0)
            sort_key = (
                in_cooldown,
                not bool(proven_speeds) if prefer_proven else False,
                busy_other_jobs > 0,
                current_load,
                not peer.get("has_free_upload_slot", True),
                peer.get("queue_length", 0),
                -proven_median,
                -eff_speed,
            )
            options.append((sort_key, peer, match))

        if not options:
            return None
        options.sort(key=lambda row: row[0])
        _, best_peer, best_match = options[0]
        return best_peer, best_match

    def plan_actions(
        self,
        candidate: dict[str, Any],
        tracked_by_peer: dict[str, list[dict[str, Any]]],
        *,
        now: float,
    ) -> list[dict[str, Any]]:
        """Inspect live transfer state across all peers and emit bounded actions.

        Actions are dicts of shape:
          {"action": "assign", "track_index": int, "to_peer": str, "target_file": dict, "folder": str, "reason": str}
          {"action": "reassign", "track_index": int, "from_peer": str, "to_peer": str, "target_file": dict, "folder": str, "reason": str}
        """
        files = candidate.get("files") or []
        main_peer = str(candidate.get("username") or "").strip()
        if not files or not main_peer:
            return []

        # Index tracked transfers by (peer.casefold(), basename_key)
        indexed: dict[tuple[str, str], dict[str, Any]] = {}
        for peer_name, records in tracked_by_peer.items():
            pkey = peer_name.casefold()
            _, matched = transfers.match_expected_transfer_records(files, records)
            for bname, rec in matched.items():
                indexed[(pkey, bname)] = rec

        # Classify every track.
        peer_active_count: dict[str, int] = {}
        peer_queued_indices: dict[str, list[int]] = {}
        peer_active_indices: dict[str, list[int]] = {}
        unassigned_indices: list[int] = []
        remaining_indices: list[int] = []
        failed_indices: list[tuple[int, str]] = []
        queued_stalled: list[tuple[int, str]] = []
        track_states: dict[int, dict[str, Any]] = {}

        for idx, item in enumerate(files):
            if item.get("skipped") or item.get("retained"):
                continue
            if item.get("unassigned"):
                unassigned_indices.append(idx)
                remaining_indices.append(idx)
                continue

            peer = str(item.get("peer_override") or main_peer).strip()
            pkey = peer.casefold()
            bkey = basename_key(item.get("filename"))
            rec = indexed.get((pkey, bkey)) or {}
            raw_state = str(rec.get("state") or "")
            tokens = transfers.state_tokens(raw_state)
            is_failed = bool(tokens & transfers.FAILED_TOKENS)
            is_done = bool((tokens & _COMPLETED_STATES) and not is_failed)
            is_active = bool((tokens & _ACTIVE_STATES) and not is_failed and not is_done)
            size = max(0, int(item.get("size") or rec.get("size") or 0))
            transferred = _extract_transferred(rec, size, is_done)
            if size and transferred >= size and not is_failed:
                is_done = True
                is_active = False
            is_queued = bool((not is_done and not is_failed and not is_active) and (tokens & _QUEUED_STATES or not raw_state))
            speed_bps = 0 if (is_done or is_failed) else _extract_speed_bps(rec)
            pct = (transferred / size * 100.0) if size else (100.0 if is_done else 0.0)

            track_states[idx] = {
                "peer": peer,
                "pkey": pkey,
                "bkey": bkey,
                "is_done": is_done,
                "is_failed": is_failed,
                "is_active": is_active,
                "is_queued": is_queued,
                "speed_bps": speed_bps,
                "percent": pct,
            }

            if is_done:
                self._queued_since.pop((pkey, bkey), None)
                self._slow_straggler_since.pop((pkey, bkey), None)
                if (pkey, bkey) not in self._recorded_completions:
                    self._recorded_completions.add((pkey, bkey))
                    final_speed = _extract_speed_bps(rec)
                    if final_speed > 0:
                        self._peer_completed_speeds.setdefault(pkey, []).append(final_speed)
                    ttfb = None
                    if (pkey, bkey) in self._active_since and (pkey, bkey) in self._queued_since:
                        ttfb = max(0.0, self._active_since[(pkey, bkey)] - self._queued_since[(pkey, bkey)])
                    if self._reputation is not None:
                        self._reputation.record_completion(peer, speed_bps=final_speed, ttfb_seconds=ttfb)
                continue

            remaining_indices.append(idx)

            if is_failed:
                self._queued_since.pop((pkey, bkey), None)
                self._slow_straggler_since.pop((pkey, bkey), None)
                if (pkey, bkey) not in self._recorded_failures:
                    self._recorded_failures.add((pkey, bkey))
                    self._peer_strikes[pkey] = self._peer_strikes.get(pkey, 0) + 1
                    if self._peer_strikes[pkey] >= self._demote_strikes:
                        self._demoted_peers.add(pkey)
                    if self._reputation is not None:
                        self._reputation.record_failure(peer)
                failed_indices.append((idx, peer))
                continue

            peer_active_count[pkey] = peer_active_count.get(pkey, 0) + 1
            if is_active:
                self._active_since.setdefault((pkey, bkey), now)
                peer_active_indices.setdefault(pkey, []).append(idx)
                if speed_bps > 0:
                    self._peer_completed_speeds.setdefault(pkey, []).append(speed_bps)
            elif is_queued:
                q_start = self._queued_since.setdefault((pkey, bkey), now)
                peer_queued_indices.setdefault(pkey, []).append(idx)
                if now - q_start >= self._queue_stall_seconds:
                    queued_stalled.append((idx, peer))

        actions: list[dict[str, Any]] = []
        touched_indices: set[int] = set()

        def _emit_reassign(idx: int, from_peer: str, reason: str, *, prefer_proven: bool = False) -> bool:
            if idx in touched_indices:
                return False
            from_pkey = from_peer.casefold()
            pick = self._pick_best_peer_for_track(
                candidate,
                files[idx],
                exclude_peers={from_pkey},
                active_peer_loads=peer_active_count,
                prefer_proven=prefer_proven,
            )
            if pick is None:
                return False
            to_peer_obj, match = pick
            to_peer = to_peer_obj["username"]
            to_pkey = to_peer.casefold()
            touched_indices.add(idx)
            peer_active_count[from_pkey] = max(0, peer_active_count.get(from_pkey, 1) - 1)
            peer_active_count[to_pkey] = peer_active_count.get(to_pkey, 0) + 1
            self._reassigned_from.setdefault(basename_key(files[idx].get("filename")), set()).add(from_pkey)
            actions.append({
                "action": "reassign",
                "track_index": idx,
                "from_peer": from_peer,
                "to_peer": to_peer,
                "target_file": {"filename": match["filename"], "size": int(match.get("size") or 0)},
                "folder": to_peer_obj.get("folder") or _remote_folder_name(match["filename"]),
                "reason": reason,
            })
            return True

        # 1. (#2) Automatic per-track failure/rejection repair.
        for idx, from_peer in failed_indices:
            _emit_reassign(idx, from_peer, "failed_auto_repair")

        # 2. (#4) Peer-level demotion: batch-migrate remaining queued tracks off demoted peers.
        for demoted_pkey in list(self._demoted_peers):
            for idx in list(peer_queued_indices.get(demoted_pkey, [])):
                info = track_states.get(idx)
                if info:
                    _emit_reassign(idx, info["peer"], "peer_demoted_batch")

        # 3. (#3) Queue-stall auto-escalation.
        for idx, from_peer in queued_stalled:
            if idx in touched_indices:
                continue
            from_pkey = from_peer.casefold()
            if _emit_reassign(idx, from_peer, "queue_stall"):
                self._peer_strikes[from_pkey] = self._peer_strikes.get(from_pkey, 0) + 1
                if self._peer_strikes[from_pkey] >= self._demote_strikes:
                    self._demoted_peers.add(from_pkey)
                if self._reputation is not None:
                    self._reputation.record_slow_switch(from_peer, speed_bps=0)

        # 4. (#1) Dynamic work-stealing: feed idle active peers from unassigned pool,
        #    then steal still-queued tracks from busy peers.
        active_peer_list = list(candidate.get("active_peers") or [main_peer])
        idle_peers = [
            p for p in active_peer_list
            if p.casefold() not in self._demoted_peers
            and peer_active_count.get(p.casefold(), 0) == 0
        ]
        # Prefer fastest proven idle peers first.
        idle_peers.sort(
            key=lambda p: -median(self._peer_completed_speeds[p.casefold()])
            if self._peer_completed_speeds.get(p.casefold()) else 0.0
        )

        # 4a. Assign unassigned pool tracks to idle peers (or keep active peers fed up to 1 queued).
        pool_peers = self._candidate_pool_peers(candidate)
        peer_by_key = {p["username"].casefold(): p for p in pool_peers}
        feed_candidates = list(idle_peers)
        # Also top up active peers that have an active transfer but 0 queued tracks so there's no gap.
        for p in active_peer_list:
            pk = p.casefold()
            if pk not in self._demoted_peers and p not in feed_candidates and not peer_queued_indices.get(pk):
                feed_candidates.append(p)

        for peer_name in feed_candidates:
            pkey = peer_name.casefold()
            peer_obj = peer_by_key.get(pkey)
            if peer_obj is None:
                continue
            for idx in list(unassigned_indices):
                if idx in touched_indices:
                    continue
                match = match_track_in_files(files[idx], peer_obj.get("files") or [])
                if match is None:
                    continue
                touched_indices.add(idx)
                unassigned_indices.remove(idx)
                peer_active_count[pkey] = peer_active_count.get(pkey, 0) + 1
                actions.append({
                    "action": "assign",
                    "track_index": idx,
                    "to_peer": peer_obj["username"],
                    "target_file": {"filename": match["filename"], "size": int(match.get("size") or 0)},
                    "folder": peer_obj.get("folder") or _remote_folder_name(match["filename"]),
                    "reason": "work_steal_pool",
                })
                break

        # 4b. If pool is empty and an idle proven peer exists, steal a still-queued track from a busy peer.
        if not unassigned_indices and idle_peers:
            for idle_peer in idle_peers:
                idle_pkey = idle_peer.casefold()
                if peer_active_count.get(idle_pkey, 0) > 0:
                    continue
                idle_obj = peer_by_key.get(idle_pkey)
                if idle_obj is None:
                    continue
                stolen = False
                for busy_pkey, q_list in peer_queued_indices.items():
                    if busy_pkey == idle_pkey or not q_list:
                        continue
                    # Only steal if the busy peer has >= 2 tracks left (e.g. 1 active + >=1 queued).
                    if peer_active_count.get(busy_pkey, 0) < 2:
                        continue
                    for idx in list(q_list):
                        if idx in touched_indices:
                            continue
                        info = track_states.get(idx)
                        if not info:
                            continue
                        match = match_track_in_files(files[idx], idle_obj.get("files") or [])
                        if match is None:
                            continue
                        touched_indices.add(idx)
                        peer_active_count[busy_pkey] = max(0, peer_active_count.get(busy_pkey, 1) - 1)
                        peer_active_count[idle_pkey] = peer_active_count.get(idle_pkey, 0) + 1
                        actions.append({
                            "action": "reassign",
                            "track_index": idx,
                            "from_peer": info["peer"],
                            "to_peer": idle_obj["username"],
                            "target_file": {"filename": match["filename"], "size": int(match.get("size") or 0)},
                            "folder": idle_obj.get("folder") or _remote_folder_name(match["filename"]),
                            "reason": "work_steal_queued",
                        })
                        stolen = True
                        break
                    if stolen:
                        break

        # 5. (#7) Straggler reassignment on the final <= 2 tracks.
        if 0 < len(remaining_indices) <= STRAGGLER_REMAINING_THRESHOLD:
            all_proven_speeds = [
                spd for pkey, spds in self._peer_completed_speeds.items()
                if pkey not in self._demoted_peers for spd in spds if spd > 0
            ]
            median_proven = median(all_proven_speeds) if all_proven_speeds else 0.0
            if median_proven > 0:
                for idx in remaining_indices:
                    if idx in touched_indices or idx not in track_states:
                        continue
                    info = track_states[idx]
                    pkey = info["pkey"]
                    bkey = info["bkey"]
                    if info["is_queued"]:
                        q_start = self._queued_since.get((pkey, bkey), now)
                        if now - q_start >= self._straggler_queue_seconds:
                            _emit_reassign(idx, info["peer"], "straggler_queued", prefer_proven=True)
                    elif info["is_active"] and info["percent"] < STRAGGLER_MAX_PERCENT:
                        slow_cutoff = min(STRAGGLER_MAX_SPEED_BPS, median_proven * STRAGGLER_SPEED_RATIO)
                        if info["speed_bps"] < slow_cutoff:
                            s_start = self._slow_straggler_since.setdefault((pkey, bkey), now)
                            if now - s_start >= self._straggler_slow_seconds:
                                _emit_reassign(idx, info["peer"], "straggler_slow", prefer_proven=True)
                        else:
                            self._slow_straggler_since.pop((pkey, bkey), None)

        return actions


def cancel_peer_track_transfer(
    base_url: str,
    headers: dict[str, str],
    peer: str,
    filename: str,
    *,
    download_transfer_files: Callable[..., list[dict[str, Any]]],
    http_client: Any,
) -> bool:
    """Require a unique remote path and fresh cancellation evidence before moving."""
    def matching():
        rows = download_transfer_files(base_url, headers, peer)
        return [row for row in rows if remote_path(row) == filename.replace("\\", "/")]

    try:
        rows = matching()
        live = [row for row in rows if not transfers.state_tokens(row.get("state")) & transfers.FAILED_TOKENS]
        if not live:
            return bool(rows)
        if len(live) != 1:
            return False
        rec = live[0]
        state = transfers.state_tokens(rec.get("state"))
        if not rec.get("id") or state & _COMPLETED_STATES:
            return False
        if rec.get("size") and _extract_transferred(rec, int(rec["size"]), False) >= int(rec["size"]):
            return False
        resp = http_client.delete(
            f"{base_url}/api/v0/transfers/downloads/{quote(peer, safe='')}/{quote(str(rec['id']), safe='')}",
            params={"remove": "false"}, headers=headers, timeout=8,
        )
        if not 200 <= resp.status_code < 300:
            return False
        after = matching()
        return (any(row.get("id") == rec["id"] for row in after)
                and all(transfers.state_tokens(row.get("state")) & transfers.FAILED_TOKENS
                        for row in after))
    except Exception:
        return False


def remote_path(row):
    name = str(row.get("filename") or "").replace("\\", "/")
    directory = str(row.get("_transfer_directory") or "").replace("\\", "/").rstrip("/")
    if directory and "/" in name and name.rsplit("/", 1)[0] != directory:
        return None
    return f"{directory}/{name}" if directory and "/" not in name else name


def available_on_peer(base_url, headers, peer, filename, download_transfer_files):
    """Do not submit another copy of an active or successful transfer."""
    try:
        rows = download_transfer_files(base_url, headers, peer)
        wanted = filename.replace("\\", "/").casefold()
        for row in rows:
            if transfers.state_tokens(row.get("state")) & transfers.FAILED_TOKENS:
                continue
            path = remote_path(row)
            if path is None or path.casefold() == wanted:
                return False
            if "/" not in path and basename_key(path) == basename_key(wanted):
                return False
        return True
    except Exception:
        return False


def apply_coordinator_actions(
    candidate: dict[str, Any],
    actions: list[dict[str, Any]],
    *,
    base_url: str,
    headers: dict[str, str],
    download_transfer_files: Callable[..., list[dict[str, Any]]],
    queue_files: Callable[..., Any],
    http_client: Any,
) -> tuple[dict[str, Any], int]:
    """Execute planned multi-peer actions enforcing cancel-before-move.

    Returns ``(updated_candidate, applied_count)``.
    """
    if not actions:
        return candidate, 0

    updated = dict(candidate)
    files = [dict(f) for f in (candidate.get("files") or [])]
    peer_folders = dict(candidate.get("peer_folders") or {})
    active_peers = list(candidate.get("active_peers") or [str(candidate.get("username") or "")])
    main_peer = str(candidate.get("username") or "").strip()
    applied = 0
    touched = set()

    reason_labels = {
        "failed_auto_repair": "Auto-repaired on alternate peer",
        "peer_demoted_batch": "Migrated from slow/degraded peer",
        "queue_stall": "Escalated from stalled queue",
        "work_steal_pool": "Assigned to fastest available peer",
        "work_steal_queued": "Work-stolen by faster idle peer",
        "straggler_queued": "Straggler reassigned to proven peer",
        "straggler_slow": "Slow straggler reassigned to proven peer",
    }

    for act in actions:
        idx = act["track_index"]
        if idx < 0 or idx >= len(files):
            continue
        target_file = act["target_file"]
        to_peer = act["to_peer"]

        if (idx in touched or files[idx].get("skipped") or files[idx].get("retained")
                or not match_track_in_files(files[idx], [target_file])):
            continue
        if act["action"] == "assign" and not files[idx].get("unassigned"):
            continue
        if act["action"] == "reassign" and act["from_peer"] != (files[idx].get("peer_override") or main_peer):
            continue
        if any(i != idx and track_key(f["filename"]) == track_key(target_file["filename"])
               for i, f in enumerate(files)):
            continue
        if not available_on_peer(base_url, headers, to_peer, target_file["filename"], download_transfer_files):
            continue
        touched.add(idx)
        cancelled_from_peer = False
        if act["action"] == "reassign":
            from_peer = act["from_peer"]
            old_path = files[idx]["filename"]
            # Guardrail #3: cancel and confirm BEFORE queueing on the new peer.
            if not cancel_peer_track_transfer(
                base_url, headers, from_peer, old_path,
                download_transfer_files=download_transfer_files,
                http_client=http_client,
            ):
                continue
            cancelled_from_peer = True

        def _mark_unassigned_after_cancel():
            entry = dict(files[idx])
            entry.pop("peer_override", None)
            entry["unassigned"] = True
            entry["skipped"] = False
            entry["note"] = "Waiting for fastest peer"
            files[idx] = entry

        uncertain = False
        try:
            queue_files(base_url, headers, to_peer, [target_file])
        except httpx.HTTPError as exc:
            if queue_failure_action(exc) != "uncertain":
                if cancelled_from_peer:
                    _mark_unassigned_after_cancel()
                    applied += 1
                continue
            # The POST may have succeeded. Persist the new owner instead of
            # retrying the cancelled peer or immediately assigning another copy.
            uncertain = True
        except Exception:
            if cancelled_from_peer:
                _mark_unassigned_after_cancel()
                applied += 1
            continue

        entry = dict(files[idx])
        entry["filename"] = target_file["filename"]
        if int(target_file.get("size") or 0) > 0:
            entry["size"] = int(target_file["size"])
        entry["unassigned"] = False
        entry["skipped"] = False
        if to_peer.casefold() != main_peer.casefold():
            entry["peer_override"] = to_peer
        else:
            entry.pop("peer_override", None)
        entry["note"] = ("Monitoring unconfirmed queue request" if uncertain
                         else reason_labels.get(act["reason"], act["reason"]))
        files[idx] = entry

        if act.get("folder"):
            peer_folders[to_peer.casefold()] = str(act["folder"])
        if to_peer not in active_peers and all(p.casefold() != to_peer.casefold() for p in active_peers):
            active_peers.append(to_peer)
        applied += 1

    if applied:
        updated.setdefault("intended_tracks", album_keys(candidate["files"]))
        updated["files"] = files
        updated["peer_folders"] = peer_folders
        updated["active_peers"] = active_peers
        if len(active_peers) > 1 or any(f.get("peer_override") for f in files):
            updated["multi_peer"] = True
    return updated, applied
