#!/usr/bin/env python3
"""Fingerprint-guarded single-flight snapshot cache for /api/stats (zero redundant aggregation)."""

from __future__ import annotations

import glob
import hashlib
import json
import os
from pathlib import Path
import threading
import time
from typing import Dict, List, Tuple

from analytics import build_analytics
from storage import (
    LIVE_STATE_FILE,
    PREFERENCES_FILE,
    SNAPSHOTS_FILE,
    _discover_agy_dirs,
    discover_settings_file,
)

_LOCK = threading.Lock()
_CACHE: Dict[str, Tuple[str, bytes]] = {}
_GENERATION: int = 0
_TIME_BUCKET_SEC: int = 30


def _stat_sig(p: Path) -> Tuple[int, int]:
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def compute_source_fingerprint(window: str, *, time_bucket_sec: int = _TIME_BUCKET_SEC) -> str:
    """Compute a fast stat()-only fingerprint covering all local data sources + coarse time bucket."""
    parts: List[str] = [f"w={window}", f"g={_GENERATION}", f"tb={int(time.time() // max(1, time_bucket_sec))}"]
    for label, p in (
        ("live", LIVE_STATE_FILE),
        ("snap", SNAPSHOTS_FILE),
        ("pref", PREFERENCES_FILE),
        ("cfg", discover_settings_file()),
    ):
        m, s = _stat_sig(p)
        parts.append(f"{label}:{m}:{s}")

    t_entries: List[str] = []
    for agy_root in _discover_agy_dirs():
        for name, sub in (("meta", "cache/conversation_metadata.json"), ("db", "conversation_summaries.db")):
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
    """Bump cache generation and clear cached JSON bodies immediately after writes."""
    global _GENERATION
    with _LOCK:
        _GENERATION += 1
        _CACHE.clear()


def get_cached_stats_response(window: str) -> Tuple[str, bytes, bool]:
    """Return (etag, serialized_json_bytes, cache_hit) with single-flight coalescing."""
    with _LOCK:
        etag = compute_source_fingerprint(window)
        cached = _CACHE.get(window)
        if cached is not None and cached[0] == etag:
            return etag, cached[1], True
        payload = build_analytics(window=window)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        # Re-read generation in case a write invalidated while computing
        _CACHE[window] = (etag, body)
        return etag, body, False
