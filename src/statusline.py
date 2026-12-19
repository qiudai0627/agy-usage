#!/usr/bin/env python3
"""Antigravity CLI (agy) custom status line & real-time quota telemetry collector.

Renders a width-aware, CJK-measured, 4-bucket status line aligned on '已用 %':
- Deduplicates model name/effort when `stack_with_default` is active
- Fixed 4-bucket order: Gemini 5h, Gemini 周, Claude/GPT 5h, Claude/GPT 周
- Reserves right-hand margin (>= 22 cols by default) to avoid TUI toast overlap
- Never silently drops any bucket; missing buckets show `—` placeholder
"""

from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from core import (  # noqa: E402
    CYCLE_RESET_TOLERANCE_SEC,
    LIVE_STATE_FILE,
    analyze_quota_buckets,
    atomic_write_text,
    ensure_data_dir,
    evaluate_quota_notifications,
    extract_remaining_fraction,
    file_lock,
    fmt_cst,
    fmt_tokens,
    get_preferences,
    infer_bucket_meta,
    is_explicit_sentinel_reset,
    is_implicit_idle_full,
    load_agy_settings,
    parse_iso_dt,
    record_quota_snapshot,
    sanitize_raw_quota,
    valid_reset_dt,
)
from i18n import resolve_cli_lang  # noqa: E402

STATUS_L10N: Dict[str, Dict[str, Any]] = {
    "zh-CN": {
        "slots": [("g5h", "Gemini5h", "G5h"), ("gw", "Gemini周", "G周"), ("c5h", "Claude5h", "C5h"), ("cw", "Claude周", "C周")],
        "used": "已用",
        "ctx": "上下文",
        "ref_long": "待刷新",
        "ref_short": "待刷",
        "sub": "子:",
        "wait": "agy-usage: 等待状态数据...",
        "narrow": [
            "窗口过窄，完整四桶已用请看网页 (agy-usage)",
            "窗口过窄，完整四桶请看网页 agy-usage",
            "窗口过窄，请看网页 agy-usage",
            "看网页:agy-usage",
            "看网页",
            "网页",
        ],
    },
    "zh-TW": {
        "slots": [("g5h", "Gemini5h", "G5h"), ("gw", "Gemini週", "G週"), ("c5h", "Claude5h", "C5h"), ("cw", "Claude週", "C週")],
        "used": "已用",
        "ctx": "上下文",
        "ref_long": "待更新",
        "ref_short": "待更",
        "sub": "子:",
        "wait": "agy-usage: 等待狀態資料...",
        "narrow": [
            "視窗過窄，完整四格已用請看網頁 (agy-usage)",
            "視窗過窄，完整四格請看網頁 agy-usage",
            "視窗過窄，請看網頁 agy-usage",
            "看網頁:agy-usage",
            "看網頁",
            "網頁",
        ],
    },
    "en": {
        "slots": [("g5h", "Gemini5h", "G5h"), ("gw", "GeminiWk", "GWk"), ("c5h", "Claude5h", "C5h"), ("cw", "ClaudeWk", "CWk")],
        "used": "Used ",
        "ctx": "Context",
        "ref_long": "Refresh",
        "ref_short": "Ref",
        "sub": "Sub:",
        "wait": "agy-usage: waiting for telemetry...",
        "narrow": [
            "Window narrow, see all 4 quotas on Web (agy-usage)",
            "Window narrow, see Web UI (agy-usage)",
            "Narrow: check Web agy-usage",
            "Web:agy-usage",
            "Web UI",
            "Web",
        ],
    },
}

# ANSI styling
RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
MAGENTA = "\033[35m"
BLUE = "\033[34m"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

STATE_ICONS = {
    "idle": f"{GREEN}●{RESET}",
    "working": f"{CYAN}◉{RESET}",
    "tool_use": f"{BLUE}⚙{RESET}",
    "reviewing": f"{YELLOW}◎{RESET}",
    "authenticating": f"{YELLOW}●{RESET}",
    "initializing": f"{DIM}◌{RESET}",
    "error": f"{RED}✖{RESET}",
}


def used_color(used_pct: float) -> str:
    if used_pct >= 80.0:
        return RED
    if used_pct >= 55.0:
        return YELLOW
    return GREEN


def ctx_color(used_pct: float) -> str:
    if used_pct >= 80.0:
        return RED
    if used_pct >= 55.0:
        return YELLOW
    return CYAN


