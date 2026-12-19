#!/usr/bin/env python3
"""Isolated unit & concurrency regression tests for agy-usage (Blades A & C)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"


def _run_in_sandbox(code: str, extra_env: dict | None = None) -> str:
    with tempfile.TemporaryDirectory() as tmp:
        agy_dir = Path(tmp) / "fake_agy"
        data_dir = Path(tmp) / "fake_cache"
        agy_dir.mkdir(parents=True)
        data_dir.mkdir(parents=True)
        env = dict(os.environ)
        env["AGY_DATA_DIR"] = str(agy_dir)
        env["AGY_USAGE_DATA_DIR"] = str(data_dir)
        env["PYTHONPATH"] = str(SRC_DIR)
        if extra_env:
            env.update(extra_env)
        out = subprocess.check_output([sys.executable, "-c", code], env=env, text=True)
        return out


class TestStatuslineBladeA(unittest.TestCase):
    def test_four_buckets_widths_and_stack_dedup(self) -> None:
        code = r"""
import json, re, statusline
from datetime import datetime, timedelta, timezone

fut_w = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
fut_5h = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
payload = {
    "agent_state": "idle",
    "stack_with_default": True,
    "model": {"id": "Gemini 4 Carbon (High)", "display_name": "Gemini 4 Carbon (High)", "effort": "high"},
    "context_window": {"used_percentage": 37.8, "current_usage": {"input_tokens": 3100, "cache_read_input_tokens": 400000}},
    "quota": {
        "gemini-5h": {"remaining_fraction": 0.821, "reset_time": fut_5h, "reset_in_seconds": 10800},
        "gemini-weekly": {"remaining_fraction": 0.842, "reset_time": fut_w, "reset_in_seconds": 432000},
        "3p-5h": {"remaining_fraction": 0.76, "reset_time": fut_5h, "reset_in_seconds": 10800},
        "3p-weekly": {"remaining_fraction": 0.38, "reset_time": fut_w, "reset_in_seconds": 432000},
    },
}

for w in (80, 105, 120, 160):
    p = dict(payload, terminal_width=w)
    out = statusline.render(p)
    clean = re.sub(r"\x1b\[[0-9;]*m", "", out)
    # Must NOT repeat model name or effort in stack mode
    for forbidden in ("Gemini 4", "Carbon", "Neon", "High"):
        assert forbidden not in clean, f"Forbidden {forbidden!r} in {clean!r}"
    # All 4 buckets must appear in order
    has_full = all(t in clean for t in ("Gemini5h", "Gemini周", "Claude5h", "Claude周"))
    has_short = all(t in clean for t in ("G5h", "G周", "C5h", "C周"))
    assert has_full or has_short, f"Missing bucket at width {w}: {clean!r}"
    # Must explicitly include '已用' (never bare percentage) and pool identity colors (CYAN / MAGENTA)
    assert clean.count("已用") == 4, f"Expected 4 '已用' markers at width {w}: {clean!r}"
    assert "\x1b[36mGemini5h\x1b[0m" in out or "\x1b[36mG5h\x1b[0m" in out, f"Missing CYAN Gemini label at w={w}: {out!r}"
    assert "\x1b[35mClaude周\x1b[0m" in out or "\x1b[35mC周\x1b[0m" in out, f"Missing MAGENTA Claude label at w={w}: {out!r}"
    # Respect right margin (>= 16 cols)
    vis_w = statusline.display_width(out)
    assert vis_w <= w - 16, f"Width {vis_w} exceeded budget for w={w}: {clean!r}"

# Ultra-narrow widths (40, 52, 60) must ALWAYS obey >=16 right margin and show clear CYAN web prompt (no DIM)
heavy = dict(
    payload,
    quota={
        "gemini-5h": {"remaining_fraction": 0.2, "reset_time": fut_5h, "reset_in_seconds": 10800},
        "gemini-weekly": {"remaining_fraction": 0.2, "reset_time": fut_w, "reset_in_seconds": 432000},
        "3p-5h": {"remaining_fraction": 0.2, "reset_time": fut_5h, "reset_in_seconds": 10800},
        "3p-weekly": {"remaining_fraction": 0.2, "reset_time": fut_w, "reset_in_seconds": 432000},
    },
)
for w in (40, 52, 60):
    out_u = statusline.render(dict(heavy, terminal_width=w))
    clean_u = re.sub(r"\x1b\[[0-9;]*m", "", out_u)
    vis_u = statusline.display_width(out_u)
    assert vis_u <= w - 16, f"R2 margin violated at w={w}: vis={vis_u} > {w - 16} ({clean_u!r})"
    assert "网页" in clean_u and "agy-usage" in clean_u, f"Missing web hint at w={w}: {clean_u!r}"
    assert "\x1b[36m" in out_u and "\x1b[2m" not in out_u, f"Ultra-narrow hint must use CYAN without DIM at w={w}: {out_u!r}"

# Extremely narrow (30 cols) still obeys >=16 right margin with clear CYAN short hint
out_30 = statusline.render(dict(heavy, terminal_width=30))
assert statusline.display_width(out_30) <= 30 - 16, out_30
assert "网页" in re.sub(r"\x1b\[[0-9;]*m", "", out_30), out_30
assert "\x1b[36m" in out_30 and "\x1b[2m" not in out_30, out_30

# Missing bucket must show placeholder, never fake 0%
partial = dict(payload, terminal_width=120, quota={"gemini-weekly": {"remaining_fraction": 0.85, "reset_time": fut_w}})
clean_p = re.sub(r"\x1b\[[0-9;]*m", "", statusline.render(partial))
assert "Gemini5h —" in clean_p and "Claude5h —" in clean_p and "Claude周 —" in clean_p, clean_p
assert "已用0.0%" not in clean_p and "已用0%" not in clean_p, clean_p

# Date-preserving degradation: 176-col active session (with tokens), 160-col & 120-col must retain reset dates & countdowns
active_p = dict(
    heavy,
    context_window={"used_percentage": 24.5, "current_usage": {"input_tokens": 250000}},
)
for w_chk, need_hm in ((176, True), (160, True), (120, False)):
    out_d = statusline.render(dict(active_p, terminal_width=w_chk))
    clean_d = re.sub(r"\x1b\[[0-9;]*m", "", out_d)
    assert statusline.display_width(out_d) <= w_chk - 22, f"Budget exceeded at w={w_chk}: {clean_d!r}"
    if need_hm:
        assert len(re.findall(r"\d{2}-\d{2} \d{2}:\d{2}", clean_d)) == 2, f"Missing full reset dates at w={w_chk}: {clean_d!r}"
    else:
        assert len(re.findall(r"\d{2}-\d{2}", clean_d)) == 2, f"Missing short reset dates at w={w_chk}: {clean_d!r}"
    assert len(re.findall(r"\d+h\d{2}m", clean_d)) == 2, f"Missing 5h countdowns at w={w_chk}: {clean_d!r}"
print("STATUSLINE_OK")
"""
        self.assertIn("STATUSLINE_OK", _run_in_sandbox(code))


class TestCoreAlgorithmsAndFaultIsolation(unittest.TestCase):
    def test_f04_tokens_per_1pct_pool_isolation(self) -> None:
        code = r"""
from datetime import datetime, timedelta, timezone
import core

now = datetime.now(timezone.utc)
t1 = now - timedelta(hours=2)
t2 = now - timedelta(hours=1)
fut = (now + timedelta(days=4)).isoformat()

snaps = [
    {"_dt": t1, "quota": {"gemini-weekly": {"remaining_fraction": 0.90, "reset_time": fut}, "3p-weekly": {"remaining_fraction": 0.80, "reset_time": fut}}},
    {"_dt": t2, "quota": {"gemini-weekly": {"remaining_fraction": 0.89, "reset_time": fut}, "3p-weekly": {"remaining_fraction": 0.70, "reset_time": fut}}},
]
events = [
    {"ts": t1 + timedelta(minutes=10), "pool": "gemini_pro", "billable_tokens": 100_000},
    {"ts": t1 + timedelta(minutes=20), "pool": "claude_gpt", "billable_tokens": 900_000},
    {"ts": t1 + timedelta(minutes=30), "pool": "other", "billable_tokens": 500_000},
]
live = {"captured_at": now.isoformat(), "quota": snaps[-1]["quota"]}
res = core.analyze_quota_buckets(live, snaps, events, now)
by_id = {b["id"]: b for b in res["buckets"]}
assert by_id["gemini-weekly"]["tokens_per_1pct"] == 100000.0, by_id["gemini-weekly"]
assert by_id["3p-weekly"]["tokens_per_1pct"] == 90000.0, by_id["3p-weekly"]
print("F04_OK")
"""
        self.assertIn("F04_OK", _run_in_sandbox(code))

    def test_f05_reset_segmentation(self) -> None:
        code = r"""
from datetime import datetime, timedelta, timezone
import core

now = datetime.now(timezone.utc)
fut = (now + timedelta(hours=4)).isoformat()
snaps = [
    {"_dt": now - timedelta(minutes=70), "quota": {"gemini-5h": {"remaining_fraction": 0.08, "reset_time": fut}}},
    {"_dt": now - timedelta(minutes=50), "quota": {"gemini-5h": {"remaining_fraction": 0.98, "reset_time": fut}}},
    {"_dt": now - timedelta(minutes=20), "quota": {"gemini-5h": {"remaining_fraction": 0.94, "reset_time": fut}}},
]
live = {"captured_at": now.isoformat(), "quota": snaps[-1]["quota"]}
res = core.analyze_quota_buckets(live, snaps, [], now)
b = res["buckets"][0]
assert b["burn_method"] == "observed" and abs(b["burn_pct_per_hour"] - 8.0) < 0.05, b
print("F05_OK")
"""
        self.assertIn("F05_OK", _run_in_sandbox(code))

    def test_f16_corrupt_jsonl_lines_isolated(self) -> None:
        code = r"""
import json, os
from pathlib import Path
import core

tdir = Path(os.environ["AGY_DATA_DIR"]) / "brain/conv-1/.system_generated/logs"
tdir.mkdir(parents=True)
tfile = tdir / "transcript.jsonl"
lines = [
    json.dumps({"step_index": 1, "created_at": "2026-11-25T10:00:00Z", "model": "gemini-4-neon-high", "input_tokens": 1000, "cache_read_tokens": 200, "output_tokens": 50}),
    "42",
    "null",
    "{corrupt json",
    json.dumps({"step_index": 2, "created_at": "2026-11-25T10:01:00Z", "model": "gemini-4-neon-high", "input_tokens": "bad", "output_tokens": 50}),
    json.dumps({"step_index": 3, "created_at": "2026-11-25T10:02:00Z", "model": "claude-opus-5-5-high", "input_tokens": 500, "cache_read_tokens": 0, "output_tokens": 100}),
]
tfile.write_text("\n".join(lines) + "\n", encoding="utf-8")

evs = core.load_transcript_events()
assert len(evs) == 2 and evs[0]["step_index"] == 1 and evs[1]["step_index"] == 3, evs

core.SNAPSHOTS_FILE.write_text('42\n{"captured_at":"2026-11-25T10:00:00Z","quota":{"gemini-weekly":{"remaining_fraction":0.8}}}\n{bad\n', encoding="utf-8")
sn = core.load_quota_snapshots(max_age_days=3650)
assert len(sn) == 1, sn
print("F16_OK")
"""
        self.assertIn("F16_OK", _run_in_sandbox(code))


class TestConcurrencyAndHttpSecurity(unittest.TestCase):
    def test_f01_f03_concurrent_locks(self) -> None:
        code = r"""
import json, os, threading
from pathlib import Path
import core

tdir = Path(os.environ["AGY_DATA_DIR"]) / "brain/conv-c/.system_generated/logs"
tdir.mkdir(parents=True)
(tdir / "transcript.jsonl").write_text(
    json.dumps({"step_index": 1, "created_at": "2026-11-25T10:00:00Z", "model": "gemini-4-neon-high", "input_tokens": 100, "output_tokens": 20}) + "\n",
    encoding="utf-8",
)

errors = []
def worker(i: int) -> None:
    try:
        for j in range(6):
            core.record_quota_snapshot({"gemini-weekly": {"remaining_fraction": round(0.9 - (i*10+j)*0.001, 4)}}, force=True)
            if j % 2 == 0:
                core.compact_quota_snapshots(keep_days=30)
            core.load_transcript_events()
    except Exception as exc:
        errors.append(exc)

threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
for t in threads: t.start()
for t in threads: t.join()
assert not errors, errors
tmps = list(Path(os.environ["AGY_USAGE_DATA_DIR"]).glob("*.tmp"))
assert not tmps, f"Leftover tmp files: {tmps}"
print("CONCURRENCY_OK")
"""
        self.assertIn("CONCURRENCY_OK", _run_in_sandbox(code))

    def test_r1_lock_timeout_multiprocess_zero_writes_and_concurrent_buckets(self) -> None:
        """R1: Lock timeout across OS processes must fail closed (zero writes/compaction);
        concurrent two-bucket manual updates must both persist without overwriting each other."""
        code = r"""
