#!/usr/bin/env python3
"""Fingerprint-guarded single-flight snapshot cache for /api/stats (zero redundant aggregation)."""

from __future__ import annotations

from datetime import datetime, timezone
import glob
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Dict, List, Optional, Tuple

from analytics import build_analytics
from quota import valid_reset_dt
from storage import (
    LIVE_STATE_FILE,
    NOTIFY_STATE_FILE,
    PREFERENCES_FILE,
    SNAPSHOTS_FILE,
    _discover_agy_dirs,
    discover_settings_file,
)

_LOCK = threading.Lock()
_WIN_LOCKS: Dict[str, threading.Lock] = {}
_CACHE: Dict[str, Tuple[str, int, bytes]] = {}
_LAST_CONSISTENT: Dict[str, Tuple[str, bytes]] = {}
_GENERATION: int = 0
_TIME_BUCKET_SEC: int = 30
_MAX_BUILD_ATTEMPTS: int = 2


class StatsCacheBusyError(RuntimeError):
    """Raised when concurrent source mutations prevent a consistent snapshot build."""


def _stat_sig(p: Path) -> Tuple[int, int]:
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _window_lock(window: str) -> threading.Lock:
    with _LOCK:
        lk = _WIN_LOCKS.get(window)
        if lk is None:
            lk = threading.Lock()
            _WIN_LOCKS[window] = lk
        return lk


def _compute_live_expiry_and_rev_sig(now_dt: Optional[datetime] = None) -> str:
    """Capture live_state state_revision and per-bucket reset_passed bitmask so crossing a reset_time
    boundary invalidates the cache immediately on the next request instead of stalling up to 30s."""
    if not LIVE_STATE_FILE.exists():
        return "live_meta:none"
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    try:
        raw = json.loads(LIVE_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return "live_meta:invalid"
        rev = raw.get("state_revision")
        q = raw.get("quota") if isinstance(raw.get("quota"), dict) else {}
        bits: List[str] = [f"rev={rev}"]
        for bid, bval in sorted(q.items()):
            if not isinstance(bval, dict):
                continue
            rdt = valid_reset_dt(bval)
            if rdt is not None:
                bits.append(f"{bid}={'1' if rdt <= now_dt else '0'}")
        return "live_meta:" + ",".join(bits)
    except Exception:
        return "live_meta:err"


def compute_source_fingerprint(
    window: str,
    *,
    time_bucket_sec: int = _TIME_BUCKET_SEC,
    generation: Optional[int] = None,
    now_dt: Optional[datetime] = None,
) -> str:
    """Compute a fast stat + live-expiry-mask fingerprint covering all local data sources."""
    gen = _GENERATION if generation is None else generation
    ts_now = now_dt.timestamp() if now_dt is not None else time.time()
    parts: List[str] = [
        f"w={window}",
        f"g={gen}",
        f"tb={int(ts_now // max(1, time_bucket_sec))}",
        _compute_live_expiry_and_rev_sig(now_dt=now_dt),
    ]
    for label, p in (
        ("live", LIVE_STATE_FILE),
        ("snap", SNAPSHOTS_FILE),
        ("pref", PREFERENCES_FILE),
        ("ntf", NOTIFY_STATE_FILE),
        ("cfg", discover_settings_file()),
    ):
        m, s = _stat_sig(p)
        parts.append(f"{label}:{m}:{s}")

    t_entries: List[str] = []
    for agy_root in _discover_agy_dirs():
        for name, sub in (
            ("meta", "cache/conversation_metadata.json"),
            ("db", "conversation_summaries.db"),
            ("db_wal", "conversation_summaries.db-wal"),
        ):
            m, s = _stat_sig(agy_root / sub)
            if m or s:
                parts.append(f"{name}:{m}:{s}")
        brain_dir = agy_root / "brain"
        if brain_dir.is_dir():
            pattern = str(brain_dir / "*" / ".system_generated" / "logs" / "transcript.jsonl")
            for path_str in sorted(glob.glob(pattern)):
                m, s = _stat_sig(Path(path_str))
                t_entries.append(f"{path_str}:{m}:{s}")
    parts.extend(t_entries)
    digest = hashlib.sha256("\n".join(parts).encode("utf-8", errors="replace")).hexdigest()[:16]
    return f'"{digest}"'


def invalidate_stats_cache() -> None:
    """Bump cache generation and clear active cached JSON bodies immediately after writes."""
    global _GENERATION
    with _LOCK:
        _GENERATION += 1
        _CACHE.clear()


def clear_all_stats_caches_for_test() -> None:
    """Reset both active cache and last-consistent fallback cache (for isolated tests)."""
    global _GENERATION
    with _LOCK:
        _GENERATION += 1
        _CACHE.clear()
        _LAST_CONSISTENT.clear()


def get_stats_http_response(window: str) -> Tuple[int, Optional[str], bytes, bool, bool]:
    """Return (http_status, etag, body_bytes, cache_hit, is_stale) with per-window single-flight
    and atomic post-build generation + fingerprint verification (CX-06).

    Never publishes or returns an unverified body built across concurrent mutations."""
    wlock = _window_lock(window)
    with wlock:
        for _attempt in range(_MAX_BUILD_ATTEMPTS):
            with _LOCK:
                gen_before = _GENERATION
            fp_before = compute_source_fingerprint(window, generation=gen_before)
            with _LOCK:
                cached = _CACHE.get(window)
                if cached is not None and cached[0] == fp_before and cached[1] == gen_before and _GENERATION == gen_before:
                    return 200, fp_before, cached[2], True, False

            payload = build_analytics(window=window)
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            fp_after = compute_source_fingerprint(window, generation=gen_before)

            with _LOCK:
                if _GENERATION == gen_before and fp_after == fp_before:
                    _CACHE[window] = (fp_after, gen_before, body)
                    _LAST_CONSISTENT[window] = (fp_after, body)
                    return 200, fp_after, body, False, False

        # All bounded attempts conflicted with concurrent writes or invalidation:
        # Never return the potentially torn unverified body.
        with _LOCK:
            last_ok = _LAST_CONSISTENT.get(window)
        if last_ok is not None:
            return 200, last_ok[0], last_ok[1], False, True
        return 503, None, b'{"error":"stats_busy_retry"}', False, False


def get_cached_stats_response(window: str) -> Tuple[str, bytes, bool]:
    """Backward-compatible wrapper returning (etag, serialized_json_bytes, cache_hit)."""
    status, etag, body, hit, _stale = get_stats_http_response(window)
    if status != 200 or etag is None:
        raise StatsCacheBusyError("stats snapshot busy due to concurrent source writes")
    return etag, body, hit
