"""Pairing a BeoRemote One from SYSTEM > Remotes > Pair New Remote.

The UI sends `start_bt_pairing`; beo-input scans for a BEORC that is
advertising right now and isn't paired yet, then pairs, trusts and connects
it, broadcasting `bt_pairing` progress to every UI client.

See start_bt_pairing() and _run_bt_pairing() in services/input.py.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "services"))

# `hid` is a native USB-HID binding that only exists on the device.
sys.modules.setdefault("hid", type(sys)("hid"))

import input as beo_input  # noqa: E402  (services/input.py)


ADVERTISING = """Device AA:BB:CC:00:00:01 (public)
\tName: BEORC
\tPaired: no
\tConnected: no
\tRSSI: 0xffffffc4 (-60)
"""
CACHED = """Device AA:BB:CC:00:00:01 (public)
\tName: BEORC
\tPaired: no
\tConnected: no
"""
PAIRED = """Device AA:BB:CC:00:00:01 (public)
\tName: BEORC
\tPaired: yes
\tConnected: yes
\tRSSI: 0xffffffc4 (-60)
"""
MAC = "AA:BB:CC:00:00:01"


def test_parse_bt_devices():
    text = "Device AA:BB:CC:00:00:01 BEORC\nDevice AA:BB:CC:DD:EE:FF My Phone\ngarbage\n"
    assert beo_input.parse_bt_devices(text) == {
        "AA:BB:CC:00:00:01": "BEORC",
        "AA:BB:CC:DD:EE:FF": "My Phone",
    }


def test_advertising_unpaired_remote_is_pairable():
    assert beo_input.is_pairable_remote("BEORC", ADVERTISING)


def test_stale_cache_entry_is_not_pairable():
    # No RSSI = not heard during this scan, e.g. not in pairing mode.
    assert not beo_input.is_pairable_remote("BEORC", CACHED)


def test_already_paired_remote_is_not_pairable():
    assert not beo_input.is_pairable_remote("BEORC", PAIRED)


def test_other_devices_are_not_pairable():
    assert not beo_input.is_pairable_remote("My Phone", ADVERTISING)


def _run(found_mac, info_after_pair):
    """Run the pairing flow with bluetoothctl mocked; return (calls, messages)."""
    calls = []

    async def fake_btctl(*args, timeout=5.0):
        calls.append(args)
        return info_after_pair if args[0] == "info" else ""

    sent = []

    async def fake_broadcast(msg):
        sent.append(json.loads(msg))

    async def fake_pair(mac, timeout=25.0):
        calls.append(("pair", mac))
        return ""

    with patch.object(beo_input, "_bluetoothctl", side_effect=fake_btctl), \
         patch.object(beo_input, "_bt_pair_with_agent", side_effect=fake_pair), \
         patch.object(beo_input, "_find_pairable_remote", AsyncMock(return_value=found_mac)), \
         patch.object(beo_input, "broadcast", side_effect=fake_broadcast):
        asyncio.run(beo_input._run_bt_pairing())
    return calls, sent


def test_pairs_trusts_and_connects_found_remote():
    calls, sent = _run(MAC, PAIRED)
    verbs = [c[2] if c[0] == "--timeout" else c[0] for c in calls]
    assert verbs == ["power", "pair", "info", "trust", "connect"]
    assert all(MAC in c for c in calls[1:])
    assert sent[-1]["status"] == "completed"
    assert all(m["type"] == "bt_pairing" for m in sent)


def test_reports_error_when_no_remote_found():
    calls, sent = _run(None, PAIRED)
    assert not any("pair" in c for c in calls)
    assert sent[-1]["status"] == "error"


def test_reports_error_when_pairing_fails():
    calls, sent = _run(MAC, CACHED)
    assert not any("trust" in c for c in calls)
    assert sent[-1]["status"] == "error"


def test_second_request_while_running_does_not_start_another():
    async def go():
        gate = asyncio.Event()

        async def slow():
            await gate.wait()

        with patch.object(beo_input, "_run_bt_pairing", side_effect=slow) as run:
            first = await beo_input.start_bt_pairing()
            second = await beo_input.start_bt_pairing()
            gate.set()
            await beo_input._bt_pairing_task
            return first, second, run.call_count

    first, second, n = asyncio.run(go())
    assert first["status"] == "started"
    assert second["status"] == "progress"
    assert n == 1


# A stand-in bluetoothctl: registers its agent only when not given a command
# (like the real one), asks "(yes/no)" while pairing, and logs what it got.
FAKE_BLUETOOTHCTL = r"""#!/usr/bin/env python3
import os, sys
log = open(os.environ["FAKE_BTCTL_LOG"], "a")
log.write("ARGS " + " ".join(sys.argv[1:]) + "\n")
oneshot = [a for a in sys.argv[1:] if not a.startswith("-") and a != "NoInputNoOutput"]
if oneshot:
    print("No agent available")  # what BlueZ logs: nothing to confirm with
    sys.exit(1)
# The real one reads stdin before its agent is up; anything sent that early
# runs agentless.
import select, time
time.sleep(0.3)
if select.select([sys.stdin], [], [], 0)[0]:
    log.write("EARLY\n"); log.flush()
print("Agent registered", flush=True)
for line in sys.stdin:
    cmd = line.strip()
    log.write("CMD " + cmd + "\n"); log.flush()
    if cmd.startswith("pair "):
        sys.stdout.write("Attempting to pair with %s\n[agent] Accept pairing (yes/no): " % cmd[5:])
        sys.stdout.flush()
        answer = sys.stdin.readline().strip()
        log.write("ANSWER " + answer + "\n"); log.flush()
        print("Pairing successful" if answer == "yes"
              else "Failed to pair: org.bluez.Error.AuthenticationRejected", flush=True)
    elif cmd == "quit":
        break
"""


def test_pairing_runs_with_an_agent_and_accepts_the_prompt(tmp_path, monkeypatch):
    """Issue #28: the remote asks to confirm pairing; one-shot
    `bluetoothctl pair` has no agent to say yes, so BlueZ refused it."""
    fake = tmp_path / "bluetoothctl"
    fake.write_text(FAKE_BLUETOOTHCTL)
    fake.chmod(0o755)
    log = tmp_path / "log"
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_BTCTL_LOG", str(log))

    out = asyncio.run(beo_input._bt_pair_with_agent(MAC, timeout=10))

    assert "Pairing successful" in out
    lines = log.read_text().splitlines()
    assert lines[0] == "ARGS --agent NoInputNoOutput"
    assert "EARLY" not in lines
    assert f"CMD pair {MAC}" in lines
    assert "ANSWER yes" in lines
