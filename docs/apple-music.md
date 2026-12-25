# Apple Music

Apple Music streams are DRM-protected, so a player can only play them if it
has a client Apple licenses. Two of the players do:

| Player | How | Plays |
| --- | --- | --- |
| Sonos | ShareLink: the speaker's own Apple Music service is handed a link | songs and playlists in the Apple Music catalogue |
| Local | MusicKit, Apple's web player, in a Chromium on the Pi | the catalogue, and songs that are only in your library |
| BlueSound, HEOS, WiiM, Mozart, ASE | — | nothing; they take stream URLs, and Apple Music has none to give |

Browsing works on all of them: playlists, tracks and artwork come from the
Apple Music API, which needs no DRM. Only playback depends on the player.

The rest of this page is about the local player.

## How it fits together

```
beo-source-apple-music ──play(uri=music.apple.com/…)──▶ beo-player-local
                                                              │ WebSocket
                                                              ▼
                              musickit_host.html in headless Chromium
                                                              │
                                             audio ──▶ PipeWire ──▶ beo_tone_sink ──▶ DAC
```

On Linux there is no Apple Music app. What exists is Apple's web player,
MusicKit JS, which decrypts with Widevine everywhere except Safari, and
Chromium supports Widevine. So the local player keeps a third backend next to
mpv and go-librespot (`services/lib/musickit.py`): a headless Chromium of its
own, loading one page that takes commands over a WebSocket and reports back
what is playing.

It is a separate browser, not a hidden page in the UI's kiosk, because the UI
can be open in several browsers at once (the kiosk, a Cast mirror, a laptop)
and each of them would start playing. A UI reload would also cut the music.

Audio leaves that browser the same way mpv's and go-librespot's does, so it
gets tone control, the visualizer and the normal PowerLink/MasterLink output
with nothing extra to wire up.

## Requirements

* `player.type: "local"`.
* An Apple Music subscription, connected on the Apple Music setup page as for
  any other player.
* `libwidevinecdm0`, the Widevine CDM. Chromium is already there for the UI.

`sudo install/install.sh` installs it (`install/modules/apple-music.sh`). A
device installed before this existed gets it with either of:

```bash
sudo install/install.sh system
# or just the package:
sudo apt install libwidevinecdm0
sudo systemctl restart beo-player-local beo-source-apple-music
```

Restart the source as well as the player: it asks the player what it can play
once, at start-up.

`libwidevinecdm0` comes from Raspberry Pi OS's package sources. On plain
Debian it does not exist, and Apple Music then stays browse-only on a local
player. The player's log says so:

```
Apple Music playback off: the Widevine CDM is not installed (apt install libwidevinecdm0)
```

## What plays

A picked track plays as a queue of its playlist starting at that track, so
next and previous work and playback carries on to the end of the list.
Title, artist, artwork and the position counter reach the PLAYING view the
same way they do for Spotify, and a music video is looked up for each track
like for any other source.

**Songs that are only in your library.** Uploads, matched tracks and anything
Apple has since removed from the catalogue have a library ID (`i.…`) and no
catalogue link. Sonos cannot be handed those, so on Sonos the source skips
them and starts at the next song that has a link. MusicKit is signed in as
you, and the library is yours, so the local player plays them. It announces
that as the `apple_music_library` capability and the source then queues them.
In a collection that is mostly your own files this is a large share of it.

## The browser's life

It is started by the first Apple Music track and closed again ten minutes
after the music stops. While it runs it costs 300 to 400 MB (measured on a
Pi 5), so it is not kept around for nothing. The price is about three seconds
before the first track after a break. A paused track keeps the browser, so
resume picks up where it left off.

Switching to another source stops Apple Music rather than pausing it, so that
the browser can be closed once it has been idle.

**Restarting the UI stops Apple Music.** `services/ui.sh` clears the way for
the kiosk with `pkill -f chromium`, and that matches this browser too. The
backend notices, starts a new one within a few seconds and is ready for the
next track, but the track that was playing is gone.

## Signing in

There is no login page. The host page is given the developer token and the
Music User Token that the setup page already stored, over an endpoint that
only answers the Pi itself, and writes them where MusicKit keeps a signed-in
session: two `localStorage` entries under the developer token's team ID, the
user token and the account's storefront.

Both are needed. Setting only the token (`music.musicUserToken = …`) looks
like it works, `isAuthorized` turns true, and then nothing outside the US
catalogue plays: MusicKit assumes the `us` storefront for a session it did not
sign in itself, and refuses to queue across storefronts.

When the account is reconnected or the developer token is renewed, the next
play notices that the stored credentials differ from the ones the page loaded
with and reloads it.

## Traps

* **Widevine is installed and Chromium still says it has none.** Chromium does
  not look in `/opt/WidevineCdm` by itself. It reads a hint file from the
  profile, `WidevineCdm/latest-component-updated-widevine-cdm`, containing
  `{"Path": "/opt/WidevineCdm"}`. The backend writes it into a fresh profile
  on every start.
* **That looks like "headless Chromium cannot do DRM", and it is not.** With
  the hint file Widevine loads in headless mode and plays; without it, it is
  missing in a windowed browser as well. No virtual display is needed.
* **`CONTENT_EQUIVALENT` from `setQueue` is not about the content.** It is
  thrown by MusicKit's storefront check, before any request is made, when the
  account's storefront and the configured one differ. See *Signing in*.
* **MusicKit is loaded from Apple's CDN** each time the browser starts, so the
  first track needs internet, and Apple can change it. The host page reports
  what it found (`authorized`, `widevine`, `storefront`) and the player logs
  it, so a change shows up as a named failure rather than as silence.

## When it does not play

```bash
journalctl -u beo-player-local | grep -iE 'musickit|apple music'
curl -s localhost:8766/player/status        # musickit_unavailable, musickit_ready
curl -s localhost:8766/player/capabilities  # apple_music, apple_music_library
```

A start that cannot work (packages missing, login not accepted, Widevine not
loaded) is refused before anything else is touched, so whatever was playing
keeps playing.