import json, os, subprocess, sys, time
from pathlib import Path
import core, statusline

cache_dir = Path(os.environ["AGY_USAGE_DATA_DIR"])
agy_dir = Path(os.environ["AGY_DATA_DIR"])

def hold_lock_proc(lock_path: Path, hold_sec: float):
    ready_file = cache_dir / f".ready_{lock_path.name}"
    if ready_file.exists():
        ready_file.unlink()
    helper = (
        "import time, pathlib, core\n"
        f"with core.file_lock(pathlib.Path({str(lock_path)!r}), timeout=5.0) as ok:\n"
        "    assert ok\n"
        f"    pathlib.Path({str(ready_file)!r}).write_text('1')\n"
        f"    time.sleep({hold_sec})\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", helper], env=dict(os.environ))
    for _ in range(100):
        if ready_file.exists():
            break
        time.sleep(0.02)
    assert ready_file.exists(), f"Lock holder did not acquire {lock_path}"
    return proc

# 1. Hold .snapshots.lock across OS process -> force=True record & compact must both fail closed (zero writes)
seed_snap = (
    json.dumps({"captured_at": "2026-11-25T10:00:00+00:00", "source": "manual", "quota": {"gemini-weekly": {"remaining_fraction": 0.9}}}) + "\n" +
    json.dumps({"captured_at": "2026-11-25T10:01:00+00:00", "source": "manual", "quota": {"gemini-weekly": {"remaining_fraction": 0.9}}}) + "\n" +
    json.dumps({"captured_at": "2026-11-25T10:02:00+00:00", "source": "manual", "quota": {"gemini-weekly": {"remaining_fraction": 0.9}}}) + "\n"
)
core.SNAPSHOTS_FILE.write_text(seed_snap, encoding="utf-8")
snap_before = core.SNAPSHOTS_FILE.read_bytes()

p_snap = hold_lock_proc(core.SNAPSHOTS_FILE.with_name(".snapshots.lock"), 5.2)
try:
    wrote = core.record_quota_snapshot({"gemini-weekly": {"remaining_fraction": 0.1}}, source="manual", force=True)
    assert wrote is False, "force=True must NOT bypass lock timeout!"
    assert core.SNAPSHOTS_FILE.read_bytes() == snap_before, "Snapshots file modified despite lock timeout!"

    comp = core.compact_quota_snapshots(keep_days=30)
    assert comp.get("skipped_locked") is True, comp
    assert core.SNAPSHOTS_FILE.read_bytes() == snap_before, "Compact modified file despite lock timeout!"
finally:
    p_snap.terminate()
    p_snap.wait(timeout=3)

# 2. Hold .state.lock across OS process -> statusline.persist_state & save_manual_quota must do zero writes
seed_state = json.dumps({"source": "seed", "quota": {"gemini-weekly": {"remaining_fraction": 0.8}}})
core.LIVE_STATE_FILE.write_text(seed_state, encoding="utf-8")
state_before = core.LIVE_STATE_FILE.read_bytes()

p_state = hold_lock_proc(core.LIVE_STATE_FILE.with_name(".state.lock"), 3.2)
try:
    statusline.persist_state({"quota": {"gemini-weekly": {"remaining_fraction": 0.1}}})
    assert core.LIVE_STATE_FILE.read_bytes() == state_before, "statusline wrote live_state despite lock timeout!"

    failed_manual = False
    try:
        core.save_manual_quota("claude-weekly", 50.0)
    except TimeoutError:
        failed_manual = True
    assert failed_manual, "save_manual_quota must raise TimeoutError when .state.lock is held!"
    assert core.LIVE_STATE_FILE.read_bytes() == state_before, "save_manual_quota modified live_state despite lock timeout!"
finally:
    p_state.terminate()
    p_state.wait(timeout=3)

# 3. Hold .index.lock across OS process -> load_transcript_events must write ZERO shard files
tdir = agy_dir / "brain/conv-locked/.system_generated/logs"
tdir.mkdir(parents=True)
(tdir / "transcript.jsonl").write_text(
    json.dumps({"step_index": 1, "created_at": "2026-11-25T10:00:00Z", "model": "gemini-4-neon", "input_tokens": 100, "output_tokens": 10}) + "\n",
    encoding="utf-8",
)
p_idx = hold_lock_proc(cache_dir / ".index.lock", 2.5)
try:
    evs = core.load_transcript_events()
    assert len(evs) == 1
    shards = list(core.CONV_CACHE_DIR.glob("*.json")) if core.CONV_CACHE_DIR.exists() else []
    assert len(shards) == 0, f"Index shard written despite .index.lock held: {shards}"
finally:
    p_idx.terminate()
    p_idx.wait(timeout=3)

# 4. Two concurrent OS processes updating two DIFFERENT buckets via save_manual_quota -> both survive!
core.LIVE_STATE_FILE.unlink(missing_ok=True)
env = dict(os.environ)
c1 = "import core; core.save_manual_quota('gemini-weekly', 80.0)"
c2 = "import core; core.save_manual_quota('claude-weekly', 40.0)"
proc1 = subprocess.Popen([sys.executable, "-c", c1], env=env)
proc2 = subprocess.Popen([sys.executable, "-c", c2], env=env)
assert proc1.wait(timeout=10) == 0
assert proc2.wait(timeout=10) == 0
merged = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
assert "gemini-weekly" in merged["quota"] and "claude-weekly" in merged["quota"], merged
assert abs(merged["quota"]["gemini-weekly"]["remaining_fraction"] - 0.8) < 1e-4
assert abs(merged["quota"]["claude-weekly"]["remaining_fraction"] - 0.4) < 1e-4
print("R1_LOCK_MULTIPROC_OK")
"""
        self.assertIn("R1_LOCK_MULTIPROC_OK", _run_in_sandbox(code, {"AGY_USAGE_SUPPRESS_OS_NOTIFY": "1"}))

    def test_f13_http_host_origin_and_email_strip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["AGY_DATA_DIR"] = str(Path(tmp) / "agy")
            env["AGY_USAGE_DATA_DIR"] = str(Path(tmp) / "cache")
            Path(env["AGY_DATA_DIR"]).mkdir()
            Path(env["AGY_USAGE_DATA_DIR"]).mkdir()

            # Feed a payload containing email into statusline.py and verify email is stripped
            sample_in = json.dumps({
                "email": "secret_test@example.com",
                "plan_tier": "Pro",
                "quota": {"gemini-weekly": {"remaining_fraction": 0.85}},
            })
            subprocess.run(
                [sys.executable, str(SRC_DIR / "statusline.py")],
                input=sample_in,
                text=True,
                env=env,
                stdout=subprocess.DEVNULL,
                check=True,
            )

            import socket
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]

            proc = subprocess.Popen(
                [sys.executable, str(SRC_DIR / "cli.py"), "web", "--port", str(port), "--no-open"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                for _ in range(80):
                    try:
                        c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                        c.request("GET", "/api/stats")
                        r = c.getresponse()
                        body = r.read().decode("utf-8")
                        c.close()
                        if r.status == 200:
                            break
                    except Exception:
                        time.sleep(0.15)
                else:
                    self.fail("Server did not start within 12s")

                # 1. Email must not appear in /api/stats or live_state.json
                self.assertNotIn("secret_test@example.com", body)
                self.assertNotIn('"email"', body)

                # 2. Evil Host header -> 403 (DNS Rebinding defense)
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                c.request("GET", "/api/stats", headers={"Host": f"evil.attacker.com:{port}"})
                self.assertEqual(c.getresponse().status, 403)
                c.close()

                # 3. Cross-site text/plain simple POST -> 415
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                c.request(
                    "POST",
                    "/api/record-quota",
                    body='{"bucket":"gemini-weekly","remaining_pct":10}',
                    headers={"Host": f"127.0.0.1:{port}", "Content-Type": "text/plain"},
                )
                self.assertEqual(c.getresponse().status, 415)
                c.close()

                # 4. Cross-site Origin with application/json -> 403
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                c.request(
                    "POST",
                    "/api/record-quota",
                    body='{"bucket":"gemini-weekly","remaining_pct":10}',
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Content-Type": "application/json",
                        "Origin": "https://evil.example",
                    },
                )
                self.assertEqual(c.getresponse().status, 403)
                c.close()

                # 5. Legitimate same-origin JSON POST -> 200
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                c.request(
                    "POST",
                    "/api/record-quota",
                    body='{"bucket":"gemini-weekly","remaining_pct":75}',
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Content-Type": "application/json",
                        "Origin": f"http://127.0.0.1:{port}",
                    },
                )
                self.assertEqual(c.getresponse().status, 200)
                c.close()

                # 6. Preferences toggle via /api/preferences -> 200
                c = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                c.request(
                    "POST",
                    "/api/preferences",
                    body='{"notifications_enabled":true}',
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Content-Type": "application/json",
                        "Origin": f"http://127.0.0.1:{port}",
                    },
                )
                pref_resp = c.getresponse()
                pref_body = json.loads(pref_resp.read().decode("utf-8"))
                self.assertEqual(pref_resp.status, 200)
                self.assertTrue(pref_body["preferences"]["notifications_enabled"])
                c.close()
            finally:
                proc.terminate()
                proc.wait(timeout=3)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


class TestBladeDAndBladeE(unittest.TestCase):
    def test_f06_1000_sessions_o1_shard_write_and_legacy_migration(self) -> None:
        code = r"""
import json, os, time
from pathlib import Path
import core

agy = Path(os.environ["AGY_DATA_DIR"])
cache = Path(os.environ["AGY_USAGE_DATA_DIR"])

# 1. Verify legacy v1 monolithic transcript_index.json migrates and deletes itself
legacy_p = str(agy / "brain/legacy-conv/.system_generated/logs/transcript.jsonl")
Path(legacy_p).parent.mkdir(parents=True, exist_ok=True)
Path(legacy_p).write_text(
    json.dumps({"step_index": 1, "created_at": "2026-11-20T08:00:00Z", "model": "gemini-4-neon", "input_tokens": 100, "output_tokens": 10}) + "\n",
    encoding="utf-8",
)
st0 = Path(legacy_p).stat()
core.TRANSCRIPT_INDEX_FILE.write_text(
    json.dumps({
        "version": 1,
        "files": {
            legacy_p: {
                "mtime_ns": st0.st_mtime_ns,
                "size": st0.st_size,
                "events": [{
                    "conversation_id": "legacy-conv", "step_index": 1, "ts_iso": "2026-11-20T08:00:00+00:00",
                    "model": "gemini-4-neon", "pool": "gemini_pro", "input_tokens": 100, "cache_read_tokens": 0,
                    "output_tokens": 10, "total_tokens": 110, "billable_tokens": 110, "context_size": 100,
                    "est_cost_usd": 0.001, "cache_saved_usd": 0.0, "tool_count": 0, "tool_names": [],
                    "has_thinking": False, "has_error": False,
                }]
            }
        }
    }),
    encoding="utf-8",
)

# 2. Populate 1,000 synthetic sessions
line_tpl = json.dumps({"step_index": 1, "created_at": "2026-11-25T10:00:00Z", "model": "gemini-4-neon", "input_tokens": 500, "output_tokens": 50}) + "\n"
for idx in range(1000):
    d = agy / "brain" / f"conv-{idx:04d}" / ".system_generated" / "logs"
    d.mkdir(parents=True, exist_ok=True)
    (d / "transcript.jsonl").write_text(line_tpl, encoding="utf-8")

evs = core.load_transcript_events()
assert len(evs) == 1001, len(evs)
assert not core.TRANSCRIPT_INDEX_FILE.exists(), "Legacy monolithic index should be retired"
shards = list(core.CONV_CACHE_DIR.glob("*.json"))
assert len(shards) == 1001, len(shards)

# Snapshot shard mtimes before single-session update
before_mtimes = {p.name: p.stat().st_mtime_ns for p in shards}
time.sleep(0.02)

# Modify ONLY 1 session out of 1,001
target = agy / "brain" / "conv-0500" / ".system_generated" / "logs" / "transcript.jsonl"
with target.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"step_index": 2, "created_at": "2026-11-25T10:05:00Z", "model": "claude-opus-5-5", "input_tokens": 800, "output_tokens": 120}) + "\n")

t0 = time.perf_counter()
evs2 = core.load_transcript_events()
elapsed_ms = (time.perf_counter() - t0) * 1000.0
assert len(evs2) == 1002, len(evs2)

changed_shards = [p for p in core.CONV_CACHE_DIR.glob("*.json") if before_mtimes.get(p.name) != p.stat().st_mtime_ns]
written_bytes = sum(p.stat().st_size for p in changed_shards)
assert len(changed_shards) == 1, f"Expected O(1) 1 shard write, got {len(changed_shards)}"
assert written_bytes < 4096, f"Expected < 4KB written, got {written_bytes}"
print(f"F06_OK elapsed_ms={elapsed_ms:.1f} written_bytes={written_bytes}")
"""
        self.assertIn("F06_OK", _run_in_sandbox(code))

    def test_f08_f09_weblog_inode_and_doctor_readonly_then_fix(self) -> None:
        code = r"""
