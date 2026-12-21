"""PC2 volume: absolute 0xEB levels for BeoLab 5 on known firmware, steps
otherwise."""
import pytest

masterlink = pytest.importorskip("masterlink")   # needs pyusb

FW_236 = [0x60, 0x05, 0x49, 0x02, 0x36, 0x01, 0x04, 0x61]   # as sent by the board


@pytest.fixture
def pc2(monkeypatch):
    monkeypatch.setattr(masterlink.time, "sleep", lambda _s: None)
    monkeypatch.setattr(masterlink, "VOL_MAX", 70)
    dev = masterlink.PC2Device()
    dev._pl_data = None
    dev.sent = []
    dev.send_message = lambda m: dev.sent.append(list(m))
    dev.mixer_state["volume"] = dev.mixer_state["volume_confirmed"] = 30
    return dev


@pytest.fixture
def known(pc2, monkeypatch):
    monkeypatch.setattr(masterlink, "SPEAKER_TYPE", "beolab5")
    pc2._process_usb_frame(FW_236)
    return pc2


def test_small_rise_is_one_message(known):
    known.set_volume(33)
    assert known.sent == [[0xEB, 33]]


def test_large_drop_is_one_message(known):
    known.set_volume(2)
    assert known.sent == [[0xEB, 2]]


def test_large_rise_is_split(known):
    known.set_volume(42)
    assert known.sent == [[0xEB, 35], [0xEB, 40], [0xEB, 42]]
    assert known.mixer_state["volume_confirmed"] == 42


def test_exact_multiple_does_not_repeat_the_target(known):
    known.set_volume(40)
    assert known.sent == [[0xEB, 35], [0xEB, 40]]


@pytest.mark.parametrize("asked,limit,sent", [(-5, 70, 0), (200, 70, 70), (200, 120, 90)])
def test_level_is_limited(known, monkeypatch, asked, limit, sent):
    monkeypatch.setattr(masterlink, "VOL_MAX", limit)
    known.set_volume(asked)
    assert known.sent[-1] == [0xEB, sent]
    # 0x80 and above are step commands, never levels.
    assert all(m[1] <= 90 for m in known.sent)


def test_muted_change_waits_for_unmute(known):
    known.speaker_mute(True)
    known.set_volume(40)
    known.set_volume(20)
    assert known.sent == [[0xEA, 0x80]]
    known.speaker_mute(False)
    assert known.sent == [[0xEA, 0x80], [0xEA, 0x81], [0xEB, 20]]
    known.sent.clear()
    known.speaker_mute(True)
    known.speaker_mute(False)
    assert known.sent == [[0xEA, 0x80], [0xEA, 0x81]]


def test_power_on_drops_a_volume_chosen_while_off(known):
    known.speaker_power(False)
    known.set_volume(60)
    known.audio_on(25)
    known.sent.clear()
    known.speaker_mute(True)
    known.speaker_mute(False)
    assert known.sent == [[0xEA, 0x80], [0xEA, 0x81]]


@pytest.mark.parametrize("frame", [None, [0x60, 0x05, 0x49, 0x02, 0x35, 0x01, 0x04, 0x61]])
def test_unknown_firmware_is_stepped(pc2, frame):
    if frame:
        pc2._process_usb_frame(frame)
    pc2.set_volume(32)
    pc2.set_volume(32)
    pc2.set_volume(31)
    assert pc2.sent == [[0xEB, 0x80], [0xEB, 0x80], [0xEB, 0x81]]


@pytest.mark.parametrize("speaker_type", ["", "beolab18"])
def test_known_firmware_is_stepped_without_beolab5(pc2, monkeypatch, speaker_type):
    monkeypatch.setattr(masterlink, "SPEAKER_TYPE", speaker_type)
    pc2._process_usb_frame(FW_236)
    pc2.set_volume(32)
    pc2.set_volume(31)
    assert pc2.sent == [[0xEB, 0x80], [0xEB, 0x80], [0xEB, 0x81]]
