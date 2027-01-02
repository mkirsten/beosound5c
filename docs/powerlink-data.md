# PowerLink data messages for BeoLab 5

BeoLab 5 takes its volume and source from data messages on PowerLink pin 6 (data) and pin 7
(data ground). Speaker power (`EA`) and the PC2's analog volume (`E3`, `EB`) alone left the
speakers switched on but silent.

The PC2 sends a message for each USB command `FA`, followed by 6 bytes:

```
Volume   FA 30 D0 65 80 <0x28 + 2*vol> <vol>     vol = 0..90
Mute     FA 30 D0 65 90 00 FF
Source   FA 38 F0 <source * 8> 40 <flags> <track>
```

Flags are `00` while a source is active and `02` when none is. This project sends `01` as the
track; its meaning isn't known. A message takes about 0.3 s to send, so they are spaced by
360 ms (the BeoMaster 5 waits 340 ms).

## The source picks the input

Tested on one pair of BeoLab 5 with both inputs carrying the same music. The PC2's balance was
set fully to one side, which affects only the analog audio, so one speaker playing meant
PowerLink and both meant S/PDIF.

| Source | Plays |
|---|---|
| CD (`0x12`) | S/PDIF, or PowerLink audio if there is no S/PDIF signal |
| RADIO (`0x01`), A.AUX (`0x03`), A.MEM (`0x11`), N.RADIO (`0x13`), N.MUSIC (`0x14`), none (`0x00`) | Analog PowerLink |

CD is what the BeoMaster 5 always reports when SETTINGS > SOUND > SPEAKER TYPE is BEOLAB 5.
`volume.speaker_input` chooses between CD (`spdif`) and RADIO (`powerlink`).

## Notes

- Verified with a BeoMaster 5 ML-PL board (a PC2, firmware 2.36). Other PC2 versions and
  other speakers that use PowerLink data are untested.
- The PC2's input switch only reacts to `E5 01` (local) and `E5 04` (Masterlink). Other values
  leave it alone, so `E5 00` does not restore local.
- The volume the PC2 reports is the value it was given, not a reading from the volume chip.
- While on, `powerlink_data.py` repeats the messages for 15 s as the speakers wake and then
  every 10 s. The BeoMaster 5 sends on changes only; the repeats are a precaution.