import json, os, subprocess, sys, threading, time
from pathlib import Path
import core, cli

# 1. F08 & R5: Concurrent locked append triggered by barrier right after rotate reads tail (before truncate)
#    must wait for .weblog.lock, preserve the marker after rotation AND across a subsequent rotation.
core.ensure_data_dir()
core.WEB_LOG_FILE.write_bytes((b"X" * 99 + b"\n") * 7000)  # ~700 KB
ino_before = core.WEB_LOG_FILE.stat().st_ino

read_tail_barrier = threading.Barrier(2, timeout=5)
append_done = threading.Event()
append_order = []

def after_read_hook() -> None:
    # Synchronize right after tail is read and BEFORE seek(0)/write/truncate
    read_tail_barrier.wait()
    # Give writer thread a moment to prove it blocks on .weblog.lock rather than slipping before truncate
    time.sleep(0.08)
    assert not append_done.is_set(), "Writer bypassed .weblog.lock during rotate!"
    append_order.append("rotate_truncate")

def concurrent_writer() -> None:
    read_tail_barrier.wait()
    stream = cli.LockedLogStream()
    stream.write("MARKER_AFTER_READ_TAIL_OK\n")
    append_order.append("writer_append")
    append_done.set()

t_writer = threading.Thread(target=concurrent_writer)
t_writer.start()
freed = core.rotate_web_log(
    max_bytes=512 * 1024,
    keep_bytes=128 * 1024,
    _after_read_hook=after_read_hook,
)
t_writer.join(timeout=5)
assert freed > 500 * 1024, freed
assert append_done.is_set(), "Writer did not complete"
assert append_order == ["rotate_truncate", "writer_append"], append_order
assert core.WEB_LOG_FILE.stat().st_ino == ino_before, "Inode changed during log rotation!"
assert core.WEB_LOG_FILE.read_text("utf-8").endswith("MARKER_AFTER_READ_TAIL_OK\n")

# Run another rotation after appending more data -> marker stays visible in rotated tail
assert core.append_web_log(b"SECOND_ROTATE_TAIL_MARKER\n") is True
core.rotate_web_log(max_bytes=64 * 1024, keep_bytes=32 * 1024)
tail_txt = core.WEB_LOG_FILE.read_text("utf-8")
assert "MARKER_AFTER_READ_TAIL_OK\n" in tail_txt and tail_txt.endswith("SECOND_ROTATE_TAIL_MARKER\n"), tail_txt[-120:]
assert core.WEB_LOG_FILE.stat().st_size < 64 * 1024

# Also verify fail-closed: if .weblog.lock is held by another OS process, rotate_web_log returns 0 & does not truncate
big_bytes = (b"Y" * 99 + b"\n") * 7000
core.WEB_LOG_FILE.write_bytes(big_bytes)
lock_path = core.WEB_LOG_FILE.with_name(".weblog.lock")
ready = core.DATA_DIR / ".ready_weblog"
ready.unlink(missing_ok=True)
p_wl = subprocess.Popen(
    [
        sys.executable, "-c",
        (
            "import time, pathlib, core\n"
            f"with core.file_lock(pathlib.Path({str(lock_path)!r}), timeout=5.0) as ok:\n"
            "    assert ok\n"
            f"    pathlib.Path({str(ready)!r}).write_text('1')\n"
            "    time.sleep(2.2)\n"
        ),
    ],
    env=dict(os.environ),
)
try:
    for _ in range(100):
        if ready.exists():
            break
        time.sleep(0.02)
    assert ready.exists()
    assert core.rotate_web_log(max_bytes=512 * 1024, keep_bytes=128 * 1024) == 0
    assert core.WEB_LOG_FILE.stat().st_size == len(big_bytes)
finally:
    p_wl.terminate()
    p_wl.wait(timeout=3)

# 2. F09 & doctor --fix: Read-only first, then repair corrupt lines + orphan tmp + missing statusLine
core.DAILY_ARCHIVE_FILE.write_text(
    '{"date":"2026-10-01","buckets":{"gemini-weekly":{"min_rem":0.5,"last_rem":0.6,"samples":2}}}\n'
    '{corrupt_archive_line\n'
    '{"date":"2026-10-02","buckets":{"gemini-weekly":{"min_rem":0.7,"last_rem":0.7,"samples":1}}}\n',
    encoding="utf-8",
)
orphan = core.DATA_DIR / ".orphan_test.tmp"
orphan.write_text("stale", encoding="utf-8")

rep_ro = core.run_doctor(stale_days=30, fix_issues=False)
pipe_ro = rep_ro["pipeline"]
assert pipe_ro["statusline_enabled"] is False
assert pipe_ro["corrupt_archive_lines"] == 1
assert pipe_ro["orphan_tmp_count"] == 1
assert orphan.exists(), "Read-only doctor must NOT delete files before --fix!"

rep_fix = core.run_doctor(stale_days=30, fix_issues=True)
assert rep_fix["pipeline"]["statusline_enabled"] is True
assert rep_fix["pipeline"]["corrupt_archive_lines"] == 0
assert rep_fix["pipeline"]["orphan_tmp_count"] == 0
assert not orphan.exists()
arch_rows = [json.loads(ln) for ln in core.DAILY_ARCHIVE_FILE.read_text("utf-8").splitlines() if ln.strip()]
assert [r["date"] for r in arch_rows] == ["2026-10-01", "2026-10-02"], arch_rows
cfg = core.load_agy_settings()
assert cfg["statusLine"]["stack_with_default"] is True, cfg
print("F08_F09_DOCTOR_OK")
"""
        self.assertIn("F08_F09_DOCTOR_OK", _run_in_sandbox(code, {"AGY_USAGE_SUPPRESS_OS_NOTIFY": "1"}))

    def test_candidate_a_notifications_dedup_and_confirmed_recovery(self) -> None:
        code = r"""
from datetime import datetime, timedelta, timezone
import core

now = datetime.now(timezone.utc)
c1_reset = (now + timedelta(hours=3)).isoformat()
c2_reset = (now + timedelta(hours=8)).isoformat()

# Default must be off
assert core.get_preferences()["notifications_enabled"] is False
core.set_preferences(notifications_enabled=True)
assert core.get_preferences()["notifications_enabled"] is True

def eval_q(rem_frac: float, reset_iso: str, source: str = "statusline", captured_dt=None):
    cap = (captured_dt or now).isoformat()
    ls = {"captured_at": cap, "source": source, "quota": {"gemini-5h": {"remaining_fraction": rem_frac, "reset_time": reset_iso}}}
    q_info = core.analyze_quota_buckets(ls, [], [], now)
    return core.evaluate_quota_notifications(q_info, now=now, dispatch=False)

# 1. Cross 80% used -> fires alert_80 once
r1 = eval_q(0.18, c1_reset)  # 82% used
assert [x["kind"] for x in r1["triggered"]] == ["alert_80"], r1
# Poll again at 84% -> deduplicated (0 alerts)
r2 = eval_q(0.16, c1_reset)
assert r2["triggered"] == [], r2

# 2. Cross 95% used -> fires alert_95 once
r3 = eval_q(0.04, c1_reset)  # 96% used
assert [x["kind"] for x in r3["triggered"]] == ["alert_95"], r3
r4 = eval_q(0.03, c1_reset)
assert r4["triggered"] == [], r4

# 3. Countdown hits zero (`reset_passed == True`) WITHOUT fresh post-reset telemetry -> MUST NOT fire recovery!
past_reset = (now - timedelta(minutes=2)).isoformat()
r_expired = eval_q(0.03, past_reset)
assert r_expired["triggered"] == [], f"Countdown zero must not fake recovery: {r_expired}"

# 4. Fresh official statusline confirms reset (used_pct drops to 4% on new cycle) -> fires recovery ONCE
r_rec = eval_q(0.96, c2_reset, source="statusline")
assert [x["kind"] for x in r_rec["triggered"]] == ["recovery"], r_rec
r_rec_dup = eval_q(0.95, c2_reset, source="statusline")
assert r_rec_dup["triggered"] == [], r_rec_dup
print("CANDIDATE_A_OK")
"""
        self.assertIn("CANDIDATE_A_OK", _run_in_sandbox(code, {"AGY_USAGE_SUPPRESS_OS_NOTIFY": "1"}))

    def test_candidate_b_week_over_week_and_timezone_override(self) -> None:
        code = r"""
from datetime import datetime, timedelta, timezone
import core

tz = core.get_local_tz()
assert core.get_tz_label() == "UTC+9", core.get_tz_label()

# Wednesday 14:00 UTC+9 -> 62 hours into current natural week
wed_local = datetime(2026, 11, 25, 14, 0, 0, tzinfo=tz)
now_utc = wed_local.astimezone(timezone.utc)
this_mon = datetime(2026, 11, 23, 0, 0, 0, tzinfo=tz).astimezone(timezone.utc)
last_mon = this_mon - timedelta(days=7)

def mk_ev(dt_utc, tok):
    return {
        "conversation_id": "c1",
        "ts": dt_utc,
        "input_tokens": tok,
        "cache_read_tokens": 0,
        "output_tokens": 0,
        "total_tokens": tok,
        "billable_tokens": tok,
        "est_cost_usd": 0.1,
        "cache_saved_usd": 0.0,
        "tool_count": 0,
    }

# Case 1: Only current-week events -> missing prior-week sample -> comparable == False
cur_only = [mk_ev(this_mon + timedelta(hours=10), 80_000)]
w_missing = core.compute_week_over_week(cur_only, now=now_utc, tz=tz)
assert w_missing["comparable"] is False, w_missing

# Case 2: Prior week has 100k within same 62h progress + 900k on Friday (after 62h); current week has 80k
# Same-progress comparison must compare 80k vs 100k (-20.0%), NOT 80k vs 1,000k!
both = sorted(
    [
        mk_ev(last_mon + timedelta(hours=20), 100_000),
        mk_ev(last_mon + timedelta(hours=110), 900_000),
        mk_ev(this_mon + timedelta(hours=20), 80_000),
    ],
    key=lambda x: x["ts"],
)
w_ok = core.compute_week_over_week(both, now=now_utc, tz=tz)
assert w_ok["comparable"] is True, w_ok
assert w_ok["delta_pct"] == -20.0, w_ok
assert "-20.0%" in w_ok["badge_text"], w_ok