def mini_bar(used_pct: float, width: int = 4) -> str:
    clamped = max(0.0, min(100.0, used_pct))
    filled = int(round((clamped / 100.0) * width))
    return "█" * filled + "░" * max(0, width - filled)


def display_width(text: str) -> int:
    """Compute terminal column width after stripping ANSI sequences."""
    clean = ANSI_RE.sub("", text)
    w = 0
    for ch in clean:
        if unicodedata.combining(ch):
            continue
        eaw = unicodedata.east_asian_width(ch)
        w += 2 if eaw in ("W", "F") else 1
    return w


def short_countdown(seconds: Optional[float]) -> str:
    if seconds is None:
        return ""
    sec = int(max(0, round(seconds)))
    d, rem = divmod(sec, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d > 0:
        return f"{d}d{h}h"
    if h > 0:
        return f"{h}h{m:02d}m"
    return f"{m}m"


def is_stacked_mode(payload: Dict[str, Any]) -> bool:
    if "stack_with_default" in payload:
        return bool(payload["stack_with_default"])
    env_override = os.environ.get("AGY_STATUSLINE_STACK")
    if env_override is not None:
        return env_override.strip().lower() not in ("0", "false", "no")
    settings = load_agy_settings()
    sl = settings.get("statusLine")
    if isinstance(sl, dict) and "stack_with_default" in sl:
        return bool(sl.get("stack_with_default"))
    return True


def compact_model_label(model_obj: Dict[str, Any]) -> str:
    raw = str(model_obj.get("display_name") or model_obj.get("id") or "").strip()
    if not raw:
        return "AGY"
    s = raw.replace("Gemini ", "G").replace("Claude ", "C").replace(" (High)", "-H").replace(" (Medium)", "-M").replace(" (Low)", "-L")
    return s[:18]


def _valid_reset_dt(entry: Any) -> Optional[datetime]:
    return valid_reset_dt(entry)


def _bucket_pool_key(bid: str, entry: Any) -> str:
    sec: Optional[float] = None
    if isinstance(entry, dict):
        raw_sec = entry.get("reset_in_seconds")
        if isinstance(raw_sec, (int, float)) and not isinstance(raw_sec, bool):
            sec = float(raw_sec)
    return infer_bucket_meta(bid, sec)[3]


def _reconciled_floor(old: Any) -> Optional[float]:
    if not isinstance(old, dict):
        return None
    raw = old.get("reconciled_from_rem")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        v = float(raw)
        if 0.0 <= v <= 1.0:
            return v
    return None


def _inherit_segment_meta(target: Dict[str, Any], old: Dict[str, Any], *, keep_floor: bool = False) -> Dict[str, Any]:
    out = dict(target)
    if old.get("segment_revision") is not None:
        out["segment_revision"] = old["segment_revision"]
    if old.get("segment_kind") is not None:
        out["segment_kind"] = old["segment_kind"]
    if keep_floor and old.get("reconciled_from_rem") is not None:
        out["reconciled_from_rem"] = old["reconciled_from_rem"]
    return out


def _merge_freshest_quota(
    new_q: Dict[str, Any],
    prev_q: Dict[str, Any],
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Prevent stale in-memory quota from rolling back authoritative live_state,
    while honoring natural expiry (including agy v1.6.0 omitempty idle-full),
    verified sentinel resets, same-pool witnessed upward reconciliation with anti-bounce,
    and per-bucket manual overrides."""
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    tol = timedelta(seconds=CYCLE_RESET_TOLERANCE_SEC)
    clean_new = sanitize_raw_quota(new_q)
    merged: Dict[str, Any] = dict(prev_q)

    # Pass 1: Immutable pre-scan across all non-sentinel, non-disabled timed candidates
    # (including expired cand_dt <= now_dt so stale candidates within 120s cannot slip through).
    payload_has_older_cycle = False
    upward_buckets = set()
    valid_future_buckets = set()
    non_stale_present = set()

    for bid, cand in clean_new.items():
        if cand.get("disabled") or is_explicit_sentinel_reset(cand):
            continue
        c_dt = _valid_reset_dt(cand)
        if c_dt is None:
            continue
        c_rem = extract_remaining_fraction(cand)
        old = prev_q.get(bid) if isinstance(prev_q.get(bid), dict) else None
        o_dt = _valid_reset_dt(old) if old is not None else None
        o_rem = extract_remaining_fraction(old) if old is not None else None

        if o_dt is not None and o_dt > now_dt:
            if c_dt <= now_dt or c_dt < o_dt - tol:
                payload_has_older_cycle = True
                continue
            if abs((c_dt - o_dt).total_seconds()) <= CYCLE_RESET_TOLERANCE_SEC:
                if c_rem is not None and o_rem is not None and c_rem > o_rem + 1e-9:
                    if old.get("source") != "manual":
                        upward_buckets.add(bid)
                    continue
        if c_dt > now_dt:
            valid_future_buckets.add(bid)
            non_stale_present.add(bid)

    # Pass 2: Independent fresh witnesses (no circular endorsement from protected floor hits or upward frames).
    fresh_witnesses = set()
    for bid, cand in clean_new.items():
        if cand.get("disabled") or is_explicit_sentinel_reset(cand):
            continue
        c_dt = _valid_reset_dt(cand)
        if c_dt is None or c_dt <= now_dt:
            continue
        old = prev_q.get(bid)
        if not isinstance(old, dict) or old.get("source") == "manual":
            continue
        o_dt = _valid_reset_dt(old)
        o_rem = extract_remaining_fraction(old)
        c_rem = extract_remaining_fraction(cand)
        floor = _reconciled_floor(old)

        if o_dt is not None and o_dt > now_dt:
            if c_dt > o_dt + tol:
                fresh_witnesses.add(bid)
            elif abs((c_dt - o_dt).total_seconds()) <= CYCLE_RESET_TOLERANCE_SEC:
                if c_rem is not None and o_rem is not None and c_rem < o_rem - 1e-6:
                    if floor is not None and (c_rem <= floor + 1e-6 or len(upward_buckets) > 0):
                        continue
                    fresh_witnesses.add(bid)
        else:
            # Expired or idle bucket entering a new future cycle
            fresh_witnesses.add(bid)

    # Context corroboration for implicit omitempty idle-full buckets on expired cycles.
    prev_timed_ids = {
        k for k, v in prev_q.items() if isinstance(v, dict) and _valid_reset_dt(v) is not None
    }
    prev_active_future_ids = {
        k for k in prev_timed_ids if _valid_reset_dt(prev_q[k]) > now_dt  # type: ignore[operator]
    }

    def _all_prev_timed_covered_legally() -> bool:
        if not prev_timed_ids:
            return False
        for k in prev_timed_ids:
            c = clean_new.get(k)
            if not isinstance(c, dict):
                return False
            k_dt = _valid_reset_dt(c)
            if not (
                (k_dt is not None and k_dt > now_dt)
                or is_explicit_sentinel_reset(c)
                or is_implicit_idle_full(c)
            ):
                return False
        return True

    def _implicit_idle_context_ok(bid: str) -> bool:
        if payload_has_older_cycle:
            return False
        if prev_active_future_ids:
            return bool(valid_future_buckets - {bid})
        return _all_prev_timed_covered_legally()

    for bid, cand in clean_new.items():
        old = prev_q.get(bid)
        if not isinstance(old, dict):
            merged[bid] = dict(cand)
            continue

        cand_dt = _valid_reset_dt(cand)
        old_dt = _valid_reset_dt(old)
        cand_is_sentinel = is_explicit_sentinel_reset(cand)
        cand_is_implicit_idle = is_implicit_idle_full(cand)
        cand_rem = extract_remaining_fraction(cand)
        old_rem = extract_remaining_fraction(old)
        other_witnesses = fresh_witnesses - {bid}
        bid_pool = _bucket_pool_key(bid, cand)
        has_same_pool_witness = any(
            _bucket_pool_key(w, clean_new[w]) == bid_pool for w in other_witnesses
        )
        has_non_stale_same_pool_partner = any(
            _bucket_pool_key(p, clean_new[p]) == bid_pool for p in (non_stale_present - {bid})
        )
        sentinel_verified = (
            cand_is_sentinel
            and cand_rem is not None
            and cand_rem >= 0.9999
            and not payload_has_older_cycle
            and bool(other_witnesses)
        )

        # 0. Per-bucket manual override protection
        if old.get("source") == "manual":
            baseline_rem: Optional[float] = None
            if old.get("manual_baseline_rem") is not None:
                try:
                    baseline_rem = float(old["manual_baseline_rem"])
                except Exception:
                    baseline_rem = None
            floor_rem: Optional[float] = None
            if old_rem is not None and baseline_rem is not None:
                floor_rem = min(old_rem, baseline_rem)
            elif old_rem is not None:
                floor_rem = old_rem
            elif baseline_rem is not None:
                floor_rem = baseline_rem

            if sentinel_verified:
                merged[bid] = {**cand, "reset_event": True, "idle_since": now_dt.isoformat()}
            elif old_dt is not None and old_dt > now_dt:
                if cand_dt is not None and cand_dt <= now_dt:
                    merged[bid] = old
                elif cand_dt is not None and cand_dt > old_dt + tol:
                    merged[bid] = {**cand, "reset_event": True}
                elif (
                    cand_dt is not None
                    and abs((cand_dt - old_dt).total_seconds()) <= CYCLE_RESET_TOLERANCE_SEC
                    and cand_rem is not None
                    and floor_rem is not None
                    and cand_rem < floor_rem - 1e-6
                ):
                    merged[bid] = dict(cand)
                else:
                    merged[bid] = old
            elif old_dt is not None and old_dt <= now_dt:
                if cand_dt is not None and cand_dt > now_dt:
                    merged[bid] = {**cand, "reset_event": True}
                elif cand_is_sentinel and cand_rem is not None and cand_rem >= 0.9999:
                    merged[bid] = {**cand, "reset_event": True, "idle_since": now_dt.isoformat()}
                elif cand_is_implicit_idle and _implicit_idle_context_ok(bid):
                    merged[bid] = {
                        "remaining_fraction": 1.0,
                        "reset_event": True,
                        "idle_since": now_dt.isoformat(),
                    }
                else:
                    merged[bid] = old
            else:
                # manual_no_timer: do not overwrite just because old_dt is None.
                if (
                    cand_dt is not None
                    and cand_dt > now_dt
                    and cand_rem is not None
                    and floor_rem is not None
                    and cand_rem < floor_rem - 1e-6
                ):
                    merged[bid] = dict(cand)
                else:
                    merged[bid] = old
            continue

        # 1. Previous cycle naturally expired (or uninitialized non-manual without timer)
        if old_dt is None or old_dt <= now_dt:
            if cand_dt is not None and cand_dt > now_dt:
                merged[bid] = {**cand, "reset_event": True}
            elif cand_is_sentinel and cand_rem is not None and cand_rem >= 0.9999:
                if old_dt is None and old.get("idle_since"):
                    merged[bid] = {k: v for k, v in old.items() if k != "reset_event"}
                else:
                    merged[bid] = {**cand, "reset_event": True, "idle_since": now_dt.isoformat()}
            elif cand_is_implicit_idle:
                if old_dt is not None and old_dt <= now_dt:
                    if _implicit_idle_context_ok(bid):
                        merged[bid] = {
                            "remaining_fraction": 1.0,
                            "reset_event": True,
                            "idle_since": now_dt.isoformat(),
                        }
                    else:
                        merged[bid] = old
                else:
                    # Already idle-full without timer: keep idempotently (preserve idle_since & segment_revision).
                    merged[bid] = {k: v for k, v in old.items() if k != "reset_event"}
            else:
                merged[bid] = old
            continue

        # 2. Previous cycle is still in the future, candidate has no future reset_time
        if cand_dt is None:
            if sentinel_verified:
                merged[bid] = {**cand, "reset_event": True, "idle_since": now_dt.isoformat()}
            else:
                merged[bid] = old
            continue

        # 3. Both cand_dt and old_dt are valid timestamps, old_dt > now_dt
        if cand_dt <= now_dt or cand_dt < old_dt - tol:
            merged[bid] = old
        elif abs((cand_dt - old_dt).total_seconds()) <= CYCLE_RESET_TOLERANCE_SEC:
            floor = _reconciled_floor(old)
            if cand_rem is None and old_rem is not None:
                merged[bid] = old
            elif cand_rem is not None and old_rem is not None and cand_rem > old_rem:
                if not payload_has_older_cycle and len(upward_buckets) == 1 and has_same_pool_witness:
                    merged[bid] = {
                        **cand,
                        "reconciled_up": True,
                        "reconciled_from_rem": old_rem,
                        "segment_kind": "reconciled",
                    }
                else:
                    merged[bid] = old
            else:
                if floor is not None:
                    if payload_has_older_cycle or len(upward_buckets) > 0:
                        merged[bid] = old
                    elif cand_rem is not None and old_rem is not None and cand_rem < old_rem - 1e-9:
                        if not has_non_stale_same_pool_partner:
                            merged[bid] = old
                        elif cand_rem <= floor + 1e-6:
                            if has_same_pool_witness:
                                merged[bid] = _inherit_segment_meta(cand, old, keep_floor=False)
                            else:
                                merged[bid] = old
                        else:
                            merged[bid] = _inherit_segment_meta(cand, old, keep_floor=True)
                    else:
                        merged[bid] = _inherit_segment_meta(cand, old, keep_floor=True)
                else:
                    merged[bid] = _inherit_segment_meta(cand, old, keep_floor=False)
        else:
            merged[bid] = {**cand, "reset_event": True}
    return merged


def _read_disk_quota_only() -> Dict[str, Any]:
    """Read last atomically committed quota from LIVE_STATE_FILE without mutating disk."""
    if not LIVE_STATE_FILE.exists():
        return {}
    try:
        disk_state = json.loads(LIVE_STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(disk_state, dict) and isinstance(disk_state.get("quota"), dict):
            return dict(disk_state["quota"])
    except Exception:
        pass
    return {}


def persist_state(payload: Dict[str, Any]) -> None:
    try:
        ensure_data_dir()
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        state = {k: v for k, v in payload.items() if k != "email"}
        state["captured_at"] = now_iso
        state["source"] = "statusline"
        raw_quota_in = payload.get("quota")
        raw_quota: Optional[Dict[str, Any]] = (
            sanitize_raw_quota(raw_quota_in) if isinstance(raw_quota_in, dict) and raw_quota_in else None
        )
        if raw_quota == {}:
            raw_quota = None
        committed = False
        committed_quota: Optional[Dict[str, Any]] = None

        with file_lock(LIVE_STATE_FILE.with_name(".state.lock"), timeout=0.4) as locked:
            if not locked:
                # Fail-closed: zero live_state write, zero snapshot, zero notifications.
                # Render using last atomically committed disk quota so statusline stays consistent with GUI.
                payload["quota"] = _read_disk_quota_only()
                if os.environ.get("AGY_USAGE_DEBUG"):
                    sys.stderr.write("agy-usage persist warning: state lock timeout, skipped live_state & snapshot write\n")
                return

            prev_state: Dict[str, Any] = {}
            if LIVE_STATE_FILE.exists():
                try:
                    loaded = json.loads(LIVE_STATE_FILE.read_text(encoding="utf-8"))
                    if not isinstance(loaded, dict):
                        raise ValueError("live_state.json root is not an object")
                    prev_state = loaded
                except Exception as exc:
                    # Fail-closed on corrupt/unreadable existing state: do not overwrite blindly.
                    if os.environ.get("AGY_USAGE_DEBUG"):
                        sys.stderr.write(f"agy-usage persist warning: aborted write on prev_state read error: {exc}\n")
                    payload["quota"] = {}
                    return

            prev_q = prev_state.get("quota") if isinstance(prev_state.get("quota"), dict) else None
            merged_quota = raw_quota
            if raw_quota and prev_q:
                try:
                    merged_quota = _merge_freshest_quota(raw_quota, prev_q, now_dt=now_dt)
                except Exception as exc:
                    # Fail-closed on merge error: preserve existing authoritative disk state.
                    if os.environ.get("AGY_USAGE_DEBUG"):
                        sys.stderr.write(f"agy-usage persist warning: aborted write on merge error: {exc}\n")
                    payload["quota"] = dict(prev_q)
                    return

            state_revision = int(prev_state.get("state_revision") or 0) + 1
            state["state_revision"] = state_revision
            if merged_quota is not None:
                for _bid, _bval in merged_quota.items():
                    if not isinstance(_bval, dict):
                        continue
                    if _bval.get("reconciled_up") and _bval.get("segment_revision") is None:
                        _bval["segment_revision"] = state_revision
                        _bval["segment_kind"] = "reconciled"
                    elif _bval.get("reset_event") and _bval.get("segment_revision") is None:
                        _bval["segment_revision"] = state_revision
                        _bval["segment_kind"] = "reset"
                state["quota"] = merged_quota
            elif prev_q:
                merged_quota = dict(prev_q)
                state["quota"] = merged_quota
            else:
                state.pop("quota", None)

            # Unified commit order: write live_state first, update payload only after commit succeeds,
            # then append snapshot while still holding .state.lock.
            atomic_write_text(LIVE_STATE_FILE, json.dumps(state, ensure_ascii=False))
            committed = True
            committed_quota = merged_quota
            if committed_quota is not None:
                payload["quota"] = committed_quota

            if isinstance(committed_quota, dict) and committed_quota:
                model_obj = payload.get("model") or {}
                ctx = payload.get("context_window") or {}
                try:
                    recorded = record_quota_snapshot(
                        quota_obj=committed_quota,
                        source="statusline",
                        extra={
                            "model": model_obj.get("id") or model_obj.get("display_name") or "",
                            "conversation_id": payload.get("conversation_id") or "",
                            "total_input_tokens": ctx.get("total_input_tokens"),
                            "total_output_tokens": ctx.get("total_output_tokens"),
                        },
                        captured_at=now_iso,
                        state_revision=state_revision,
                    )
                    if not recorded and os.environ.get("AGY_USAGE_DEBUG"):
                        sys.stderr.write(
                            f"agy-usage persist info: live_state committed (state_revision={state_revision}), "
                            "snapshot deduped or skipped\n"
                        )
                except Exception as exc:
                    # Partial commit semantics: never roll back committed live_state on snapshot error.
                    sys.stderr.write(
                        f"agy-usage persist warning: live_state committed (state_revision={state_revision}) "
                        f"but snapshot write failed: {exc}\n"
                    )

        if committed and isinstance(committed_quota, dict) and committed_quota:
            if get_preferences().get("notifications_enabled"):
                eval_now = datetime.now(timezone.utc)
                q_info = analyze_quota_buckets(state, [], [], eval_now)
                evaluate_quota_notifications(q_info, now=eval_now, dispatch=True)
    except Exception as exc:
        if not committed:
            payload["quota"] = _read_disk_quota_only()
        if os.environ.get("AGY_USAGE_DEBUG"):
            sys.stderr.write(f"agy-usage persist warning: {exc}\n")


def extract_four_slots(payload: Dict[str, Any], lang: str = "zh-CN") -> List[Dict[str, Any]]:
    """Return fixed 4 slots in locked order: Gemini 5h, Gemini 周, Claude/GPT 5h, Claude/GPT 周."""
    loc = STATUS_L10N.get(lang, STATUS_L10N["zh-CN"])
    s_lbls = loc["slots"]
    slots_meta = [
        (s_lbls[0][0], s_lbls[0][1], s_lbls[0][2], "gemini", "five_hour"),
        (s_lbls[1][0], s_lbls[1][1], s_lbls[1][2], "gemini", "weekly"),
        (s_lbls[2][0], s_lbls[2][1], s_lbls[2][2], "claude_gpt", "five_hour"),
        (s_lbls[3][0], s_lbls[3][1], s_lbls[3][2], "claude_gpt", "weekly"),
    ]
    quota = payload.get("quota") if isinstance(payload.get("quota"), dict) else {}
    now = datetime.now(timezone.utc)

    pool_prio = {"gemini_pro": 0, "gemini_flash": 1, "claude_gpt": 2, "other": 3}

    def _slot_sort_key(item: Tuple[str, Any]) -> Tuple[int, str]:
        bid_k, raw_v = item
        rs = raw_v.get("reset_in_seconds") if isinstance(raw_v, dict) else None
        _, _, _, pk, _ = infer_bucket_meta(bid_k, float(rs) if isinstance(rs, (int, float)) else None)
        return (pool_prio.get(pk, 9), bid_k)

    matched: Dict[str, Dict[str, Any]] = {}
    for bid, raw in sorted((quota or {}).items(), key=_slot_sort_key):
        if not isinstance(raw, dict) or raw.get("disabled"):
            continue
        rf = extract_remaining_fraction(raw)
        reset_dt = _valid_reset_dt(raw)
        reset_sec = raw.get("reset_in_seconds")
        is_idle_full = reset_dt is None and rf is not None and rf >= 0.9999 and (reset_sec is None or float(reset_sec) <= 0)
        if is_idle_full:
            reset_sec = None
        elif reset_dt is not None:
            reset_sec = (reset_dt - now).total_seconds()
        elif reset_sec is not None:
            reset_sec = float(reset_sec)
            reset_dt = now + timedelta(seconds=max(0.0, reset_sec))

        _, kind, _, pool_key, _ = infer_bucket_meta(bid, reset_sec)
        pool_fam = "claude_gpt" if pool_key == "claude_gpt" else ("gemini" if pool_key.startswith("gemini") else "other")
        slot_key = None
        if pool_fam == "gemini" and kind == "five_hour":
            slot_key = "g5h"
        elif pool_fam == "gemini" and kind == "weekly":
            slot_key = "gw"
        elif pool_fam == "claude_gpt" and kind == "five_hour":
            slot_key = "c5h"
        elif pool_fam == "claude_gpt" and kind == "weekly":
            slot_key = "cw"

        if slot_key and slot_key not in matched:
            expired = (reset_dt is not None and reset_dt <= now) or (reset_sec is not None and reset_sec <= 0)
            used_pct = max(0.0, min(100.0, (1.0 - rf) * 100.0)) if rf is not None else None
            matched[slot_key] = {
                "present": rf is not None,
                "used_pct": used_pct,
                "expired": expired,
                "reset_dt": reset_dt,
                "reset_sec": max(0.0, reset_sec) if reset_sec is not None else None,
            }

    out: List[Dict[str, Any]] = []
    for key, full_lbl, short_lbl, _, kind in slots_meta:
        info = matched.get(key)
        if not info or not info.get("present") or info.get("used_pct") is None:
            out.append({"key": key, "full": full_lbl, "short": short_lbl, "kind": kind, "state": "missing"})
        elif info["expired"]:
            out.append(
                {
                    "key": key,
                    "full": full_lbl,
                    "short": short_lbl,
                    "kind": kind,
                    "state": "expired",
                    "used_pct": info["used_pct"],
                }
            )
        else:
            out.append(
                {
                    "key": key,
                    "full": full_lbl,
                    "short": short_lbl,
                    "kind": kind,
                    "state": "ok",
                    "used_pct": info["used_pct"],
                    "reset_dt": info["reset_dt"],
                    "reset_sec": info["reset_sec"],
                }
            )
    return out


def _fmt_pct(u: float, tight: bool = False) -> str:
    r = round(u, 1)
    if tight:
        return f"{round(u):.0f}%" if r >= 10.0 or r == 0.0 else f"{r:.1f}%"
    return f"{r:.1f}%"


def _fmt_slot_reset(s: Dict[str, Any], short_date: bool = False) -> str:
    if s["kind"] == "weekly" and s.get("reset_dt"):
        fmt = "%m-%d" if short_date else "%m-%d %H:%M"
        return f" {DIM}{fmt_cst(s['reset_dt'], fmt)}{RESET}"
    if s.get("reset_sec") is not None:
        return f" {DIM}{short_countdown(s['reset_sec'])}{RESET}"
    return ""


def _render_slot(s: Dict[str, Any], tier: int, lang: str = "zh-CN") -> str:
    """Render one bucket at tier 0 (richest) .. tier 6 (tightest), never dropping the bucket.

    Degradation prioritizes keeping reset dates/countdowns visible before falling back to
    percentage-only compact tiers:
      - tier 0: full label + bar + pct + full reset date/countdown (with full ctx bar & tokens)
      - tier 1: full label + bar + pct + full reset date/countdown (with compact ctx %)
      - tier 2: full label + pct + full reset date/countdown (drops bars)
      - tier 3: full label + tight pct + short reset date/countdown
      - tier 4: short label + tight pct + short reset date/countdown
      - tier 5: short label + tight pct (percentage only)
      - tier 6: ultra-tight short label + pct
    """
    loc = STATUS_L10N.get(lang, STATUS_L10N["zh-CN"])
    used_kw = loc["used"]
    used_tight = used_kw.strip() if lang != "en" else "U:"
    use_full_lbl = tier <= 3
    lbl = s["full"] if use_full_lbl else s["short"]
    pool_col = CYAN if s["key"].startswith("g") else MAGENTA
    lbl_s = f"{pool_col}{lbl}{RESET}"
    if s["state"] == "missing":
        return f"{lbl_s} {DIM}—{RESET}" if tier <= 5 else f"{lbl_s}:{DIM}—{RESET}"
    if s["state"] == "expired":
        return f"{lbl_s} {DIM}{loc['ref_long']}{RESET}" if use_full_lbl else f"{lbl_s}:{DIM}{loc['ref_short']}{RESET}"

    u = float(s["used_pct"])
    col = used_color(u)
    if tier in (0, 1):
        bar_s = f"{col}{mini_bar(u, 4)}{RESET} "
        rst = _fmt_slot_reset(s, short_date=False)
        return f"{lbl_s} {bar_s}{col}{used_kw}{_fmt_pct(u)}{RESET}{rst}"
    if tier == 2:
        rst = _fmt_slot_reset(s, short_date=False)
        return f"{lbl_s} {col}{used_kw}{_fmt_pct(u)}{RESET}{rst}"
    if tier in (3, 4):
        rst = _fmt_slot_reset(s, short_date=True)
        return f"{lbl_s} {col}{used_kw}{_fmt_pct(u, tight=True)}{RESET}{rst}"
    if tier == 5:
        return f"{lbl_s} {col}{used_kw}{_fmt_pct(u, tight=True)}{RESET}"
    return f"{lbl_s}{col}{used_tight}{_fmt_pct(u, tight=True)}{RESET}"


def _render_candidate(
    icon: str,
    model_seg: Optional[str],
    ctx_pct: Optional[float],
    ctx_tok: int,
    slots: List[Dict[str, Any]],
    running_subs: int,
    tier: int,
    lang: str = "zh-CN",
) -> str:
    loc = STATUS_L10N.get(lang, STATUS_L10N["zh-CN"])
    sep = f" {DIM}│{RESET} " if tier <= 5 else " "
    parts: List[str] = [icon]
    if model_seg and tier <= 3:
        parts.append(f"{BOLD}{CYAN}{model_seg}{RESET}")

    if ctx_pct is not None:
        cc = ctx_color(ctx_pct)
        if tier == 0:
            tok_s = f" {DIM}{fmt_tokens(ctx_tok)}{RESET}" if ctx_tok > 0 else ""
            parts.append(f"{loc['ctx']} {cc}{mini_bar(ctx_pct, 4)} {ctx_pct:.1f}%{RESET}{tok_s}")
        elif tier <= 3:
            parts.append(f"{loc['ctx']} {cc}{ctx_pct:.0f}%{RESET}")
        elif tier <= 5:
            parts.append(f"ctx {cc}{ctx_pct:.0f}%{RESET}")

    g_pair = f"{_render_slot(slots[0], tier, lang)} {_render_slot(slots[1], tier, lang)}"
    c_pair = f"{_render_slot(slots[2], tier, lang)} {_render_slot(slots[3], tier, lang)}"
    parts.append(g_pair)
    parts.append(c_pair)

    if running_subs > 0 and tier <= 3:
        parts.append(f"{MAGENTA}{loc['sub']}{running_subs}{RESET}")

    return sep.join(parts)


def render(payload: Dict[str, Any]) -> str:
    lang = resolve_cli_lang(payload.get("lang"))
    loc = STATUS_L10N.get(lang, STATUS_L10N["zh-CN"])
    width = int(payload.get("terminal_width") or 120)
    right_margin = max(16, int(os.environ.get("AGY_STATUSLINE_RIGHT_MARGIN", "22")))
    budget = max(0, width - right_margin)

    state = str(payload.get("agent_state") or "idle").lower()
    icon = STATE_ICONS.get(state, f"{DIM}•{RESET}")

    stacked = is_stacked_mode(payload)
    model_seg = None if stacked else compact_model_label(payload.get("model") or {})

    ctx = payload.get("context_window") or {}
    ctx_pct = float(ctx["used_percentage"]) if ctx.get("used_percentage") is not None else None
    cur_u = ctx.get("current_usage") or {}
    ctx_tok = int(cur_u.get("input_tokens") or 0) + int(cur_u.get("cache_read_input_tokens") or 0)

    slots = extract_four_slots(payload, lang=lang)
    subagents = payload.get("subagents") or []
    running_subs = sum(1 for s in subagents if isinstance(s, dict) and s.get("status") == "running")

    for tier in range(7):
        line = _render_candidate(icon, model_seg, ctx_pct, ctx_tok, slots, running_subs, tier, lang=lang)
        if display_width(line) <= budget:
            return line

    # Ultra-narrow fallback: always obey >=16 right margin; clear CYAN hint (no whole-line DIM)
    fallback_budget = budget if budget >= 1 else max(0, width - 16)
    hints = [f"{icon} {CYAN}{txt}{RESET}" for txt in loc["narrow"]] + [icon]
    for cand in hints:
        if display_width(cand) <= fallback_budget:
            return cand
    return ""


def main() -> int:
    try:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        raw = sys.stdin.read()
        if not raw.strip():
            loc = STATUS_L10N.get(resolve_cli_lang(), STATUS_L10N["zh-CN"])
            print(f"{DIM}{loc['wait']}{RESET}")
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return 0
        persist_state(payload)
        print(render(payload))
    except Exception as exc:
        if os.environ.get("AGY_USAGE_DEBUG"):
            sys.stderr.write(f"agy-usage render warning: {exc}\n")
        print(f"{DIM}agy-usage{RESET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
