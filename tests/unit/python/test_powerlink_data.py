"""PowerLink data messages for BeoLab 5 (lib/powerlink_data.py)."""

import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "services"))

from lib.powerlink_data import PowerLinkData, source_frame, volume_frame  # noqa: E402


def wait_for(predicate, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.005)
    return False


class Fast(PowerLinkData):
    GAP = 0.03
    WAKE_INTERVAL = KEEPALIVE = 60.0


def test_frames_match_bo_software():
    assert bytes(volume_frame(40)).hex() == "fa30d065807828"
    assert bytes(volume_frame(90)).hex() == "fa30d06580dc5a"
    assert bytes(volume_frame(40, muted=True)).hex() == "fa30d0659000ff"
    assert bytes(source_frame(True)).hex() == "fa38f090400001"
    assert bytes(source_frame(False)).hex() == "fa38f090400201"


def test_volume_is_clamped():
    assert volume_frame(200) == volume_frame(90)
    assert volume_frame(-5) == volume_frame(0)


def test_power_on_sends_source_then_volume():
    sent = []
    p = Fast(sent.append)
    p.power_on(30)
    assert wait_for(lambda: len(sent) >= 2)
    assert sent[:2] == [source_frame(True), volume_frame(30)]


def test_nothing_is_sent_while_off():
    sent = []
    p = Fast(sent.append)
    p.set_volume(50)
    p.set_muted(True)
    p.power_off()
    time.sleep(0.1)
    assert sent == []


def test_fast_changes_are_spaced_and_end_on_the_latest():
    sent = []
    p = Fast(lambda f: sent.append((time.monotonic(), f)))
    p.power_on(10)
    assert wait_for(lambda: len(sent) >= 2)
    for v in range(11, 41):
        p.set_volume(v)
    assert wait_for(lambda: sent[-1][1] == volume_frame(40))
    time.sleep(0.15)
    assert len(sent) < 8
    assert sent[-1][1] == volume_frame(40)
    gaps = [b[0] - a[0] for a, b in zip(sent, sent[1:])]
    assert min(gaps) >= Fast.GAP * 0.9


def test_mute_and_unmute():
    sent = []
    p = Fast(sent.append)
    p.power_on(20)
    assert wait_for(lambda: len(sent) >= 2)
    p.set_muted(True)
    assert wait_for(lambda: sent[-1] == volume_frame(0, muted=True))
    p.set_muted(False)
    assert wait_for(lambda: sent[-1] == volume_frame(20))


def test_power_off_ends_muted_with_no_source():
    sent = []
    p = Fast(sent.append)
    p.power_on(20)
    assert wait_for(lambda: len(sent) >= 2)
    p.power_off()
    time.sleep(0.1)
    assert sent[-2:] == [volume_frame(0, muted=True), source_frame(False)]


def test_state_is_repeated_while_speakers_wake():
    class Waking(Fast):
        WAKE_INTERVAL = 0.05

    sent = []
    p = Waking(sent.append)
    p.power_on(20)
    assert wait_for(lambda: sent.count(source_frame(True)) >= 3)
    p.power_off()


def test_send_failure_is_retried():
    sent, fail = [], threading.Event()
    fail.set()

    def send(f):
        if fail.is_set():
            raise RuntimeError("PC2 device not connected")
        sent.append(f)

    p = Fast(send)
    p.power_on(20)
    time.sleep(0.1)
    fail.clear()
    assert wait_for(lambda: volume_frame(20) in sent)
    assert sent[0] == source_frame(True)


def test_input_chooses_the_source():
    assert bytes(source_frame(True, "spdif")).hex() == "fa38f090400001"
    assert bytes(source_frame(True, "powerlink")).hex() == "fa38f008400001"


def test_switching_input_while_playing():
    sent = []
    p = Fast(sent.append)
    p.power_on(20)
    assert wait_for(lambda: len(sent) >= 2)
    del sent[:]
    p.set_input("powerlink")
    assert wait_for(lambda: len(sent) >= 3)
    assert sent[:3] == [source_frame(False, "powerlink"), source_frame(True, "powerlink"),
                        volume_frame(20)]
    p.set_input("powerlink")     # no change, nothing sent
    time.sleep(0.15)
    assert len(sent) == 3


def test_input_chosen_while_off_is_used_at_power_on():
    sent = []
    p = Fast(sent.append)
    p.set_input("powerlink")
    time.sleep(0.1)
    assert sent == []
    p.power_on(20)
    assert wait_for(lambda: source_frame(True, "powerlink") in sent)
    assert source_frame(True, "spdif") not in sent


def test_bad_input_is_rejected():
    p = Fast(lambda f: None)
    with pytest.raises(ValueError):
        p.set_input("hdmi")
    assert Fast(lambda f: None, "hdmi").speaker_input == "spdif"