# CSV formula injection check
assert core._safe_csv_cell("=CMD|' /C calc'!A0") == "'=CMD|' /C calc'!A0"
assert core._safe_csv_cell("@evil") == "'@evil"
print("CANDIDATE_B_TZ_OK")
"""
        self.assertIn("CANDIDATE_B_TZ_OK", _run_in_sandbox(code, {"AGY_USAGE_TZ": "+09:00"}))

    def test_f12_ps1_bom_and_bat_nobom(self) -> None:
        for ps_name in ("install.ps1", "uninstall.ps1"):
            raw = (ROOT_DIR / ps_name).read_bytes()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), f"{ps_name} must start with UTF-8 BOM")
            self.assertFalse(raw[3:].startswith(b"\xef\xbb\xbf"), f"{ps_name} must have EXACTLY ONE UTF-8 BOM")
            body = raw[3:].decode("utf-8")
            self.assertNotIn("\ufeff", body, f"{ps_name} body must not contain U+FEFF")
            self.assertTrue(body.startswith("$ErrorActionPreference"), f"{ps_name} must start with PowerShell code")
        bat = (ROOT_DIR / "Start-Windows.bat").read_bytes()
        self.assertFalse(bat.startswith(b"\xef\xbb\xbf"), "Start-Windows.bat must not start with UTF-8 BOM")
        self.assertNotIn("\ufeff", bat.decode("utf-8"))

    def test_r4_terminal_svg_buckets_left_of_reserved_zone(self) -> None:
        import unicodedata
        import xml.etree.ElementTree as ET

        svg_path = ROOT_DIR / "docs" / "assets" / "terminal-bar.svg"
        tree = ET.parse(svg_path)
        root = tree.getroot()
        ns = {"s": "http://www.w3.org/2000/svg"}

        reserved_rect = None
        for rect in root.findall("s:rect", ns):
            if rect.attrib.get("stroke-dasharray"):
                reserved_rect = rect
                break
        self.assertIsNotNone(reserved_rect, "Reserved zone rect not found in terminal-bar.svg")
        reserved_x = float(reserved_rect.attrib["x"])

        bucket_texts = []
        row1_model_count = 0
        row2_model_count = 0
        for txt in root.findall("s:text", ns):
            content = "".join(txt.itertext()).strip()
            y = float(txt.attrib.get("y", "0"))
            x = float(txt.attrib.get("x", "0"))
            fs = float(txt.attrib.get("font-size", "11"))
            if "Gemini 4 Carbon" in content:
                if y < 80:
                    row1_model_count += 1
                else:
                    row2_model_count += 1
            if any(k in content for k in ("Gemini5h", "Gemini周", "Claude5h", "Claude周")):
                # Conservative monospace px estimate: CJK/block = 1.05*fs, ASCII = 0.65*fs
                est_px = 0.0
                for ch in content:
                    if unicodedata.east_asian_width(ch) in ("W", "F") or ch in "█░":
                        est_px += fs * 1.05
                    else:
                        est_px += fs * 0.65
                bucket_texts.append((content, x, x + est_px))

        self.assertEqual(row1_model_count, 1, "Model name must appear once on native Row 1")
        self.assertEqual(row2_model_count, 0, "Model name must NOT repeat on Row 2")
        self.assertEqual(len(bucket_texts), 4, f"Expected 4 bucket text nodes: {bucket_texts}")
        for content, x, right_edge in bucket_texts:
            self.assertLess(
                right_edge,
                reserved_x - 16.0,
                f"Bucket {content!r} (x={x}, est_right={right_edge:.1f}) encroaches reserved zone x={reserved_x}",
            )

    def test_ui_color_themes_semantics(self) -> None:
        import importlib.machinery
        import importlib.util

        # Verify Windows tray widget theme palette & system mapping without opening GUI
        win_path = ROOT_DIR / "windows" / "tray_widget.pyw"
        loader = importlib.machinery.SourceFileLoader("tray_widget_mod", str(win_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        tw = importlib.util.module_from_spec(spec)
        loader.exec_module(tw)

        self.assertIn("tongtou", tw.THEMES)
        self.assertEqual(tw.THEMES["dark"]["gem"].lower(), "#38bdf8")
        self.assertEqual(tw.THEMES["dark"]["cld"].lower(), "#a78bfa")
        self.assertEqual(tw.THEMES["light"]["gem"].lower(), "#0e7490")
        self.assertEqual(tw.THEMES["light"]["cld"].lower(), "#6d28d9")
        self.assertNotEqual(tw.THEMES["light"]["gem"].lower(), "#db2777")
        self.assertEqual(tw.THEMES["tongtou"]["bg"].upper(), "#F5F0EB")
        self.assertEqual(tw.THEMES["tongtou"]["fg"].upper(), "#2C3E50")
        self.assertEqual(tw.THEMES["tongtou"]["border"].upper(), "#7BA7A7")
        self.assertEqual(tw.THEMES["tongtou"]["gem"].upper(), "#4D7C7C")
        self.assertEqual(tw.THEMES["tongtou"]["cld"].upper(), "#9A7B4F")
        # System preference must ONLY resolve to light or dark, never tongtou
        self.assertIn(tw._resolved_theme("system"), ("light", "dark"))
        self.assertEqual(tw._resolved_theme("tongtou"), "tongtou")
        # Numeric thresholds: <55 ok, >=55 warn, >=80 crit, expired gray (never sand-gold)
        tt = tw.THEMES["tongtou"]
        self.assertEqual(tw._val_color(20.0, False, tt), tt["ok"])
        self.assertEqual(tw._val_color(55.0, False, tt), tt["warn"])
        self.assertEqual(tw._val_color(80.0, False, tt), tt["crit"])
        self.assertEqual(tw._val_color(10.0, True, tt), tt["expired"])
        self.assertNotEqual(tw._val_color(55.0, False, tt).upper(), "#9A7B4F")

    def test_i18n_11_languages_parity_and_readmes(self) -> None:
        sys.path.insert(0, str(SRC_DIR))
        import i18n
        import statusline
        import web_ui

        expected_langs = ["zh-CN", "zh-TW", "en", "ja", "ko", "es", "pt-BR", "de", "fr", "ru", "vi"]
        self.assertEqual([code for code, _ in i18n.LANG_OPTIONS], expected_langs)
        base_keys = set(i18n.WEB_I18N["en"].keys())
        self.assertGreater(len(base_keys), 100)

        ph_re = re.compile(r"\{\d+\}")
        for lang in expected_langs:
            self.assertIn(lang, i18n.WEB_I18N)
            d = i18n.WEB_I18N[lang]
            self.assertEqual(set(d.keys()), base_keys, f"Key mismatch in {lang}")
            self.assertEqual(len(d["weekdays"]), 7, f"Weekdays length != 7 in {lang}")
            for k, val in d.items():
                if k == "weekdays":
                    continue
                self.assertTrue(isinstance(val, str) and len(val.strip()) > 0, f"Empty {lang}.{k}")
                self.assertEqual(
                    set(ph_re.findall(val)),
                    set(ph_re.findall(i18n.WEB_I18N["en"][k])),
                    f"Placeholder mismatch in {lang}.{k}",
                )

        # Every data-i18n* attribute in web_ui.DASHBOARD_HTML must exist in WEB_I18N
        html = web_ui.DASHBOARD_HTML
        for attr in ("data-i18n", "data-i18n-ph", "data-i18n-title"):
            for key in re.findall(rf'{attr}="([^"]+)"', html):
                self.assertIn(key, base_keys, f"HTML {attr}={key!r} missing from WEB_I18N")

        # Statusline zh-TW & en rendering and >=16 margin
        fut_5h = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
        fut_w = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
        payload = {
            "agent_state": "idle",
            "stack_with_default": True,
            "context_window": {"used_percentage": 25.0},
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.80, "reset_time": fut_5h},
                "gemini-weekly": {"remaining_fraction": 0.85, "reset_time": fut_w},
                "3p-5h": {"remaining_fraction": 0.70, "reset_time": fut_5h},
                "3p-weekly": {"remaining_fraction": 0.50, "reset_time": fut_w},
            },
        }
        for lg, expected_tok in (("en", "Used"), ("zh-TW", "Gemini週")):
            out_wide = statusline.render(dict(payload, lang=lg, terminal_width=140))
            clean_wide = re.sub(r"\x1b\[[0-9;]*m", "", out_wide)
            self.assertIn(expected_tok, clean_wide)
            self.assertLessEqual(statusline.display_width(out_wide), 140 - 16)
            out_narrow = statusline.render(dict(payload, lang=lg, terminal_width=52))
            self.assertLessEqual(statusline.display_width(out_narrow), 52 - 16)

        # Tri-lingual READMEs check
        for rname in ("README.md", "README_ZH-TW.md", "README_EN.md"):
            txt = (ROOT_DIR / rname).read_text(encoding="utf-8")
            main_part = txt.split("<details>")[0]
            self.assertNotIn("transcript.jsonl", main_part, f"Jargon leaked in {rname}")
            self.assertNotIn("statusLine", main_part, f"Jargon leaked in {rname}")
            self.assertIn("qiudai0627/agy-usage", txt, f"Repo link missing in {rname}")

        # Multi-window anti-rollback & server-reset guarantee checks:
        # (a) Older reset_time from an idle window must NOT overwrite newer reset_time
        old_q = {"gemini-weekly": {"remaining_fraction": 0.78, "reset_time": "2099-12-01T10:00:00Z"}}
        new_q = {"gemini-weekly": {"remaining_fraction": 0.99, "reset_time": "2099-12-03T10:00:00Z"}}
        merged = statusline._merge_freshest_quota(old_q, new_q)
        self.assertEqual(merged["gemini-weekly"]["remaining_fraction"], 0.99)
        self.assertEqual(merged["gemini-weekly"]["reset_time"], "2099-12-03T10:00:00Z")

        # (b) Natural expiry (old_dt <= now_dt) must accept sentinel 1970 100% reset immediately
        exp_prev = {"gemini-5h": {"remaining_fraction": 0.49, "reset_time": "2020-01-01T00:00:00Z"}}
        exp_cand = {"gemini-5h": {"remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"}}
        merged_exp = statusline._merge_freshest_quota(exp_cand, exp_prev)
        self.assertEqual(merged_exp["gemini-5h"]["remaining_fraction"], 1.0)

        # (c) Out-of-band early admin reset to 100% (sentinel 1970) on an inactive pool from an active window must win
        prev_active = {
            "gemini-weekly": {"remaining_fraction": 0.68, "reset_time": "2099-12-03T10:00:00Z"},
            "3p-weekly": {"remaining_fraction": 0.24, "reset_time": "2099-12-02T10:00:00Z"},
        }
        cand_admin_reset = {
            "gemini-weekly": {"remaining_fraction": 0.67, "reset_time": "2099-12-03T10:00:00Z"},
            "3p-weekly": {"remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"},
        }
        merged_adm = statusline._merge_freshest_quota(cand_admin_reset, prev_active)
        self.assertEqual(merged_adm["3p-weekly"]["remaining_fraction"], 1.0)

        # (d) Stale window with older cycle on gemini-weekly must NOT overwrite 3p-weekly with untouched 1970 1.0
        cand_stale_win = {
            "gemini-weekly": {"remaining_fraction": 0.85, "reset_time": "2099-12-01T10:00:00Z"},
            "3p-weekly": {"remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"},
        }
        merged_stale = statusline._merge_freshest_quota(cand_stale_win, prev_active)
        self.assertEqual(merged_stale["3p-weekly"]["remaining_fraction"], 0.24)

        # (e) Idle 100%-full 5h bucket (sentinel 1970-01-01 + reset_in_seconds=0) must render 0.0% Used, NOT expired/待刷新!
        idle_payload = dict(payload)
        idle_payload["quota"] = dict(payload["quota"], **{
            "3p-5h": {"remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z", "reset_in_seconds": 0}
        })
        out_idle = re.sub(r"\x1b\[[0-9;]*m", "", statusline.render(dict(idle_payload, lang="zh-CN", terminal_width=150)))
        self.assertIn("Claude5h 已用0.0%", out_idle)
        self.assertNotIn("待刷新", out_idle)
        out_idle_wide = re.sub(r"\x1b\[[0-9;]*m", "", statusline.render(dict(idle_payload, lang="zh-CN", terminal_width=176)))
        self.assertIn("Claude5h ░░░░ 已用0.0%", out_idle_wide)
        import core
        q_idle = core.analyze_quota_buckets({"quota": idle_payload["quota"], "captured_at": datetime.now(timezone.utc).isoformat()}, [], [], datetime.now(timezone.utc))
        c5_bkt = [b for b in q_idle["buckets"] if b["id"] == "3p-5h"][0]
        self.assertFalse(c5_bkt["reset_passed"])
        self.assertEqual(c5_bkt["used_pct"], 0.0)


class TestCrossWindowSyncAndResilience(unittest.TestCase):
    """Regression suite for cross-window quota monotonicity, lock resilience, and multi-client parity."""

    def test_multi_window_same_conv_monotonicity(self) -> None:
        code = r"""
import json
from datetime import datetime, timedelta, timezone
import core, statusline

now = datetime.now(timezone.utc)
fut_3p = (now + timedelta(days=5)).isoformat()
fut_gm = (now + timedelta(days=6)).isoformat()

# T1: Active window writes fresher lower remaining
statusline.persist_state({
    "conversation_id": "conv-active-1",
    "quota": {
        "3p-weekly": {"remaining_fraction": 0.125, "reset_time": fut_3p},
        "gemini-weekly": {"remaining_fraction": 0.40, "reset_time": fut_gm},
    },
})

# T2: Stale window first wake (different conv) -> must keep fresher values
p2 = {
    "conversation_id": "conv-stale-2",
    "quota": {
        "3p-weekly": {"remaining_fraction": 0.24, "reset_time": fut_3p},
        "gemini-weekly": {"remaining_fraction": 0.64, "reset_time": fut_gm},
    },
}
statusline.persist_state(p2)
assert abs(p2["quota"]["3p-weekly"]["remaining_fraction"] - 0.125) < 1e-6, p2
assert abs(p2["quota"]["gemini-weekly"]["remaining_fraction"] - 0.40) < 1e-6, p2

# T3: Stale window second trigger (working state, same conversation) -> MUST NOT roll back!
p3 = {
    "conversation_id": "conv-stale-2",
    "quota": {
        "3p-weekly": {"remaining_fraction": 0.24, "reset_time": fut_3p},
        "gemini-weekly": {"remaining_fraction": 0.64, "reset_time": fut_gm},
    },
}
statusline.persist_state(p3)
live = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
assert abs(live["quota"]["3p-weekly"]["remaining_fraction"] - 0.125) < 1e-6, live
assert abs(live["quota"]["gemini-weekly"]["remaining_fraction"] - 0.40) < 1e-6, live

# Same-cycle full 1.0 cache and tiny +0.001 drift must also be blocked (zero drift)
p_drift = {
    "conversation_id": "conv-stale-2",
    "quota": {
        "3p-weekly": {"remaining_fraction": 1.0, "reset_time": fut_3p},
        "gemini-weekly": {"remaining_fraction": 0.401, "reset_time": fut_gm},
    },
}
statusline.persist_state(p_drift)
live2 = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
assert abs(live2["quota"]["3p-weekly"]["remaining_fraction"] - 0.125) < 1e-6, live2
assert abs(live2["quota"]["gemini-weekly"]["remaining_fraction"] - 0.40) < 1e-6, live2

