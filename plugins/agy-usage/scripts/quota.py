#!/usr/bin/env python3
"""Official quota bucket telemetry analysis, snapshot history compaction, and manual calibration."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional, Tuple

from storage import (
    DAILY_ARCHIVE_FILE,
    LIVE_STATE_FILE,
    SNAPSHOTS_FILE,
    atomic_write_text,
    ensure_data_dir,
    file_lock,
    fmt_cst,
    fmt_duration,
    get_local_tz,
    parse_iso_dt,
)

CYCLE_RESET_TOLERANCE_SEC = 120


def valid_reset_dt(entry: Any) -> Optional[datetime]:
    """Return parsed reset_time datetime if present and not a 1970/1971 sentinel."""
    if not isinstance(entry, dict):
        return None
    dt = parse_iso_dt(entry.get("reset_time"))
    if dt is None or dt.year <= 1971:
        return None
    return dt


def is_explicit_sentinel_reset(entry: Any) -> bool:
    """True only when entry carries an explicitly parseable 1970/1971 sentinel reset_time."""
    if not isinstance(entry, dict):
        return False
    raw = entry.get("reset_time")
    if not isinstance(raw, str) or not raw.strip():
        return False
    dt = parse_iso_dt(raw)
    return dt is not None and dt.year <= 1971


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def is_implicit_idle_full(entry: Any) -> bool:
    """True only for agy v1.6.0 omitempty idle-full buckets: exact remaining_fraction==1,
    no reset_time key, no reset_in_seconds key, not disabled, not explicit 1970 sentinel."""
    if not isinstance(entry, dict):
        return False
    if entry.get("disabled"):
        return False
    if is_explicit_sentinel_reset(entry):
        return False
    if "reset_time" in entry or "reset_in_seconds" in entry:
        return False
    raw_rem = entry.get("remaining_fraction")
    if not _is_finite_number(raw_rem) or float(raw_rem) != 1.0:
        return False
    if "remaining_percentage" in entry:
        raw_pct = entry.get("remaining_percentage")
        if not _is_finite_number(raw_pct) or float(raw_pct) != 100.0:
            return False
    return True


def sanitize_raw_bucket(entry: Any) -> Optional[Dict[str, Any]]:
    """Strip untrusted internal fields and reject malformed/out-of-range numeric values on inbound quota entries."""
    if not isinstance(entry, dict):
        return None
    clean: Dict[str, Any] = {}
    has_rf = "remaining_fraction" in entry and entry["remaining_fraction"] is not None
    has_rp = "remaining_percentage" in entry and entry["remaining_percentage"] is not None
    rf_val: Optional[float] = None
    rp_val: Optional[float] = None
    if has_rf:
        if _is_finite_number(entry["remaining_fraction"]):
            v = float(entry["remaining_fraction"])
            if 0.0 <= v <= 1.0:
                rf_val = v
    if has_rp:
        if _is_finite_number(entry["remaining_percentage"]):
            v = float(entry["remaining_percentage"])
            if 0.0 <= v <= 100.0:
                rp_val = v
    if (has_rf and rf_val is None) or (has_rp and rp_val is None):
        rf_val = None
        rp_val = None
    elif rf_val is not None and rp_val is not None and abs(rf_val * 100.0 - rp_val) > 0.5:
        rf_val = None
        rp_val = None
    if rf_val is not None:
        clean["remaining_fraction"] = entry["remaining_fraction"]
    if rp_val is not None:
        clean["remaining_percentage"] = entry["remaining_percentage"]
    if "remaining_amount" in entry:
        ra = entry["remaining_amount"]
        if ra is None or _is_finite_number(ra):
            clean["remaining_amount"] = ra
    if "reset_time" in entry:
        clean["reset_time"] = entry["reset_time"]
    if "reset_in_seconds" in entry:
        clean["reset_in_seconds"] = entry["reset_in_seconds"]
    if "disabled" in entry:
        clean["disabled"] = bool(entry["disabled"])
    return clean


def sanitize_raw_quota(raw_q: Any) -> Dict[str, Dict[str, Any]]:
    """Sanitize an inbound quota map, preserving only allowed raw keys per bucket."""
    if not isinstance(raw_q, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for bid, entry in raw_q.items():
        if not isinstance(bid, str) or not bid.strip():
            continue
        cleaned = sanitize_raw_bucket(entry)
        if cleaned is not None:
            out[bid] = cleaned
    return out


def load_live_state() -> Optional[Dict[str, Any]]:
    if not LIVE_STATE_FILE.exists():
        return None
    try:
        d = json.loads(LIVE_STATE_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def load_quota_snapshots(max_age_days: int = 14) -> List[Dict[str, Any]]:
    if not SNAPSHOTS_FILE.exists():
        return []
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    snaps: List[Dict[str, Any]] = []
    try:
        with SNAPSHOTS_FILE.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if not isinstance(d, dict):
                    continue
                dt = parse_iso_dt(d.get("captured_at"))
                if dt is None or dt < cutoff:
                    continue
                d["_dt"] = dt
                snaps.append(d)
    except Exception:
        return []
    snaps.sort(key=lambda s: (s["_dt"], int(s.get("state_revision") or 0)))
    return snaps


def infer_bucket_meta(bucket_id: str, reset_in_seconds: Optional[float]) -> Tuple[str, str, float, str, str]:
    """Return (chinese_label, window_kind, cycle_hours, pool_key, pool_desc)."""
    bid = bucket_id.lower()
    explicit_weekly = "week" in bid or "7d" in bid or "seven" in bid
    explicit_5h = "5h" in bid or "five" in bid or "hour" in bid or "short" in bid

    if explicit_5h and not explicit_weekly:
        is_five_h = True
        is_weekly = False
    elif explicit_weekly:
        is_weekly = True
        is_five_h = False
    elif reset_in_seconds is not None:
        is_weekly = reset_in_seconds > 6 * 3600
        is_five_h = not is_weekly
    else:
        is_weekly = False
        is_five_h = False

    if "3p" in bid or "claude" in bid or "anthropic" in bid or "gpt" in bid or "third" in bid:
        group = "Claude / GPT"
        pool_key = "claude_gpt"
        pool_desc = "Claude · GPT"
    elif "flash" in bid:
        group = "Gemini Flash"
        pool_key = "gemini_flash"
        pool_desc = "Gemini Flash"
    elif "gemini" in bid or "pro" in bid:
        group = "Gemini"
        pool_key = "gemini_pro"
        pool_desc = "Google Gemini"
    else:
        group = bucket_id
        pool_key = "other"
        pool_desc = bucket_id

    if is_weekly:
        return f"{group} · 每周限额", "weekly", 168.0, pool_key, pool_desc
    if is_five_h:
        return f"{group} · 当前用量 (5h)", "five_hour", 5.0, pool_key, pool_desc
    return f"{group} · 用量限额", "other", 168.0, pool_key, pool_desc


def extract_remaining_fraction(entry: Dict[str, Any]) -> Optional[float]:
    if not isinstance(entry, dict):
        return None
    if "remaining_fraction" in entry and entry["remaining_fraction"] is not None:
        try:
            v = float(entry["remaining_fraction"])
            if not math.isfinite(v):
                return None
            return max(0.0, min(1.0, v))
        except Exception:
            return None
    if "remaining_percentage" in entry and entry["remaining_percentage"] is not None:
        try:
            v = float(entry["remaining_percentage"]) / 100.0
            if not math.isfinite(v):
                return None
            return max(0.0, min(1.0, v))
        except Exception:
            return None
    return None


def _event_matches_bucket_pool(event_pool: str, bucket_pool_key: str) -> bool:
    if bucket_pool_key == "claude_gpt":
        return event_pool == "claude_gpt"
    if bucket_pool_key == "gemini_flash":
        return event_pool == "gemini_flash"
    if bucket_pool_key == "gemini_pro":
        return event_pool in ("gemini_pro", "gemini_flash")
    return False


def analyze_quota_buckets(
    live_state: Optional[Dict[str, Any]],
    snapshots: List[Dict[str, Any]],
    events: List[Dict[str, Any]],
    now: datetime,
) -> Dict[str, Any]:
    latest_quota: Dict[str, Any] = {}
    captured_at: Optional[datetime] = None
    source = "none"

    has_live_authority = False
    if live_state and isinstance(live_state.get("quota"), dict) and live_state["quota"]:
        latest_quota = live_state["quota"]
        captured_at = parse_iso_dt(live_state.get("captured_at"))
        source = live_state.get("source") or "statusline"
        has_live_authority = True
    elif snapshots:
        last = snapshots[-1]
        if isinstance(last.get("quota"), dict):
            latest_quota = last["quota"]
            captured_at = last["_dt"]
            source = last.get("source") or "snapshot"

    stale_seconds = (now - captured_at).total_seconds() if captured_at else None

    buckets: List[Dict[str, Any]] = []
    for bid, raw in sorted(latest_quota.items()):
        if not isinstance(raw, dict):
            continue
        rem_frac = extract_remaining_fraction(raw)
        rem_amt = raw.get("remaining_amount")
        reset_dt = parse_iso_dt(raw.get("reset_time"))
        if reset_dt is not None and reset_dt.year <= 1971:
            reset_dt = None
        reset_in_sec = raw.get("reset_in_seconds")
        is_idle_full = (
            reset_dt is None
            and rem_frac is not None
            and rem_frac >= 0.9999
            and (reset_in_sec is None or float(reset_in_sec) <= 0)
        )
        if is_idle_full:
            reset_in_sec = None
        elif reset_dt is not None:
            reset_in_sec = max(0.0, (reset_dt - now).total_seconds())
        elif reset_in_sec is not None and captured_at is not None:
            reset_in_sec = max(0.0, float(reset_in_sec) - (now - captured_at).total_seconds())
            reset_dt = now + timedelta(seconds=reset_in_sec)

        label, window_kind, cycle_hours, pool_key, pool_desc = infer_bucket_meta(bid, reset_in_sec)
        rem_pct = round(rem_frac * 100.0, 2) if rem_frac is not None else None
        used_pct = round((1.0 - rem_frac) * 100.0, 2) if rem_frac is not None else None
        raw_reset_dt = parse_iso_dt(raw.get("reset_time"))
        if raw_reset_dt is not None and raw_reset_dt.year <= 1971:
            raw_reset_dt = None
        raw_reset_sec = raw.get("reset_in_seconds")
        reset_passed = (not is_idle_full) and (
            (raw_reset_dt is not None and raw_reset_dt <= now)
            or (
                raw_reset_dt is None
                and raw_reset_sec is not None
                and float(raw_reset_sec) - ((now - captured_at).total_seconds() if captured_at else 0.0) <= 0
            )
        )

        time_elapsed_pct: Optional[float] = None
        pacing_ratio: Optional[float] = None
        cycle_start_dt: Optional[datetime] = None
        daily_safe_budget_pct: Optional[float] = None
        hourly_safe_budget_pct: Optional[float] = None

        if reset_dt is not None and cycle_hours > 0:
            cycle_start_dt = reset_dt - timedelta(hours=cycle_hours)
            elapsed_h = max(0.0, (now - cycle_start_dt).total_seconds() / 3600.0)
            time_elapsed_pct = round(min(100.0, (elapsed_h / cycle_hours) * 100.0), 2)
            min_elapsed_h = 0.5 if window_kind == "five_hour" else 6.0
            if (
                not reset_passed
                and used_pct is not None
                and used_pct >= 2.0
                and elapsed_h >= min_elapsed_h
                and time_elapsed_pct > 0.5
            ):
                pacing_ratio = round(used_pct / time_elapsed_pct, 2)
            if not reset_passed and rem_pct is not None and reset_in_sec is not None and reset_in_sec > 60:
                rem_hours = reset_in_sec / 3600.0
                hourly_safe_budget_pct = round(rem_pct / rem_hours, 2)
                if window_kind == "weekly":
                    rem_days = max(0.25, rem_hours / 24.0)
                    daily_safe_budget_pct = round(min(rem_pct, rem_pct / rem_days), 1)

        raw_series: List[Dict[str, Any]] = []
        live_seg_rev: Optional[int] = None
        if raw.get("segment_revision") is not None:
            try:
                live_seg_rev = int(raw["segment_revision"])
            except Exception:
                live_seg_rev = None
        live_seg_kind = str(raw.get("segment_kind") or "").strip() or None

        if reset_dt is not None or cycle_start_dt is not None:
            sorted_snaps = sorted(snapshots, key=lambda s: (s["_dt"], int(s.get("state_revision") or 0)))
            for s in sorted_snaps:
                q_map = s.get("quota")
                if not isinstance(q_map, dict):
                    continue
                q = q_map.get(bid)
                if not isinstance(q, dict):
                    continue
                rf = extract_remaining_fraction(q)
                if rf is None:
                    continue
                snap_reset_dt = valid_reset_dt(q)
                if reset_dt is not None and snap_reset_dt is not None:
                    if abs((snap_reset_dt - reset_dt).total_seconds()) > CYCLE_RESET_TOLERANCE_SEC:
                        continue
                elif cycle_start_dt is not None and s["_dt"] < cycle_start_dt:
                    continue
                elif reset_dt is None and cycle_start_dt is None:
                    continue
                snap_seg_rev: Optional[int] = None
                if q.get("segment_revision") is not None:
                    try:
                        snap_seg_rev = int(q["segment_revision"])
                    except Exception:
                        snap_seg_rev = None
                snap_state_rev: Optional[int] = None
                if s.get("state_revision") is not None:
                    try:
                        snap_state_rev = int(s["state_revision"])
                    except Exception:
                        snap_state_rev = None
                if live_seg_rev is not None:
                    if snap_seg_rev is not None:
                        if snap_seg_rev < live_seg_rev:
                            continue
                    elif snap_state_rev is None or snap_state_rev < live_seg_rev:
                        continue
                m_rev = q.get("manual_revision")
                raw_series.append(
                    {
                        "ts": s["_dt"].isoformat(),
                        "ts_cst": fmt_cst(s["_dt"], "%m-%d %H:%M"),
                        "remaining_pct": round(rf * 100.0, 2),
                        "used_pct": round((1.0 - rf) * 100.0, 2),
                        "_dt": s["_dt"],
                        "_reset_dt": snap_reset_dt,
                        "_reset_event": bool(q.get("reset_event")),
                        "_reconciled_up": bool(q.get("reconciled_up")),
                        "_seg_rev": snap_seg_rev,
                        "_manual_rev": int(m_rev) if m_rev is not None else None,
                    }
                )

        # Read-only monotonic purification:
        # Never truncate on unverified downward jumps (including trailing 87.5% -> 0% stale spikes).
        # Start a new observation segment ONLY on trusted structural evidence:
        #   (1) reset_time jump > CYCLE_RESET_TOLERANCE_SEC
        #   (2) writer-verified reset_event == True or reconciled_up == True
        #   (3) per-bucket manual_revision or segment_revision change
        # Legacy pre-reset points strictly above current authoritative live used_pct (+5%) are excluded.
        series: List[Dict[str, Any]] = []
        accepted_used: Optional[float] = None
        accepted_reset_dt: Optional[datetime] = None
        accepted_manual_rev: Optional[int] = None
        accepted_seg_rev: Optional[int] = None
        for pt in raw_series:
            pt_used = pt["used_pct"]
            pt_reset_dt = pt["_reset_dt"]
            pt_reset_event = pt["_reset_event"]
            pt_reconciled_up = pt["_reconciled_up"]
            pt_seg_rev = pt["_seg_rev"]
            pt_manual_rev = pt["_manual_rev"]

            if has_live_authority and used_pct is not None and not pt_reset_event and not pt_reconciled_up and pt_used > used_pct + 5.0:
                continue

            open_new_seg = False
            if series:
                if (
                    pt_reset_dt is not None
                    and accepted_reset_dt is not None
                    and (pt_reset_dt - accepted_reset_dt).total_seconds() > CYCLE_RESET_TOLERANCE_SEC
                ):
                    open_new_seg = True
                elif pt_reset_event or pt_reconciled_up:
                    open_new_seg = True
                elif pt_seg_rev is not None and pt_seg_rev != accepted_seg_rev:
                    open_new_seg = True
                elif pt_manual_rev is not None and pt_manual_rev != accepted_manual_rev:
                    open_new_seg = True

            if open_new_seg:
                series = [pt]
                accepted_used = pt_used
                accepted_reset_dt = pt_reset_dt
                accepted_manual_rev = pt_manual_rev
                accepted_seg_rev = pt_seg_rev
                continue

            if accepted_used is not None and pt_used < accepted_used - 0.05:
                # Unverified same-cycle rollback (mid-series or trailing): isolate as ambiguous, do NOT truncate.
                continue

            series.append(pt)
            accepted_used = pt_used
            if pt_reset_dt is not None:
                accepted_reset_dt = pt_reset_dt
            if pt_manual_rev is not None:
                accepted_manual_rev = pt_manual_rev
            if pt_seg_rev is not None:
                accepted_seg_rev = pt_seg_rev

        burn_pct_per_hour: Optional[float] = None
        tokens_per_1pct: Optional[float] = None
        projected_exhaust_hours: Optional[float] = None
        projected_rem_at_reset: Optional[float] = None
        burn_method = "none"

        if not reset_passed and len(series) >= 2:
            lookback_h = 5.0 if window_kind == "five_hour" else 24.0
            cutoff = now - timedelta(hours=lookback_h)
            recent = [pt for pt in series if pt["_dt"] >= cutoff]
            if len(recent) < 2:
                recent = series
            first, last_pt = recent[0], recent[-1]
            dt_hours = (last_pt["_dt"] - first["_dt"]).total_seconds() / 3600.0
            delta_used = last_pt["used_pct"] - first["used_pct"]
            min_obs_h = 0.05 if window_kind == "five_hour" else 0.75
            if dt_hours >= min_obs_h and delta_used >= 0.05:
                burn_pct_per_hour = round(delta_used / dt_hours, 3)
                burn_method = "observed"
                if pool_key != "other" and delta_used >= 0.2:
                    win_tokens = sum(
                        e["billable_tokens"]
                        for e in events
                        if first["_dt"] <= e["ts"] <= last_pt["_dt"]
                        and _event_matches_bucket_pool(e["pool"], pool_key)
                    )
                    if win_tokens > 0:
                        tokens_per_1pct = round(win_tokens / delta_used, 0)

        min_avg_h = 0.25 if window_kind == "five_hour" else 1.5
        if (
            not reset_passed
            and burn_pct_per_hour is None
            and live_seg_kind != "reconciled"
            and used_pct is not None
            and used_pct > 0.1
            and cycle_start_dt is not None
        ):
            elapsed_h = (now - cycle_start_dt).total_seconds() / 3600.0
            if elapsed_h >= min_avg_h:
                burn_pct_per_hour = round(used_pct / elapsed_h, 3)
                burn_method = "cycle_avg"

        if burn_pct_per_hour is not None and burn_pct_per_hour > 0 and rem_pct is not None and not reset_passed:
            projected_exhaust_hours = round(rem_pct / burn_pct_per_hour, 2)
            if reset_in_sec is not None:
                rem_hours = reset_in_sec / 3600.0
                projected_rem_at_reset = round(max(0.0, rem_pct - burn_pct_per_hour * rem_hours), 2)

        status = "ok"
        if raw.get("disabled"):
            status = "disabled"
        elif reset_passed:
            status = "reset_ready"
        elif used_pct is not None:
            if used_pct >= 80.0:
                status = "critical"
            elif used_pct >= 55.0 or (pacing_ratio is not None and pacing_ratio >= 1.35):
                status = "warning"

        idle_since: Optional[str] = None
        if is_idle_full and isinstance(raw.get("idle_since"), str) and raw["idle_since"].strip():
            idle_since = raw["idle_since"].strip()
        if reset_dt is not None:
            cycle_key = reset_dt.isoformat()
        elif is_idle_full and idle_since:
            cycle_key = f"idle:{idle_since}"
        else:
            cycle_key = "rolling"

        buckets.append(
            {
                "id": bid,
                "label": label,
                "pool_key": pool_key,
                "pool_desc": pool_desc,
                "window_kind": window_kind,
                "cycle_hours": cycle_hours,
                "remaining_pct": rem_pct,
                "used_pct": used_pct,
                "remaining_amount": rem_amt,
                "disabled": bool(raw.get("disabled", False)),
                "reset_passed": reset_passed,
                "reset_time": reset_dt.isoformat() if reset_dt else None,
                "reset_time_cst": fmt_cst(reset_dt, "%m-%d %H:%M") if reset_dt else "-",
                "reset_in_seconds": int(reset_in_sec) if reset_in_sec is not None else None,
                "reset_in_text": "已到期 · 下次调用刷新" if reset_passed else fmt_duration(reset_in_sec),
                "idle_since": idle_since,
                "cycle_key": cycle_key,
                "segment_revision": live_seg_rev,
                "segment_kind": live_seg_kind,
                "time_elapsed_pct": time_elapsed_pct,
                "pacing_ratio": pacing_ratio,
                "daily_safe_budget_pct": daily_safe_budget_pct,
                "hourly_safe_budget_pct": hourly_safe_budget_pct,
                "burn_pct_per_hour": burn_pct_per_hour,
                "burn_pct_per_day": round(burn_pct_per_hour * 24.0, 2) if burn_pct_per_hour is not None else None,
                "burn_method": burn_method,
                "projected_exhaust_hours": projected_exhaust_hours,
                "projected_exhaust_text": fmt_duration(projected_exhaust_hours * 3600.0)
                if projected_exhaust_hours is not None
                else "-",
                "projected_rem_at_reset": projected_rem_at_reset,
                "tokens_per_1pct": tokens_per_1pct,
                "status": status,
                "history": [{k: v for k, v in pt.items() if not k.startswith("_")} for pt in series[-120:]],
            }
        )

    pool_order = {"gemini_pro": 0, "gemini_flash": 1, "claude_gpt": 2, "other": 3}
    win_order = {"five_hour": 0, "weekly": 1, "other": 2}
    buckets.sort(key=lambda b: (pool_order.get(b["pool_key"], 9), win_order.get(b["window_kind"], 9), b["id"]))

    return {
        "has_live_quota": len(buckets) > 0,
        "source": source,
        "captured_at": captured_at.isoformat() if captured_at else None,
        "captured_at_cst": fmt_cst(captured_at, "%m-%d %H:%M:%S") if captured_at else "-",
        "stale_seconds": int(stale_seconds) if stale_seconds is not None else None,
        "stale_text": fmt_duration(stale_seconds) if stale_seconds is not None else "未采集",
        "snapshot_count": len(snapshots),
        "buckets": buckets,
    }


def _snapshots_lock_path() -> Path:
    return SNAPSHOTS_FILE.with_name(".snapshots.lock")


def _quota_sig(q: Any) -> str:
    if not isinstance(q, dict):
        return ""
    slim = {}
    for k, v in sorted(q.items()):
        if not isinstance(v, dict):
            continue
        rf = extract_remaining_fraction(v)
        slim[k] = (
            round(rf, 4) if rf is not None else None,
            v.get("reset_time"),
            bool(v.get("reset_event")),
            bool(v.get("reconciled_up")),
            v.get("manual_revision"),
            v.get("segment_revision"),
            v.get("segment_kind"),
            bool(is_implicit_idle_full(v) or v.get("idle_since")),
        )
    return json.dumps(slim, sort_keys=True)


def record_quota_snapshot(
    quota_obj: Dict[str, Any],
    source: str = "manual",
    extra: Optional[Dict[str, Any]] = None,
    force: bool = False,
    captured_at: Optional[str] = None,
    state_revision: Optional[int] = None,
) -> bool:
    ensure_data_dir()
    if not quota_obj:
        return False
    now = parse_iso_dt(captured_at) if captured_at else None
    if now is None:
        now = datetime.now(timezone.utc)
    now_iso = captured_at if (captured_at and parse_iso_dt(captured_at) is not None) else now.isoformat()

    with file_lock(_snapshots_lock_path(), timeout=1.5) as locked:
        if not locked:
            return False

        should_append = force
        if not should_append:
            last_snap = None
            if SNAPSHOTS_FILE.exists():
                try:
                    with SNAPSHOTS_FILE.open("rb") as fh:
                        fh.seek(0, os.SEEK_END)
                        size = fh.tell()
                        fh.seek(max(0, size - 4096))
                        lines = fh.read().decode("utf-8", errors="replace").splitlines()
                        for raw_ln in reversed(lines):
                            if not raw_ln.strip():
                                continue
                            try:
                                cand = json.loads(raw_ln)
                                if isinstance(cand, dict):
                                    last_snap = cand
                                    break
                            except Exception:
                                continue
                except Exception:
                    last_snap = None
            if last_snap is None:
                should_append = True
            else:
                last_dt = parse_iso_dt(last_snap.get("captured_at"))
                last_q = last_snap.get("quota") or {}
                if last_dt is None or (now - last_dt).total_seconds() >= 120:
                    should_append = True
                elif _quota_sig(last_q) != _quota_sig(quota_obj):
                    should_append = True

        if should_append:
            rec: Dict[str, Any] = {
                "captured_at": now_iso,
                "source": source,
                "quota": quota_obj,
            }
            if state_revision is not None:
                rec["state_revision"] = int(state_revision)
            if extra:
                rec.update(extra)
            with SNAPSHOTS_FILE.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                fh.flush()
            try:
                if SNAPSHOTS_FILE.stat().st_size > 512 * 1024:
                    _compact_quota_snapshots_unlocked(keep_days=30)
            except Exception:
                pass
        return should_append


def _compact_quota_snapshots_unlocked(keep_days: int = 30, keep_archive_days: int = 365) -> Dict[str, int]:
    if not SNAPSHOTS_FILE.exists() and not DAILY_ARCHIVE_FILE.exists():
        return {"before_lines": 0, "after_lines": 0, "archived_days": 0, "bytes_before": 0, "bytes_after": 0}

    bytes_before = SNAPSHOTS_FILE.stat().st_size if SNAPSHOTS_FILE.exists() else 0
    now_utc = datetime.now(timezone.utc)
    local_tz = get_local_tz()
    cutoff = now_utc - timedelta(days=max(1, keep_days))
    archive_cutoff_day = (now_utc - timedelta(days=max(keep_days + 1, keep_archive_days))).astimezone(local_tz).strftime("%Y-%m-%d")

    kept_raw: List[Dict[str, Any]] = []
    old_by_day: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    before_lines = 0

    if SNAPSHOTS_FILE.exists():
        with SNAPSHOTS_FILE.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                before_lines += 1
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if not isinstance(d, dict):
                    continue
                dt = parse_iso_dt(d.get("captured_at"))
                if dt is None:
                    continue
                if dt < cutoff:
                    day_key = dt.astimezone(local_tz).strftime("%Y-%m-%d")
                    q_map = d.get("quota")
                    if not isinstance(q_map, dict):
                        continue
                    for bid, bval in q_map.items():
                        if not isinstance(bval, dict):
                            continue
                        rf = extract_remaining_fraction(bval)
                        if rf is None:
                            continue
                        cur = old_by_day[day_key].get(bid)
                        if cur is None:
                            old_by_day[day_key][bid] = {"min_rem": rf, "last_rem": rf, "samples": 1}
                        else:
                            cur["min_rem"] = min(cur["min_rem"], rf)
                            cur["last_rem"] = rf
                            cur["samples"] += 1
                else:
                    kept_raw.append(d)

    compacted: List[Dict[str, Any]] = []
    sigs = [_quota_sig(x.get("quota")) for x in kept_raw]
    for i, item in enumerate(kept_raw):
        if i == 0 or i == len(kept_raw) - 1 or sigs[i] != sigs[i - 1] or sigs[i] != sigs[i + 1]:
            compacted.append(item)

    archived_days = 0
    if old_by_day or DAILY_ARCHIVE_FILE.exists():
        existing_arch: Dict[str, Any] = {}
        had_corrupt_or_expired = False
        if DAILY_ARCHIVE_FILE.exists():
            for line in DAILY_ARCHIVE_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    if isinstance(row, dict) and isinstance(row.get("date"), str):
                        if row["date"] >= archive_cutoff_day:
                            existing_arch[row["date"]] = row
                        else:
                            had_corrupt_or_expired = True
                    else:
                        had_corrupt_or_expired = True
                except Exception:
                    had_corrupt_or_expired = True
        for day_key, buckets_summary in sorted(old_by_day.items()):
            if day_key < archive_cutoff_day:
                continue
            prev = existing_arch.get(day_key)
            prev_buckets = prev.get("buckets") if isinstance(prev, dict) and isinstance(prev.get("buckets"), dict) else {}
            merged_buckets = dict(prev_buckets)
            for bid, b_stat in buckets_summary.items():
                old_b = merged_buckets.get(bid)
                if isinstance(old_b, dict) and old_b.get("min_rem") is not None:
                    merged_buckets[bid] = {
                        "min_rem": min(float(old_b["min_rem"]), b_stat["min_rem"]),
                        "last_rem": b_stat["last_rem"],
                        "samples": int(old_b.get("samples") or 0) + b_stat["samples"],
                    }
                else:
                    merged_buckets[bid] = b_stat
            existing_arch[day_key] = {"date": day_key, "buckets": merged_buckets}
            archived_days += 1
        if archived_days > 0 or had_corrupt_or_expired:
            arch_text = "".join(json.dumps(existing_arch[k], ensure_ascii=False) + "\n" for k in sorted(existing_arch.keys()))
            atomic_write_text(DAILY_ARCHIVE_FILE, arch_text)

    bytes_after = 0
    if SNAPSHOTS_FILE.exists() or compacted:
        snap_text = "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in compacted)
        atomic_write_text(SNAPSHOTS_FILE, snap_text)
        bytes_after = SNAPSHOTS_FILE.stat().st_size

    return {
        "before_lines": before_lines,
        "after_lines": len(compacted),
        "archived_days": archived_days,
        "bytes_before": bytes_before,
        "bytes_after": bytes_after,
    }


def compact_quota_snapshots(keep_days: int = 30) -> Dict[str, Any]:
    """Thread/process-safe wrapper around snapshot compaction and daily archiving (fail-closed)."""
    ensure_data_dir()
    with file_lock(_snapshots_lock_path(), timeout=3.0) as locked:
        if not locked:
            sz = SNAPSHOTS_FILE.stat().st_size if SNAPSHOTS_FILE.exists() else 0
            return {
                "before_lines": 0,
                "after_lines": 0,
                "archived_days": 0,
                "bytes_before": sz,
                "bytes_after": sz,
                "skipped_locked": True,
            }
        return _compact_quota_snapshots_unlocked(keep_days=keep_days)


def save_manual_quota(bucket: str, remaining_pct: float, reset_str: Optional[str] = None) -> Dict[str, Any]:
    """Shared helper for both CLI and Web UI manual quota recording."""
    ensure_data_dir()
    rem_pct = max(0.0, min(100.0, float(remaining_pct)))
    reset_iso: Optional[str] = None
    reset_in_sec: Optional[int] = None

    if reset_str and reset_str.strip():
        local_tz = get_local_tz()
        now_local = datetime.now(local_tz)
        raw = reset_str.strip()
        dt_local: Optional[datetime] = None
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%m-%d %H:%M", "%Y-%m-%dT%H:%M"):
            try:
                parsed = datetime.strptime(raw, fmt)
                if fmt == "%m-%d %H:%M":
                    parsed = parsed.replace(year=now_local.year)
                    cand_local = parsed.replace(tzinfo=local_tz)
                    if cand_local < now_local - timedelta(hours=12):
                        cand_local = parsed.replace(year=now_local.year + 1, tzinfo=local_tz)
                    dt_local = cand_local
                else:
                    dt_local = parsed.replace(tzinfo=local_tz)
                break
            except ValueError:
                continue
        if dt_local is None:
            raise ValueError(f"无法解析重置时间: {raw}（格式如 2026-12-02 08:00 或 12-02 08:00）")
        dt_utc = dt_local.astimezone(timezone.utc)
        reset_iso = dt_utc.isoformat()
        reset_in_sec = max(0, int((dt_utc - datetime.now(timezone.utc)).total_seconds()))

    bid = bucket.strip()
    snapshot_recorded = False
    with file_lock(LIVE_STATE_FILE.with_name(".state.lock"), timeout=1.5) as locked:
        if not locked:
            raise TimeoutError("获取状态文件锁超时，已放弃写入，请稍后重试")

        now_utc = datetime.now(timezone.utc)
        now_iso = now_utc.isoformat()
        existing_quota: Dict[str, Any] = {}
        existing_state: Dict[str, Any] = {}
        if LIVE_STATE_FILE.exists():
            try:
                old = json.loads(LIVE_STATE_FILE.read_text(encoding="utf-8"))
                if isinstance(old, dict):
                    existing_state = old
                    if isinstance(old.get("quota"), dict):
                        existing_quota = dict(old["quota"])
            except Exception:
                pass

        prev_entry = existing_quota.get(bid) if isinstance(existing_quota.get(bid), dict) else None
        prev_rem = extract_remaining_fraction(prev_entry) if prev_entry is not None else None
        baseline_rem: Optional[float] = None
        if isinstance(prev_entry, dict):
            if prev_entry.get("source") == "manual" and prev_entry.get("manual_baseline_rem") is not None:
                try:
                    baseline_rem = float(prev_entry["manual_baseline_rem"])
                except Exception:
                    baseline_rem = prev_rem
            else:
                baseline_rem = prev_rem

        prev_mrev = int(prev_entry.get("manual_revision") or 0) if isinstance(prev_entry, dict) else 0
        new_mrev = prev_mrev + 1

        entry: Dict[str, Any] = {
            "remaining_fraction": round(rem_pct / 100.0, 4),
            "source": "manual",
            "manual_updated_at": now_iso,
            "manual_revision": new_mrev,
        }
        if baseline_rem is not None:
            entry["manual_baseline_rem"] = round(baseline_rem, 4)

        if reset_iso:
            entry["reset_time"] = reset_iso
            if reset_in_sec is not None:
                entry["reset_in_seconds"] = reset_in_sec
        else:
            inherited_dt = valid_reset_dt(prev_entry) if isinstance(prev_entry, dict) else None
            if inherited_dt is not None and inherited_dt > now_utc:
                reset_iso = prev_entry.get("reset_time")  # type: ignore[union-attr]
                entry["reset_time"] = reset_iso
                entry["reset_in_seconds"] = max(0, int((inherited_dt - now_utc).total_seconds()))
            else:
                entry["manual_no_timer"] = True

        existing_quota[bid] = entry

        state_revision = int(existing_state.get("state_revision") or 0) + 1
        state = {k: v for k, v in existing_state.items() if k != "email"}
        state["captured_at"] = now_iso
        state["source"] = "manual"
        state["state_revision"] = state_revision
        state["quota"] = existing_quota

        # Unified lock & commit order: commit authoritative live_state first, then append snapshot
        # while still holding .state.lock. Never roll back committed live_state on snapshot failure.
        atomic_write_text(LIVE_STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2))
        try:
            snapshot_recorded = bool(
                record_quota_snapshot(
                    existing_quota,
                    source="manual",
                    force=True,
                    captured_at=now_iso,
                    state_revision=state_revision,
                )
            )
            if not snapshot_recorded:
                sys.stderr.write(
                    f"agy-usage warning: live_state committed (state_revision={state_revision}) "
                    "but quota snapshot append skipped/locked (observation gap)\n"
                )
        except Exception as exc:
            snapshot_recorded = False
            sys.stderr.write(
                f"agy-usage warning: live_state committed (state_revision={state_revision}) "
                f"but quota snapshot append failed: {exc}\n"
            )
    return {
        "ok": True,
        "bucket": bid,
        "remaining_pct": rem_pct,
        "reset_time": reset_iso,
        "state_revision": state_revision,
        "snapshot_recorded": snapshot_recorded,
    }
