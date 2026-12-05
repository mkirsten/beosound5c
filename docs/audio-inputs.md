# Audio inputs (record player, line-in, ...)

Plays anything PipeWire lists as an input (a USB sound card, onboard line-in, a
capture card) as a source with its own menu entry. Off unless configured.

> **Not tested on a Raspberry Pi.** Developed on an Ubuntu PC only. The Pi's
> systemd unit (`beo-source-inputs.service`) and its installer entries are
> included but have never been run.

Needs `player.type` `local` or `none`: the sound goes to this device's own
output. Uses `pw-loopback`, `pw-record`, `pw-dump` and `pw-cli` (package
`pipewire-bin`). Without `pw-record --raw`, there is no silence detection.

## Setup

1. Plug the device in and find its name, e.g. `alsa_input.usb-Burr-Brown_...`:

   ```
   pw-dump | grep -E '"node.name": "alsa_input'
   ```

2. In `/etc/beosound5c/config.json`, add the input and a menu entry whose value
   is the input's id:

   ```json
   "menu": {
     "RECORD PLAYER": "phono"
   },
   "audio_inputs": {
     "phono": {
       "name": "Record player",
       "device": "USB_Audio_CODEC",
       "icon": "vinyl-record"
     }
   }
   ```

3. Restart the services. Add as many inputs as you like the same way.

| Setting | Default | Meaning |
|---|---|---|
| `device` | required | Part of the input's PipeWire name or description |
| `name` | the id | Name on the display |
| `icon` | `waveform` | [Phosphor](https://phosphoricons.com) icon |
| `gain_db` | 0 | Level adjustment, -40 to 20. Boosting can clip |
| `silence_db` | -55 | Average level at or below this is silence |
| `silence_minutes` | 10 | Stop after this much silence; 0 = never |
| `max_minutes` | 120 | Stop this long after the last button or wheel use; 0 = never |

Ids are lowercase letters, digits and `_`, and can't be the id of another
source. To start an input from a remote button, use the menu's object form:
`"RECORD PLAYER": {"id": "phono", "source": "cd"}`. See [remotes.md](remotes.md).

The settings page doesn't edit inputs, but keeps their menu entries when saving.

## How it behaves

- GO plays and pauses. Starting an input stops the source that was playing, and
  the other way round.
- If the device is unplugged, the input leaves the menu until it is back. It
  never falls back to another input such as a microphone.
- **Standby:** while there is sound, auto-standby is held off. After
  `silence_minutes` the input stops, and the normal auto-standby
  (`auto_standby.timeout`, 30 minutes by default, checked every 10) turns the
  speakers off. With `auto_standby.timeout` 0 they stay on.
- A needle left in the run-out groove may be too loud to count as silence; raise
  `silence_db`, or rely on `max_minutes`. To see the level while playing:
  `curl -s localhost:8783/phono/status`.
- A turntable needs a phono preamp, in the turntable, the sound card or between.
