"""Tests for install/modules/logind-power-keys.sh.

A BeoRemote One sends KEY_POWER, and systemd-logind powers the Pi off on it
unless told otherwise. The script writes a logind drop-in that ignores the
system keys; these tests pin what it writes and that it only restarts logind
when the file actually changed.

`systemctl` is shadowed by a stub on PATH that records its arguments and
reports logind as active.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "install" / "modules" / "logind-power-keys.sh"


def _run(tmp_path: Path) -> tuple[subprocess.CompletedProcess, Path, list[str]]:
    dropin_dir = tmp_path / "logind.conf.d"
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    calls = tmp_path / "calls.log"
    stub = stub_dir / "systemctl"
    stub.write_text(f'#!/bin/bash\necho "systemctl $*" >> "{calls}"\nexit 0\n')
    stub.chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}:{env['PATH']}"
    env["LOGIND_DROPIN_DIR"] = str(dropin_dir)

    proc = subprocess.run(
        ["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30
    )
    recorded = calls.read_text().splitlines() if calls.exists() else []
    calls.unlink(missing_ok=True)
    return proc, dropin_dir / "beosound5c.conf", recorded


def test_writes_dropin_that_ignores_power_keys(tmp_path):
    proc, dropin, calls = _run(tmp_path)

    assert proc.returncode == 0, proc.stderr
    text = dropin.read_text()
    assert "[Login]" in text
    for key in ("HandlePowerKey", "HandleSuspendKey", "HandleHibernateKey", "HandleRebootKey"):
        assert f"{key}=ignore" in text
    assert any("restart systemd-logind" in c for c in calls)


def test_second_run_is_a_noop(tmp_path):
    _run(tmp_path)
    proc, dropin, calls = _run(tmp_path)

    assert proc.returncode == 0, proc.stderr
    assert dropin.exists()
    assert calls == [], "logind must not be restarted when nothing changed"


def test_rewrites_a_changed_dropin(tmp_path):
    _, dropin, _ = _run(tmp_path)
    dropin.write_text("[Login]\nHandlePowerKey=poweroff\n")

    proc, dropin, calls = _run(tmp_path)

    assert proc.returncode == 0, proc.stderr
    assert "HandlePowerKey=ignore" in dropin.read_text()
    assert any("restart systemd-logind" in c for c in calls)


@pytest.mark.parametrize("caller", ["install/install.sh", "install/post-update.sh"])
def test_runs_on_install_and_update_paths(caller):
    """New installs, git-pull updates and OTA updates all apply the drop-in."""
    assert "logind-power-keys.sh" in (REPO_ROOT / caller).read_text()