# T4: Genuine lower server refresh wins
p4 = {
    "conversation_id": "conv-stale-2",
    "quota": {
        "3p-weekly": {"remaining_fraction": 0.125, "reset_time": fut_3p},
        "gemini-weekly": {"remaining_fraction": 0.3333, "reset_time": fut_gm},
    },
}
statusline.persist_state(p4)
live3 = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
assert abs(live3["quota"]["gemini-weekly"]["remaining_fraction"] - 0.3333) < 1e-6, live3
print("MULTI_WIN_MONOTONE_OK")
"""
        self.assertIn("MULTI_WIN_MONOTONE_OK", _run_in_sandbox(code))

    def test_sentinel_fresh_progress_and_missing_reset(self) -> None:
        code = r"""
from datetime import datetime, timedelta, timezone
import statusline

now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
fut_a = (now + timedelta(days=2)).isoformat()
fut_b = (now + timedelta(days=3)).isoformat()
prev_q = {
    "3p-weekly": {"remaining_fraction": 0.40, "reset_time": fut_a},
    "gemini-weekly": {"remaining_fraction": 0.68, "reset_time": fut_b},
}

# 1. Counterexample: A=1970+1.0 while B is statically equal (no fresh progress) -> MUST BLOCK!
cand_static = {
    "3p-weekly": {"remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"},
    "gemini-weekly": {"remaining_fraction": 0.68, "reset_time": fut_b},
}
m1 = statusline._merge_freshest_quota(cand_static, prev_q, now_dt=now)
assert m1["3p-weekly"]["remaining_fraction"] == 0.40, m1

# 2. Missing or invalid reset_time MUST NOT act as 1970 sentinel even when B has fresh progress
cand_missing = {
    "3p-weekly": {"remaining_fraction": 1.0},
    "gemini-weekly": {"remaining_fraction": 0.67, "reset_time": fut_b},
}
m2 = statusline._merge_freshest_quota(cand_missing, prev_q, now_dt=now)
assert m2["3p-weekly"]["remaining_fraction"] == 0.40, m2

cand_invalid = {
    "3p-weekly": {"remaining_fraction": 1.0, "reset_time": "not-a-timestamp"},
    "gemini-weekly": {"remaining_fraction": 0.67, "reset_time": fut_b},
}
m3 = statusline._merge_freshest_quota(cand_invalid, prev_q, now_dt=now)
assert m3["3p-weekly"]["remaining_fraction"] == 0.40, m3

# 3. Genuine explicit 1970 sentinel WITH fresh progress on B -> accepted & tagged reset_event=True
cand_real = {
    "3p-weekly": {"remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"},
    "gemini-weekly": {"remaining_fraction": 0.67, "reset_time": fut_b},
}
m4 = statusline._merge_freshest_quota(cand_real, prev_q, now_dt=now)
assert m4["3p-weekly"]["remaining_fraction"] == 1.0 and m4["3p-weekly"].get("reset_event") is True, m4

# 4. Natural expiry must reject older already-expired snapshot from a dead window
exp_prev = {"gemini-5h": {"remaining_fraction": 0.30, "reset_time": (now - timedelta(minutes=2)).isoformat()}}
dead_cand = {"gemini-5h": {"remaining_fraction": 0.80, "reset_time": (now - timedelta(hours=3)).isoformat()}}
m5 = statusline._merge_freshest_quota(dead_cand, exp_prev, now_dt=now)
assert m5["gemini-5h"]["remaining_fraction"] == 0.30, m5

# 5. Same-cycle tolerance boundary: 120s is same-cycle (blocked), 121s is new cycle (accepted)
tol_prev = {"gemini-weekly": {"remaining_fraction": 0.40, "reset_time": fut_b}}
cand_120 = {"gemini-weekly": {"remaining_fraction": 0.80, "reset_time": (now + timedelta(days=3, seconds=120)).isoformat()}}
cand_121 = {"gemini-weekly": {"remaining_fraction": 0.80, "reset_time": (now + timedelta(days=3, seconds=121)).isoformat()}}
assert statusline._merge_freshest_quota(cand_120, tol_prev, now_dt=now)["gemini-weekly"]["remaining_fraction"] == 0.40
m_121 = statusline._merge_freshest_quota(cand_121, tol_prev, now_dt=now)
assert m_121["gemini-weekly"]["remaining_fraction"] == 0.80 and m_121["gemini-weekly"].get("reset_event") is True
print("SENTINEL_GUARD_OK")
"""
        self.assertIn("SENTINEL_GUARD_OK", _run_in_sandbox(code))

    def test_manual_calibration_protection_and_cross_year(self) -> None:
        code = r"""
import json
from datetime import datetime, timedelta, timezone
import core, statusline

now = datetime.now(timezone.utc)
fut = (now + timedelta(days=4)).isoformat()

# Seed disk with 0.20 remaining on 3p-weekly and 0.70 on gemini-weekly
statusline.persist_state({
    "conversation_id": "conv-a",
    "quota": {
        "3p-weekly": {"remaining_fraction": 0.20, "reset_time": fut},
        "gemini-weekly": {"remaining_fraction": 0.70, "reset_time": fut},
    },
})

# User manually raises 3p-weekly to 60% WITHOUT --reset -> must inherit valid reset_time and record baseline=0.20
res = core.save_manual_quota("3p-weekly", 60.0)
assert res["ok"] is True and res["reset_time"] == fut and res["snapshot_recorded"] is True, res
live = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
m_bkt = live["quota"]["3p-weekly"]
assert m_bkt["source"] == "manual" and abs(m_bkt["manual_baseline_rem"] - 0.20) < 1e-4, m_bkt

# Stale cache with old 0.20 MUST NOT overwrite manual 0.60!
p_stale = {
    "conversation_id": "conv-a",
    "quota": {
        "3p-weekly": {"remaining_fraction": 0.20, "reset_time": fut},
        "gemini-weekly": {"remaining_fraction": 0.68, "reset_time": fut},
    },
}
statusline.persist_state(p_stale)
live2 = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
assert abs(live2["quota"]["3p-weekly"]["remaining_fraction"] - 0.60) < 1e-4, live2
assert abs(live2["quota"]["gemini-weekly"]["remaining_fraction"] - 0.68) < 1e-4, live2

# Real drop strictly below min(manual=0.60, baseline=0.20) -> 0.19 takes over
p_below = {
    "conversation_id": "conv-a",
    "quota": {"3p-weekly": {"remaining_fraction": 0.19, "reset_time": fut}},
}
statusline.persist_state(p_below)
live3 = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
assert abs(live3["quota"]["3p-weekly"]["remaining_fraction"] - 0.19) < 1e-4, live3

# No-timer manual calibration on brand new bucket -> protected against higher/equal stale cache
res_nt = core.save_manual_quota("custom-weekly", 55.0)
assert res_nt["reset_time"] is None
live_nt = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
assert live_nt["quota"]["custom-weekly"].get("manual_no_timer") is True
m_nt = statusline._merge_freshest_quota(
    {"custom-weekly": {"remaining_fraction": 0.80, "reset_time": fut}},
    live_nt["quota"],
    now_dt=now,
)
assert abs(m_nt["custom-weekly"]["remaining_fraction"] - 0.55) < 1e-4, m_nt

# Cross-year %m-%d %H:%M rollover check: date 2 days ago should roll into next year
past_md = (datetime.now(core.get_local_tz()) - timedelta(days=2)).strftime("%m-%d %H:%M")
res_yr = core.save_manual_quota("year-roll-weekly", 75.0, reset_str=past_md)
dt_parsed = core.parse_iso_dt(res_yr["reset_time"])
assert dt_parsed is not None and dt_parsed > datetime.now(timezone.utc), res_yr

# Per-bucket manual_revision opens new segment ONLY for that bucket, not unrelated buckets
t1 = now - timedelta(hours=3)
t2 = now - timedelta(hours=2)
t3 = now - timedelta(hours=1)
snaps = [
    {"_dt": t1, "state_revision": 1, "quota": {"gemini-weekly": {"remaining_fraction": 0.90, "reset_time": fut}, "3p-weekly": {"remaining_fraction": 0.50, "reset_time": fut}}},
    {"_dt": t2, "state_revision": 2, "quota": {"gemini-weekly": {"remaining_fraction": 0.88, "reset_time": fut}, "3p-weekly": {"remaining_fraction": 0.60, "reset_time": fut, "source": "manual", "manual_revision": 1}}},
    {"_dt": t3, "state_revision": 3, "quota": {"gemini-weekly": {"remaining_fraction": 0.86, "reset_time": fut}, "3p-weekly": {"remaining_fraction": 0.58, "reset_time": fut, "source": "manual", "manual_revision": 1}}},
]
ana = core.analyze_quota_buckets({"captured_at": now.isoformat(), "quota": snaps[-1]["quota"]}, snaps, [], now)
by_id = {b["id"]: b for b in ana["buckets"]}
assert by_id["gemini-weekly"]["burn_method"] == "observed" and len(by_id["gemini-weekly"]["history"]) == 3, by_id["gemini-weekly"]
assert by_id["3p-weekly"]["burn_method"] == "observed" and len(by_id["3p-weekly"]["history"]) == 2, by_id["3p-weekly"]
print("MANUAL_CALIBRATION_OK")
"""
        self.assertIn("MANUAL_CALIBRATION_OK", _run_in_sandbox(code))

    def test_lock_timeout_partial_commit_and_ab_order(self) -> None:
        code = r"""
import json, os, subprocess, sys, threading, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import core, quota, statusline

cache_dir = Path(os.environ["AGY_USAGE_DATA_DIR"])
fut = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()

# Seed authoritative disk state + initial snapshot
statusline.persist_state({"quota": {"3p-weekly": {"remaining_fraction": 0.25, "reset_time": fut}}})
core.set_preferences({"notifications_enabled": True})
snap_before = core.SNAPSHOTS_FILE.read_bytes()
state_before = core.LIVE_STATE_FILE.read_bytes()

# Hold .state.lock across OS process -> persist_state must do zero live_state write, zero snapshot, zero notifications,
# AND replace payload["quota"] with last committed disk quota for consistent rendering!
ready = cache_dir / ".ready_lock_hold"
helper = (
    "import time, pathlib, core\n"
    f"with core.file_lock(core.LIVE_STATE_FILE.with_name('.state.lock'), timeout=5.0) as ok:\n"
    "    assert ok\n"
    f"    pathlib.Path({str(ready)!r}).write_text('1')\n"
    "    time.sleep(2.5)\n"
)
proc = subprocess.Popen([sys.executable, "-c", helper], env=dict(os.environ))
for _ in range(100):
    if ready.exists():
        break
    time.sleep(0.02)
assert ready.exists()
notified = []
orig_eval = statusline.evaluate_quota_notifications
statusline.evaluate_quota_notifications = lambda *a, **kw: notified.append(1)
try:
    cand_p = {"quota": {"3p-weekly": {"remaining_fraction": 0.90, "reset_time": fut}}}
    statusline.persist_state(cand_p)
    assert core.LIVE_STATE_FILE.read_bytes() == state_before
    assert core.SNAPSHOTS_FILE.read_bytes() == snap_before, "Lock timeout MUST NOT append snapshot!"
    assert not notified, "Lock timeout MUST NOT evaluate notifications!"
    assert abs(cand_p["quota"]["3p-weekly"]["remaining_fraction"] - 0.25) < 1e-6, cand_p
finally:
    statusline.evaluate_quota_notifications = orig_eval
    proc.terminate()
    proc.wait(timeout=3)

# Fault injection: snapshot failure after live_state commit MUST NOT roll back live_state
orig_rec_q = quota.record_quota_snapshot
orig_rec_sl = statusline.record_quota_snapshot
def boom(*a, **kw):
    raise OSError("injected disk full")
quota.record_quota_snapshot = boom
statusline.record_quota_snapshot = boom
try:
    r_man = quota.save_manual_quota("3p-weekly", 50.0)
    assert r_man["ok"] is True and r_man["snapshot_recorded"] is False
    st_after = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
    assert abs(st_after["quota"]["3p-weekly"]["remaining_fraction"] - 0.50) < 1e-4
    rev_man = st_after["state_revision"]

    statusline.persist_state({"quota": {"3p-weekly": {"remaining_fraction": 0.15, "reset_time": fut}}})
    st_after2 = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
    assert abs(st_after2["quota"]["3p-weekly"]["remaining_fraction"] - 0.15) < 1e-4
    assert st_after2["state_revision"] == rev_man + 1
finally:
    quota.record_quota_snapshot = orig_rec_q
    statusline.record_quota_snapshot = orig_rec_sl

# Concurrent A/B writers under unified .state.lock -> snapshots state_revision strictly non-decreasing
core.SNAPSHOTS_FILE.write_text("", encoding="utf-8")
errs = []
def writer(tid: int) -> None:
    try:
        for k in range(4):
            rf = round(max(0.01, 0.14 - (tid * 4 + k) * 0.005), 4)
            statusline.persist_state({"quota": {"3p-weekly": {"remaining_fraction": rf, "reset_time": fut}}})
    except Exception as exc:
        errs.append(exc)

