"""
PowerLink data messages for BeoLab 5.

A BeoLab 5 takes its volume, and the source to listen to, from data messages
on PowerLink pin 6.  Without them its PowerLink audio was silent even though
the speaker was switched on.  The PC2 sends one for each USB command 0xFA.

Worked out from how the BeoMaster 5 drives the same board (PC2 firmware V0236);
see docs/powerlink-data.md.
"""

import logging
import threading
import time

logger = logging.getLogger("beo-masterlink.powerlink-data")

# The source number picks the speakers' input: CD plays S/PDIF (falling back to
# PowerLink if there is no signal), every other source tried plays the analog
# PowerLink audio.  B&O's SPEAKER TYPE "BEOLAB 5" setting always says CD.
INPUT_SOURCES = {"spdif": 0x12, "powerlink": 0x01}   # CD, RADIO
DEFAULT_INPUT = "spdif"
VOL_LIMIT = 90


def volume_frame(volume, muted=False):
    if muted:
        return [0xFA, 0x30, 0xD0, 0x65, 0x90, 0x00, 0xFF]
    volume = max(0, min(VOL_LIMIT, int(volume)))
    return [0xFA, 0x30, 0xD0, 0x65, 0x80, 0x28 + 2 * volume, volume]


def source_frame(active, speaker_input=DEFAULT_INPUT):
    return [0xFA, 0x38, 0xF0, INPUT_SOURCES[speaker_input] << 3, 0x40, 0x00 if active else 0x02, 0x01]


class PowerLinkData:
    """Sends the current state to the speakers from a background thread.

    The PC2 has a single message buffer and takes about 0.3 s to send it, so
    messages are spaced by GAP (B&O uses 340 ms) and only the latest volume is
    sent.  State is repeated while the speakers wake up, then occasionally.
    """

    GAP = 0.36
    WAKE_PERIOD = 15.0
    WAKE_INTERVAL = 2.0
    KEEPALIVE = 10.0

    def __init__(self, send, speaker_input=DEFAULT_INPUT):
        if speaker_input not in INPUT_SOURCES:
            logger.warning("Unknown speaker_input %r, using %s", speaker_input, DEFAULT_INPUT)
            speaker_input = DEFAULT_INPUT
        self._send = send
        self._input = speaker_input
        self._input_changed = False
        self._cond = threading.Condition()
        self._tx = threading.Lock()   # one message at a time, spaced by GAP
        self._last_tx = float("-inf")
        self._thread = None
        self._on = False
        self._volume = 0
        self._muted = False
        self._dirty = False
        self._source_due = False
        self._on_since = 0.0

    def power_on(self, volume):
        with self._cond:
            self._on, self._muted, self._volume = True, False, volume
            self._dirty = self._source_due = True
            self._on_since = time.monotonic()
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True)
                self._thread.start()
            self._cond.notify()

    @property
    def speaker_input(self):
        return self._input

    def set_input(self, speaker_input):
        """Choose "spdif" or "powerlink".  Raises ValueError for anything else."""
        if speaker_input not in INPUT_SOURCES:
            raise ValueError(f"input must be one of {sorted(INPUT_SOURCES)}")
        with self._cond:
            if speaker_input != self._input:
                self._input = speaker_input
                self._input_changed = self._dirty = self._source_due = True
                self._cond.notify()

    def set_volume(self, volume):
        with self._cond:
            if volume != self._volume:
                self._volume, self._dirty = volume, True
                self._cond.notify()

    def set_muted(self, muted):
        with self._cond:
            if muted != self._muted:
                self._muted, self._dirty = muted, True
                self._cond.notify()

    def power_off(self):
        """Mute and say "no source".  Blocks for up to about a second."""
        with self._cond:
            if not self._on:
                return
            self._on = False
            self._cond.notify()
        self._transmit(volume_frame(0, muted=True), final=True)
        self._transmit(source_frame(False, self._input), final=True)
        # Let the last message finish before the speakers lose power.
        time.sleep(self.GAP)

    def _transmit(self, frame, final=False):
        """Send a frame, or the result of calling it once it's our turn."""
        with self._tx:
            wait = self._last_tx + self.GAP - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            if not final and not self._on:
                return   # powered off while waiting
            self._send(frame() if callable(frame) else frame)
            self._last_tx = time.monotonic()

    def _current_volume_frame(self):
        # Called after the spacing wait, so a fast wheel turn sends the newest
        # value.  Clearing the flag here means it isn't sent twice.
        with self._cond:
            self._dirty = False
            return volume_frame(self._volume, self._muted)

    def _interval(self):
        awake = time.monotonic() - self._on_since > self.WAKE_PERIOD
        return self.KEEPALIVE if awake else self.WAKE_INTERVAL

    def _run(self):
        while True:
            with self._cond:
                while not self._on:
                    self._cond.wait()
                if not self._dirty:
                    self._cond.wait(self._interval())
                    if not self._on:
                        continue
                    if not self._dirty:
                        self._source_due = True   # periodic refresh
                source, self._source_due = self._source_due, False
                changed, self._input_changed = self._input_changed, False
                self._dirty = False
            try:
                if changed:
                    # Say "no source" first, as in the test that proved switching.
                    self._transmit(lambda: source_frame(False, self._input))
                if source:
                    self._transmit(lambda: source_frame(True, self._input))
                self._transmit(self._current_volume_frame)
            except Exception as e:
                # PC2 unplugged or reconnecting; the refresh will retry.
                logger.warning("PowerLink data not sent: %s", e)
                time.sleep(1.0)
                with self._cond:
                    self._dirty = self._source_due = True