ts = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
for t in ts: t.start()
for t in ts: t.join()
assert not errs, errs
revs = [json.loads(ln)["state_revision"] for ln in core.SNAPSHOTS_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
assert len(revs) >= 4 and revs == sorted(revs) and len(set(revs)) == len(revs), revs
print("LOCK_AND_COMMIT_ORDER_OK")
"""
        self.assertIn("LOCK_AND_COMMIT_ORDER_OK", _run_in_sandbox(code))

    def test_burn_rate_purification_and_trailing_zero_spike(self) -> None:
        code = r"""
from datetime import datetime, timedelta, timezone
import core

now = datetime.now(timezone.utc)
fut = (now + timedelta(days=5)).isoformat()

# 1. Trailing unverified 87.5% -> 0% stale spike (same reset_time, no reset_event) MUST NOT truncate!
snaps_trail = [
    {"_dt": now - timedelta(hours=3), "state_revision": 1, "quota": {"3p-weekly": {"remaining_fraction": 0.40, "reset_time": fut}}},
    {"_dt": now - timedelta(hours=2), "state_revision": 2, "quota": {"3p-weekly": {"remaining_fraction": 0.25, "reset_time": fut}}},
    {"_dt": now - timedelta(hours=1), "state_revision": 3, "quota": {"3p-weekly": {"remaining_fraction": 0.125, "reset_time": fut}}},
    {"_dt": now - timedelta(minutes=10), "state_revision": 4, "quota": {"3p-weekly": {"remaining_fraction": 1.0, "reset_time": fut}}},
]
live_875 = {"captured_at": now.isoformat(), "quota": {"3p-weekly": {"remaining_fraction": 0.125, "reset_time": fut}}}
res1 = core.analyze_quota_buckets(live_875, snaps_trail, [], now)
b1 = res1["buckets"][0]
assert b1["burn_method"] == "observed", b1
assert len(b1["history"]) == 3 and b1["history"][-1]["used_pct"] == 87.5, b1["history"]
assert abs(b1["burn_pct_per_hour"] - 13.75) < 0.05, b1

# 2. Mid-series rollback spikes isolated without truncating earlier history
snaps_mid = [
    {"_dt": now - timedelta(hours=4), "quota": {"3p-weekly": {"remaining_fraction": 0.80, "reset_time": fut}}},
    {"_dt": now - timedelta(hours=3), "quota": {"3p-weekly": {"remaining_fraction": 0.40, "reset_time": fut}}},
    {"_dt": now - timedelta(hours=2, minutes=30), "quota": {"3p-weekly": {"remaining_fraction": 0.64, "reset_time": fut}}},
    {"_dt": now - timedelta(hours=2), "quota": {"3p-weekly": {"remaining_fraction": 0.60, "reset_time": fut}}},
    {"_dt": now - timedelta(hours=1), "quota": {"3p-weekly": {"remaining_fraction": 0.34, "reset_time": fut}}},
]
res2 = core.analyze_quota_buckets({"captured_at": now.isoformat(), "quota": snaps_mid[-1]["quota"]}, snaps_mid, [], now)
b2 = res2["buckets"][0]
assert b2["burn_method"] == "observed" and len(b2["history"]) == 3, b2

# 3. Trusted reset_event=True opens a fresh segment cleanly
snaps_evt = [
    {"_dt": now - timedelta(hours=3), "quota": {"gemini-5h": {"remaining_fraction": 0.50, "reset_time": fut}}},
    {"_dt": now - timedelta(minutes=40), "quota": {"gemini-5h": {"remaining_fraction": 1.0, "reset_time": fut, "reset_event": True}}},
    {"_dt": now - timedelta(minutes=10), "quota": {"gemini-5h": {"remaining_fraction": 0.90, "reset_time": fut}}},
]
res3 = core.analyze_quota_buckets({"captured_at": now.isoformat(), "quota": snaps_evt[-1]["quota"]}, snaps_evt, [], now)
b3 = res3["buckets"][0]
assert b3["burn_method"] == "observed" and len(b3["history"]) == 2 and abs(b3["burn_pct_per_hour"] - 20.0) < 0.1, b3

# 4. Missing reset_time must NOT pull 14 days of cross-cycle history
snaps_old = [
    {"_dt": now - timedelta(days=5), "quota": {"no-timer-weekly": {"remaining_fraction": 0.90, "reset_time": (now - timedelta(days=3)).isoformat()}}},
    {"_dt": now - timedelta(hours=2), "quota": {"no-timer-weekly": {"remaining_fraction": 0.50}}},
]
res4 = core.analyze_quota_buckets({"captured_at": now.isoformat(), "quota": {"no-timer-weekly": {"remaining_fraction": 0.50}}}, snaps_old, [], now)
b4 = res4["buckets"][0]
assert b4["history"] == [] and b4["burn_method"] == "none", b4
print("BURN_PURIFICATION_OK")
"""
        self.assertIn("BURN_PURIFICATION_OK", _run_in_sandbox(code))

    def test_multi_client_parity_and_plugin_mirror(self) -> None:
        # 1. Statusline slot selection prefers gemini_pro over gemini_flash regardless of dict key order
        sys.path.insert(0, str(SRC_DIR))
        import statusline
        fut = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
        slots = statusline.extract_four_slots(
            {
                "quota": {
                    "gemini-flash-weekly": {"remaining_fraction": 0.95, "reset_time": fut},
                    "gemini-pro-weekly": {"remaining_fraction": 0.40, "reset_time": fut},
                }
            },
            lang="zh-CN",
        )
        gw = [s for s in slots if s["key"] == "gw"][0]
        self.assertAlmostEqual(gw["used_pct"], 60.0, places=1)

        # 2. Multi-client UI source contracts (charts.js remDisp, app.js seq/res.ok, Windows no [:4] clip)
        charts_js = (SRC_DIR / "web" / "charts.js").read_text(encoding="utf-8")
        self.assertIn("const remDisp = (rem > 0 && rem < 10) ? rem.toFixed(2) : rem.toFixed(1);", charts_js)

        app_js = (SRC_DIR / "web" / "app.js").read_text(encoding="utf-8")
        self.assertIn("let refreshSeq = 0;", app_js)
        self.assertIn("if (!res.ok) return;", app_js)

        swift_src = (ROOT_DIR / "macos" / "MenuBarApp.swift").read_text(encoding="utf-8")
        self.assertIn('tr("待刷", "待更", "Ref")', swift_src)
        self.assertIn("RunLoop.main.add(t, forMode: .common)", swift_src)
        self.assertIn("fetchSeq += 1", swift_src)
        self.assertIn("—", swift_src)

        win_src = (ROOT_DIR / "windows" / "tray_widget.pyw").read_text(encoding="utf-8")
        self.assertNotIn("buckets[:4]", win_src)
        self.assertIn('_wtr(lg, "待刷", "待更", "Ref")', win_src)
        self.assertIn("poll_state", win_src)

        # 3. Byte-exact mirror parity between src/ and plugins/agy-usage/scripts/
        plugin_scripts = ROOT_DIR / "plugins" / "agy-usage" / "scripts"
        for pfile in sorted(plugin_scripts.glob("*.py")):
            src_counterpart = SRC_DIR / pfile.name
            if src_counterpart.exists():
                self.assertEqual(
                    pfile.read_bytes(),
                    src_counterpart.read_bytes(),
                    f"Plugin mirror drift detected for {pfile.name}",
                )


    def test_rate_limit_free_update_check_and_cli_sync(self) -> None:
        """Verify 302 Location host allowlist, unified SemVer, Windows sync stop-before-spawn, and symlink paths."""
        import http.server
        import importlib.machinery
        import importlib.util
        import shutil
        import socketserver

        loader = importlib.machinery.SourceFileLoader("tray_widget_mod", str(ROOT_DIR / "windows" / "tray_widget.pyw"))
        spec = importlib.util.spec_from_loader("tray_widget_mod", loader)
        assert spec is not None
        tw = importlib.util.module_from_spec(spec)
        loader.exec_module(tw)

        # 1. Host allowlist & scheme checks on _extract_release_tag_from_url
        self.assertEqual(
            tw._extract_release_tag_from_url("https://github.com/qiudai0627/agy-usage/releases/tag/v1.5.10"),
            ("1.5.10", "https://github.com/qiudai0627/agy-usage/releases/tag/v1.5.10"),
        )
        self.assertEqual(
            tw._extract_release_tag_from_url("https://www.github.com/qiudai0627/agy-usage/releases/tag/v1.5.11"),
            ("1.5.11", "https://github.com/qiudai0627/agy-usage/releases/tag/v1.5.11"),
        )
        self.assertEqual(
            tw._extract_release_tag_from_url("/qiudai0627/agy-usage/releases/tag/v1.6.0?foo=1#bar"),
            ("1.6.0", "https://github.com/qiudai0627/agy-usage/releases/tag/v1.6.0"),
        )
        # Reject untrusted hosts, protocol-relative //, plain http on github.com, wrong repo paths, and non-semver tags
        self.assertIsNone(tw._extract_release_tag_from_url("https://evil.example/qiudai0627/agy-usage/releases/tag/v9.9.9"))
        self.assertIsNone(tw._extract_release_tag_from_url("//github.com/qiudai0627/agy-usage/releases/tag/v9.9.9"))
        self.assertIsNone(tw._extract_release_tag_from_url("http://github.com/qiudai0627/agy-usage/releases/tag/v9.9.9"))
        self.assertIsNone(tw._extract_release_tag_from_url("https://github.com/other/repo/releases/tag/v9.9.9"))
        self.assertIsNone(tw._extract_release_tag_from_url("https://github.com/qiudai0627/agy-usage/releases/tag/nightly"))

        # 2. Unified SemVer comparison rules
        self.assertTrue(tw._is_newer_version("1.5.10", "1.5.9"))
        self.assertFalse(tw._is_newer_version("1.5.0", "1.5"))
        self.assertFalse(tw._is_newer_version("1.5", "1.5.0"))
        self.assertFalse(tw._is_newer_version("1.5.5-beta.1", "1.5.5"))
        self.assertTrue(tw._is_newer_version("1.5.5", "1.5.5-beta.1"))
        self.assertFalse(tw._is_newer_version("nightly", "1.5.5"))

        # 3. Loopback HTTP server: 302 under 403 API limit, untrusted 302 fallback to 200 API, and 403 error
        mode: Dict[str, object] = {"redirect_loc": "/qiudai0627/agy-usage/releases/tag/v1.6.0", "api_status": 403, "api_tag": "v1.5.9"}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/releases/latest":
                    if mode["redirect_loc"]:
                        self.send_response(302)
                        self.send_header("Location", str(mode["redirect_loc"]))
                        self.end_headers()
                    else:
                        self.send_response(200)
                        self.end_headers()
                    return
                if self.path == "/api/latest":
                    st = int(mode["api_status"])  # type: ignore[arg-type]
                    self.send_response(st)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    if st == 200:
                        payload = json.dumps({"tag_name": mode["api_tag"], "html_url": "https://evil.example/phish"}).encode("utf-8")
                        self.wfile.write(payload)
                    else:
                        self.wfile.write(b'{"message":"API rate limit exceeded"}')
                    return
                self.send_response(404)
                self.end_headers()

        with socketserver.TCPServer(("127.0.0.1", 0), Handler) as httpd:
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                red_u = f"http://127.0.0.1:{port}/releases/latest"
                api_u = f"http://127.0.0.1:{port}/api/latest"

                ver, url = tw._resolve_latest_release("1.5.5", redirect_url=red_u, api_url=api_u, timeout=3.0)
                self.assertEqual(ver, "1.6.0")
                self.assertEqual(url, "https://github.com/qiudai0627/agy-usage/releases/tag/v1.6.0")

                # Spoofed Location host rejected -> falls back to 200 API AND ignores spoofed html_url in API JSON!
                mode["redirect_loc"] = "https://evil.example/qiudai0627/agy-usage/releases/tag/v9.9.9"
                mode["api_status"] = 200
                ver2, url2 = tw._resolve_latest_release("1.5.5", redirect_url=red_u, api_url=api_u, timeout=3.0)
                self.assertEqual(ver2, "1.5.9")
                self.assertEqual(url2, "https://github.com/qiudai0627/agy-usage/releases/tag/v1.5.9")

                mode["api_status"] = 403
                with self.assertRaises(RuntimeError) as ctx_err:
                    tw._resolve_latest_release("1.5.5", redirect_url=red_u, api_url=api_u, timeout=3.0)
                self.assertIn("403", str(ctx_err.exception))
            finally:
                httpd.shutdown()
                t.join(timeout=2.0)

        # 4. Verify cmd_sync Windows stop -> release -> spawn -> acquire contract, failure modes, and isolated settings
        sys.path.insert(0, str(SRC_DIR))
        import cli as cli_mod

        calls: list[object] = []
        probe_states = iter([True, False, True])

        def fake_run(cmd, **kw):
            calls.append(("run", cmd))
            return subprocess.CompletedProcess(cmd, 0)

        def fake_popen(cmd, **kw):
            calls.append(("popen", cmd, kw.get("env", {}).get("AGY_USAGE_PORT"), kw.get("creationflags")))
            return None

        ok = cli_mod._restart_windows_tray_widget(
            ROOT_DIR / "windows" / "tray_widget.pyw",
            19555,
            run_fn=fake_run,
            popen_fn=fake_popen,
            mutex_probe=lambda _p: next(probe_states),
            is_windows=True,
            release_timeout=0.3,
            acquire_timeout=0.3,
        )
        self.assertTrue(ok)
        self.assertEqual(calls[0][0], "run")
        self.assertIn("Stop-Process", calls[0][1][-1])
        self.assertEqual(calls[1][0], "popen")
        self.assertEqual(calls[1][2], "19555")
        self.assertEqual(calls[1][3], 0x208)

        # Case B: Old holder refuses to die (mutex stays True) -> MUST return False WITHOUT spawning!
        stuck_calls: list[object] = []
        ok_stuck = cli_mod._restart_windows_tray_widget(
            ROOT_DIR / "windows" / "tray_widget.pyw",
            19555,
            run_fn=lambda cmd, **kw: stuck_calls.append(("run", cmd)) or subprocess.CompletedProcess(cmd, 0),
            popen_fn=lambda cmd, **kw: stuck_calls.append(("popen", cmd)),
            mutex_probe=lambda _p: True,
            is_windows=True,
            release_timeout=0.15,
            acquire_timeout=0.15,
        )
        self.assertFalse(ok_stuck)
        self.assertEqual([c[0] for c in stuck_calls], ["run"])

        # Case C: Old holder released, but new process fails to acquire mutex -> MUST return False!
        ok_no_acq = cli_mod._restart_windows_tray_widget(
            ROOT_DIR / "windows" / "tray_widget.pyw",
            19555,
            run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0),
            popen_fn=lambda cmd, **kw: None,
            mutex_probe=lambda _p: False,
            is_windows=True,
            release_timeout=0.15,
            acquire_timeout=0.15,
        )
        self.assertFalse(ok_no_acq)

        # Fully isolated cmd_sync daemon-error propagation test (zero touch on real user ~/.gemini)
        orig_daemon = cli_mod.cmd_daemon
        orig_discover = cli_mod.discover_settings_file
        orig_install_sl = cli_mod.cmd_install_statusline
        with tempfile.TemporaryDirectory() as tmp_d:
            isolated_sf = Path(tmp_d) / "settings.json"
            cli_mod.discover_settings_file = lambda: isolated_sf
            cli_mod.cmd_install_statusline = lambda _ns: 0
            cli_mod.cmd_daemon = lambda _ns: 2
            try:
                rc_fail = cli_mod.cmd_sync(cli_mod.argparse.Namespace(port=18420))
                self.assertEqual(rc_fail, 2)
                self.assertFalse(isolated_sf.exists())
            finally:
                cli_mod.cmd_daemon = orig_daemon
                cli_mod.discover_settings_file = orig_discover
                cli_mod.cmd_install_statusline = orig_install_sl

        # 5. Verify both Homebrew opt_libexec symlink preservation AND ~/.local/bin symlink fallback
        if os.name != "nt":
            with tempfile.TemporaryDirectory() as tmp:
                cellar = Path(tmp) / "Cellar" / "1.5.5" / "libexec" / "src"
                shutil.copytree(SRC_DIR, cellar)
                opt_dir = Path(tmp) / "opt" / "agy-usage"
                opt_dir.parent.mkdir(parents=True)
                os.symlink(Path(tmp) / "Cellar" / "1.5.5", opt_dir)
                local_bin = Path(tmp) / "bin"
                local_bin.mkdir()
                os.symlink(cellar / "cli.py", local_bin / "agy-usage")

                agy_data1 = Path(tmp) / "agy_opt"
                agy_data1.mkdir()
                env1 = dict(os.environ, AGY_DATA_DIR=str(agy_data1), AGY_USAGE_DATA_DIR=str(Path(tmp) / "c1"))
                p1 = subprocess.run([sys.executable, str(opt_dir / "libexec" / "src" / "cli.py"), "install-statusline"], env=env1, capture_output=True, text=True, timeout=10)
                self.assertEqual(p1.returncode, 0, p1.stderr)
                cfg1 = json.loads((agy_data1 / "settings.json").read_text(encoding="utf-8"))
                self.assertIn("/opt/agy-usage/libexec/src/statusline.py", cfg1["statusLine"]["command"])

                agy_data2 = Path(tmp) / "agy_bin"
                agy_data2.mkdir()
                env2 = dict(os.environ, AGY_DATA_DIR=str(agy_data2), AGY_USAGE_DATA_DIR=str(Path(tmp) / "c2"))
                p2 = subprocess.run([sys.executable, str(local_bin / "agy-usage"), "install-statusline"], env=env2, capture_output=True, text=True, timeout=10)
                self.assertEqual(p2.returncode, 0, p2.stderr)
                cfg2 = json.loads((agy_data2 / "settings.json").read_text(encoding="utf-8"))
                self.assertTrue(Path(cfg2["statusLine"]["command"]).is_file(), cfg2)

        # 6. Verify macOS Swift source contract AND execute real Swift SemVer/host assertions when swift is available
        swift_src = (ROOT_DIR / "macos" / "MenuBarApp.swift").read_text(encoding="utf-8")
        self.assertIn("isCheckingUpdates", swift_src)
        self.assertIn("parseSemver", swift_src)
        self.assertIn('host == "github.com" || host == "www.github.com"', swift_src)
        if sys.platform == "darwin" and shutil.which("swift"):
            s_beg = swift_src.index("    private struct SemverKey: Comparable {")
            s_end = swift_src.index("    private func finishUpdateCheck() {", s_beg)
            extracted_swift = swift_src[s_beg:s_end].replace("private static func ", "func ").replace("private struct ", "struct ")
            harness = (
                "import Foundation\n"
                + extracted_swift
                + """
assert(isNewerVersion(candidate: "1.5.10", than: "1.5.9") == true)
assert(isNewerVersion(candidate: "1.5.0", than: "1.5") == false)
assert(isNewerVersion(candidate: "1.5", than: "1.5.0") == false)
assert(isNewerVersion(candidate: "1.5.5-beta.1", than: "1.5.5") == false)
assert(isNewerVersion(candidate: "1.5.5", than: "1.5.5-beta.1") == true)
assert(isNewerVersion(candidate: "nightly", than: "1.5.5") == false)
assert(extractReleaseTag(from: "https://evil.example/qiudai0627/agy-usage/releases/tag/v9.9.9") == nil)
assert(extractReleaseTag(from: "//github.com/qiudai0627/agy-usage/releases/tag/v9.9.9") == nil)
assert(extractReleaseTag(from: "http://github.com/qiudai0627/agy-usage/releases/tag/v9.9.9") == nil)
assert(extractReleaseTag(from: "https://www.github.com/qiudai0627/agy-usage/releases/tag/v1.5.5")?.tag == "1.5.5")
print("SWIFT_REAL_EXEC_OK")
"""
            )
            sp = subprocess.run(["swift", "-"], input=harness, capture_output=True, text=True, timeout=20)
            self.assertEqual(sp.returncode, 0, sp.stderr)
            self.assertIn("SWIFT_REAL_EXEC_OK", sp.stdout)

    def test_v16_implicit_idle_reconcile_antibounce_and_notify(self) -> None:
        code = r"""
import json
from datetime import datetime, timedelta, timezone
import core, statusline, notifications

# --- B1: Strict is_implicit_idle_full & inbound sanitization ---
assert core.is_implicit_idle_full({"remaining_fraction": 1}) is True
assert core.is_implicit_idle_full({"remaining_fraction": 1.0}) is True
assert core.is_implicit_idle_full({"remaining_fraction": 0.9999}) is False
assert core.is_implicit_idle_full({"remaining_fraction": 1.2}) is False
assert core.is_implicit_idle_full({"remaining_fraction": True}) is False
assert core.is_implicit_idle_full({"remaining_fraction": "1"}) is False
assert core.is_implicit_idle_full({"remaining_fraction": 1, "reset_time": ""}) is False
assert core.is_implicit_idle_full({"remaining_fraction": 1, "reset_time": None}) is False
assert core.is_implicit_idle_full({"remaining_fraction": 1, "reset_in_seconds": 0}) is False
assert core.is_implicit_idle_full({"remaining_fraction": 1, "reset_in_seconds": 10}) is False
assert core.is_implicit_idle_full({"remaining_fraction": 1, "disabled": True}) is False
assert core.is_implicit_idle_full({"remaining_fraction": 1, "remaining_percentage": 50}) is False

san = core.sanitize_raw_quota({
    "3p-weekly": {"remaining_fraction": 1.2, "reset_event": True, "source": "manual", "segment_revision": 99},
    "gemini-5h": {"remaining_fraction": 0.95, "reset_time": "2099-01-01T00:00:00Z", "reconciled_up": True, "idle_since": "bad"},
})
assert "remaining_fraction" not in san["3p-weekly"] and "source" not in san["3p-weekly"] and "reset_event" not in san["3p-weekly"]
assert san["gemini-5h"]["remaining_fraction"] == 0.95 and "reconciled_up" not in san["gemini-5h"] and "idle_since" not in san["gemini-5h"]

now = datetime(2026, 12, 19, 5, 39, 21, tzinfo=timezone.utc)
prev_real = {
    "3p-5h": {"remaining_fraction": 0.9862591, "reset_time": "2026-12-17T15:49:33Z", "reset_in_seconds": 10044},
    "3p-weekly": {"remaining_fraction": 0.3101293, "reset_time": "2026-12-17T21:20:30Z", "reset_in_seconds": 12775},
    "gemini-5h": {"remaining_fraction": 0.9951594, "reset_time": "2026-12-19T10:26:17Z", "reset_in_seconds": 17855},
    "gemini-weekly": {"remaining_fraction": 0.0048302333, "reset_time": "2026-12-19T22:54:51Z", "reset_in_seconds": 155350},
}

# B1 partial single-bucket on active prev MUST reject
m_partial_active = statusline._merge_freshest_quota({"3p-weekly": {"remaining_fraction": 1}}, prev_real, now_dt=now)
assert abs(m_partial_active["3p-weekly"]["remaining_fraction"] - 0.3101293) < 1e-6, m_partial_active

# B1 all-expired multi-bucket partial single-bucket MUST reject; full-coverage MUST accept
all_exp_now = datetime(2026, 12, 20, 5, 39, 21, tzinfo=timezone.utc)
m_all_exp_partial = statusline._merge_freshest_quota({"3p-weekly": {"remaining_fraction": 1}}, prev_real, now_dt=all_exp_now)
assert abs(m_all_exp_partial["3p-weekly"]["remaining_fraction"] - 0.3101293) < 1e-6, m_all_exp_partial
m_all_exp_full = statusline._merge_freshest_quota(
    {k: {"remaining_fraction": 1} for k in prev_real}, prev_real, now_dt=all_exp_now
)
assert m_all_exp_full["3p-weekly"]["remaining_fraction"] == 1.0 and "reset_time" not in m_all_exp_full["3p-weekly"]
assert m_all_exp_full["3p-weekly"].get("reset_event") is True and m_all_exp_full["3p-weekly"].get("idle_since")

# B1 single-bucket expired prev_q accepts implicit idle-full and stays idempotent on repeat
single_exp = {"3p-weekly": {"remaining_fraction": 0.31, "reset_time": "2026-12-17T21:20:30Z"}}
m_s1 = statusline._merge_freshest_quota({"3p-weekly": {"remaining_fraction": 1}}, single_exp, now_dt=now)
assert m_s1["3p-weekly"]["remaining_fraction"] == 1.0 and m_s1["3p-weekly"].get("reset_event") is True
idle_ts = m_s1["3p-weekly"]["idle_since"]
m_s1["3p-weekly"]["segment_revision"] = 42
m_s2 = statusline._merge_freshest_quota({"3p-weekly": {"remaining_fraction": 1}}, m_s1, now_dt=now + timedelta(seconds=30))
assert m_s2["3p-weekly"]["idle_since"] == idle_ts
assert m_s2["3p-weekly"].get("segment_revision") == 42 and not m_s2["3p-weekly"].get("reset_event")

# B1 expired manual accepts implicit idle-full and strips manual; future manual rejects
man_exp = {"3p-weekly": {"remaining_fraction": 0.4, "reset_time": "2026-12-17T21:20:30Z", "source": "manual", "manual_baseline_rem": 0.3}}
m_me = statusline._merge_freshest_quota({"3p-weekly": {"remaining_fraction": 1}}, man_exp, now_dt=now)
assert m_me["3p-weekly"]["remaining_fraction"] == 1.0 and m_me["3p-weekly"].get("source") != "manual"
man_fut = {
    "3p-weekly": {"remaining_fraction": 0.6, "reset_time": "2026-12-25T00:00:00Z", "source": "manual", "manual_baseline_rem": 0.2},
    "gemini-5h": {"remaining_fraction": 0.90, "reset_time": "2026-12-19T10:26:17Z"},
}
m_mf = statusline._merge_freshest_quota(
    {"3p-weekly": {"remaining_fraction": 1}, "gemini-5h": {"remaining_fraction": 0.85, "reset_time": "2026-12-19T10:26:17Z"}},
    man_fut,
    now_dt=now,
)
assert abs(m_mf["3p-weekly"]["remaining_fraction"] - 0.6) < 1e-6

# --- B2: Expired candidate within 120s of future old_dt MUST mark older_cycle & reject ---
b2_prev = {
    "gemini-5h": {"remaining_fraction": 0.50, "reset_time": (now + timedelta(seconds=60)).isoformat()},
    "3p-weekly": {"remaining_fraction": 0.40, "reset_time": (now + timedelta(days=2)).isoformat()},
}
b2_cand = {
    "gemini-5h": {"remaining_fraction": 0.30, "reset_time": (now - timedelta(seconds=1)).isoformat()},
    "3p-weekly": {"remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"},
}
m_b2 = statusline._merge_freshest_quota(b2_cand, b2_prev, now_dt=now)
assert m_b2["gemini-5h"]["remaining_fraction"] == 0.50, m_b2
assert m_b2["3p-weekly"]["remaining_fraction"] == 0.40, m_b2

# --- B3: Real captured frames + anti-bounce + reverse replay + dual-floor + interval replay ---
frame1 = {
    "3p-5h": {"remaining_fraction": 1},
    "3p-weekly": {"remaining_fraction": 1},
    "gemini-5h": {"remaining_fraction": 0.9921717, "reset_time": "2026-12-19T10:26:17Z", "reset_in_seconds": 17215},
    "gemini-weekly": {"remaining_fraction": 0.03106932, "reset_time": "2026-12-19T22:54:51Z", "reset_in_seconds": 62129},
}
m_f1 = statusline._merge_freshest_quota(frame1, prev_real, now_dt=now)
assert m_f1["3p-5h"]["remaining_fraction"] == 1.0 and "reset_time" not in m_f1["3p-5h"]
assert m_f1["3p-weekly"]["remaining_fraction"] == 1.0 and "reset_time" not in m_f1["3p-weekly"]
assert abs(m_f1["gemini-5h"]["remaining_fraction"] - 0.9921717) < 1e-6
assert abs(m_f1["gemini-weekly"]["remaining_fraction"] - 0.03106932) < 1e-6
assert m_f1["gemini-weekly"].get("reconciled_up") is True
assert abs(m_f1["gemini-weekly"].get("reconciled_from_rem") - 0.0048302333) < 1e-9
assert m_f1["gemini-weekly"].get("reset_event") is None

# Reverse replay of pre-reconciliation frame (G5 up, Gwk back to floor) -> MUST BLOCK BOTH!
rev_replay = {
    "gemini-5h": {"remaining_fraction": 0.9951594, "reset_time": "2026-12-19T10:26:17Z", "reset_in_seconds": 17210},
    "gemini-weekly": {"remaining_fraction": 0.0048302333, "reset_time": "2026-12-19T22:54:51Z", "reset_in_seconds": 62124},
}
m_rev = statusline._merge_freshest_quota(rev_replay, m_f1, now_dt=now + timedelta(seconds=5))
assert abs(m_rev["gemini-5h"]["remaining_fraction"] - 0.9921717) < 1e-6, m_rev
assert abs(m_rev["gemini-weekly"]["remaining_fraction"] - 0.03106932) < 1e-6, m_rev

# Stripped single-bucket interval replay (0.00654 > floor, no partner) -> MUST BLOCK!
m_strip = statusline._merge_freshest_quota(
    {"gemini-weekly": {"remaining_fraction": 0.00654, "reset_time": "2026-12-19T22:54:51Z"}},
    m_f1,
    now_dt=now + timedelta(seconds=6),
)
assert abs(m_strip["gemini-weekly"]["remaining_fraction"] - 0.03106932) < 1e-6, m_strip

# Stale window with G5 up + interval Gwk=0.00654 -> MUST BLOCK!
m_int_stale = statusline._merge_freshest_quota(
    {
        "gemini-5h": {"remaining_fraction": 0.9951594, "reset_time": "2026-12-19T10:26:17Z"},
        "gemini-weekly": {"remaining_fraction": 0.00654, "reset_time": "2026-12-19T22:54:51Z"},
    },
    m_f1,
    now_dt=now + timedelta(seconds=7),
)
assert abs(m_int_stale["gemini-weekly"]["remaining_fraction"] - 0.03106932) < 1e-6, m_int_stale

# Cross-pool drop alone MUST NOT authorize upward reconciliation on gemini-weekly
cross_prev = dict(prev_real)
cross_prev["3p-5h"] = {"remaining_fraction": 0.90, "reset_time": "2026-12-19T10:26:17Z"}
m_cross = statusline._merge_freshest_quota(
    {
        "3p-5h": {"remaining_fraction": 0.85, "reset_time": "2026-12-19T10:26:17Z"},
        "gemini-5h": {"remaining_fraction": 0.9951594, "reset_time": "2026-12-19T10:26:17Z"},
        "gemini-weekly": {"remaining_fraction": 0.03106932, "reset_time": "2026-12-19T22:54:51Z"},
    },
    cross_prev,
    now_dt=now,
)
assert abs(m_cross["gemini-weekly"]["remaining_fraction"] - 0.0048302333) < 1e-9, m_cross

# Multi-upward frame MUST reject all upward reconciliations
m_multi_up = statusline._merge_freshest_quota(
    {
        "gemini-5h": {"remaining_fraction": 0.996, "reset_time": "2026-12-19T10:26:17Z"},
        "gemini-weekly": {"remaining_fraction": 0.03106932, "reset_time": "2026-12-19T22:54:51Z"},
        "3p-5h": {"remaining_fraction": 0.80, "reset_time": "2026-12-19T10:26:17Z"},
    },
    cross_prev,
    now_dt=now,
)
assert abs(m_multi_up["gemini-weekly"]["remaining_fraction"] - 0.0048302333) < 1e-9, m_multi_up

# Frame 8 genuine consumption (G5 0.9921717 -> 0.98925024, Gwk 0.03106932 -> 0.030338934) -> accepted & keeps floor
frame8 = {
    "3p-5h": {"remaining_fraction": 1},
    "3p-weekly": {"remaining_fraction": 1},
    "gemini-5h": {"remaining_fraction": 0.98925024, "reset_time": "2026-12-19T10:26:17Z", "reset_in_seconds": 17203},
    "gemini-weekly": {"remaining_fraction": 0.030338934, "reset_time": "2026-12-19T22:54:51Z", "reset_in_seconds": 62117},
}
m_f8 = statusline._merge_freshest_quota(frame8, m_f1, now_dt=now + timedelta(seconds=12))
assert abs(m_f8["gemini-weekly"]["remaining_fraction"] - 0.030338934) < 1e-6
assert abs(m_f8["gemini-weekly"].get("reconciled_from_rem") - 0.0048302333) < 1e-9

# Genuine crossing below floor WITH same-pool witness -> accepted & clears floor
m_cross_floor = statusline._merge_freshest_quota(
    {
        "gemini-5h": {"remaining_fraction": 0.95, "reset_time": "2026-12-19T10:26:17Z"},
        "gemini-weekly": {"remaining_fraction": 0.0040, "reset_time": "2026-12-19T22:54:51Z"},
    },
    m_f8,
    now_dt=now + timedelta(minutes=10),
)
assert abs(m_cross_floor["gemini-weekly"]["remaining_fraction"] - 0.0040) < 1e-6
assert "reconciled_from_rem" not in m_cross_floor["gemini-weekly"]

# --- B4 + Q03: Snapshot failure on reconciled rev=2, rev=3 inherits segment_revision=2, empty quota={} ---
fut_5 = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
fut_w = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
statusline.persist_state({
    "quota": {
        "gemini-5h": {"remaining_fraction": 0.995, "reset_time": fut_5},
        "gemini-weekly": {"remaining_fraction": 0.00483, "reset_time": fut_w},
    }
})
# Empty quota={} MUST NOT wipe live_state
statusline.persist_state({"quota": {}})
live_after_empty = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
assert "gemini-weekly" in live_after_empty["quota"], live_after_empty

# Simulate rev=2 reconciliation where snapshot write fails, then rev=3 normal drop
orig_rec = statusline.record_quota_snapshot
def _fail_once(*args, **kwargs):
    raise OSError("disk full")
statusline.record_quota_snapshot = _fail_once
statusline.persist_state({
    "quota": {
        "gemini-5h": {"remaining_fraction": 0.992, "reset_time": fut_5},
        "gemini-weekly": {"remaining_fraction": 0.03107, "reset_time": fut_w},
    }
})
statusline.record_quota_snapshot = orig_rec
statusline.persist_state({
    "quota": {
        "gemini-5h": {"remaining_fraction": 0.989, "reset_time": fut_5},
        "gemini-weekly": {"remaining_fraction": 0.03034, "reset_time": fut_w},
    }
})
live_b4 = json.loads(core.LIVE_STATE_FILE.read_text(encoding="utf-8"))
assert live_b4["quota"]["gemini-weekly"]["segment_kind"] == "reconciled"
assert live_b4["quota"]["gemini-weekly"]["segment_revision"] is not None
snaps_b4 = core.load_quota_snapshots()
q_b4 = core.analyze_quota_buckets(live_b4, snaps_b4, [], datetime.now(timezone.utc))
gw_b4 = [b for b in q_b4["buckets"] if b["id"] == "gemini-weekly"][0]
assert abs(gw_b4["used_pct"] - 96.97) < 0.05, gw_b4
assert all(pt["used_pct"] < 98.0 for pt in gw_b4["history"]), gw_b4["history"]
assert gw_b4["burn_method"] == "none", gw_b4

# --- B5: Notifications idle: namespace + reconciled peak preservation + ±120s jitter ---
t0 = datetime(2026, 12, 19, 6, 0, 0, tzinfo=timezone.utc)
reset_iso = "2026-12-20T06:00:00+00:00"
reset_jitter = "2026-12-20T06:01:30+00:00"  # +90s within ±120s
core.set_preferences(notifications_enabled=False)
# Seed high usage 90% on gemini-weekly
notifications.evaluate_quota_notifications({
    "has_live_quota": True, "source": "statusline", "stale_seconds": 5,
    "buckets": [{"id": "gemini-weekly", "label": "Gemini · 每周限额", "used_pct": 90.0, "remaining_pct": 10.0, "reset_passed": False, "reset_time": reset_iso, "cycle_key": reset_iso, "disabled": False}],
}, now=t0, dispatch=False)
# Reconciled drop 90% -> 10% in same cycle + subsequent heartbeat + ±90s jitter: ZERO false recovery!
for step_i, ck in enumerate((reset_iso, reset_iso, reset_jitter)):
    r = notifications.evaluate_quota_notifications({
        "has_live_quota": True, "source": "statusline", "stale_seconds": 5,
        "buckets": [{"id": "gemini-weekly", "label": "Gemini · 每周限额", "used_pct": 10.0, "remaining_pct": 90.0, "reset_passed": False, "reset_time": ck, "cycle_key": ck, "segment_kind": "reconciled", "segment_revision": 2, "disabled": False}],
    }, now=t0 + timedelta(minutes=step_i + 1), dispatch=False)
    assert not any(e["kind"] == "recovery" for e in r["triggered"]), r
# Subsequent genuine transition to idle:<reset+1s> MUST fire recovery ONCE because max_used_pct (90%) was preserved!
idle_key = "idle:2026-12-20T06:00:01+00:00"
r_idle1 = notifications.evaluate_quota_notifications({
    "has_live_quota": True, "source": "statusline", "stale_seconds": 5,
    "buckets": [{"id": "gemini-weekly", "label": "Gemini · 每周限额", "used_pct": 0.0, "remaining_pct": 100.0, "reset_passed": False, "reset_time": None, "idle_since": "2026-12-20T06:00:01+00:00", "cycle_key": idle_key, "disabled": False}],
}, now=t0 + timedelta(days=1), dispatch=False)
assert any(e["kind"] == "recovery" for e in r_idle1["triggered"]), r_idle1
# Duplicate same idle:<ts> MUST deduplicate (no second recovery)
r_idle2 = notifications.evaluate_quota_notifications({
    "has_live_quota": True, "source": "statusline", "stale_seconds": 5,
    "buckets": [{"id": "gemini-weekly", "label": "Gemini · 每周限额", "used_pct": 0.0, "remaining_pct": 100.0, "reset_passed": False, "reset_time": None, "idle_since": "2026-12-20T06:00:01+00:00", "cycle_key": idle_key, "disabled": False}],
}, now=t0 + timedelta(days=1, minutes=5), dispatch=False)
assert not any(e["kind"] == "recovery" for e in r_idle2["triggered"]), r_idle2

print("V16_QUOTA_FIX_ALL_OK")
"""
        self.assertIn("V16_QUOTA_FIX_ALL_OK", _run_in_sandbox(code))
        app_js = (ROOT_DIR / "src" / "web" / "app.js").read_text(encoding="utf-8")
        self.assertLess(app_js.index("const data = await res.json();"), app_js.index("if (etag && !isStale) lastEtagByWin[win] = etag;"))

if __name__ == "__main__":
    unittest.main(verbosity=2)
