#!/usr/bin/env python3
import asyncio, threading, json, time, sys
import hid, websockets
import subprocess
import tempfile
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
import os
import re
import unicodedata
import logging
import aiohttp
from aiohttp import web, ClientSession
from lib import line_in_picture
from lib.background_tasks import BackgroundTaskSet
from lib.transport import Transport
from lib.config import cfg
from lib.correlation import install_logging
from lib.endpoints import (
    ROUTER_BROADCAST,
    ROUTER_EVENT,
    ROUTER_OUTPUT_OFF,
    ROUTER_PAUSE_LOCAL,
    ROUTER_TOUCH,
    ROUTER_RESYNC,
)
from lib.loop_monitor import LoopMonitor
from lib.watchdog import watchdog_loop
from lib.beacon import send_beacon

logger = install_logging('beo-input')

# Module-level background task set — exceptions in fire-and-forget tasks
# go to the journal instead of disappearing.
_background_tasks = BackgroundTaskSet(logger, label="input")

VID, PID = 0x0cd4, 0x1112
BTN_MAP = {0x20:'left', 0x10:'right', 0x40:'go', 0x80:'power'}
clients = set()
dev = None  # HID device handle, set by scan_loop when connected

# Unified transport for HA communication (webhook, MQTT, or both)
transport = Transport()

# Base path for BeoSound 5c installation (from env, or derive from script location)
BS5C_BASE_PATH = os.getenv('BS5C_BASE_PATH', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROUTER_BROADCAST_URL = ROUTER_BROADCAST

# ——— Update management ———

GITHUB_RELEASES_URL = 'https://api.github.com/repos/mkirsten/beosound5c/releases/latest'
_update_cache: dict = {'data': None, 'fetched_at': 0.0}
_UPDATE_CACHE_TTL = 3600  # seconds
_update_in_progress = False
_update_step = 'idle'  # 'downloading' | 'extracting' | 'installing' | 'restarting'
_UPDATE_EXCLUDES = [
    'device_id',
    'web/json/config.json',
    'web/json/spotify_playlists.json',
    'web/json/digit_playlists.json',
    'web/json/apple_music_playlists.json',
    'web/json/apple_music_digit_playlists.json',
    'web/json/tidal_playlists.json',
    'web/json/tidal_digit_playlists.json',
    'web/json/plex_playlists.json',
    'web/json/plex_digit_playlists.json',
    'web/json/jellyfin_playlists.json',
    'web/json/jellyfin_digit_playlists.json',
    'web/assets/cd-cache',
    'services/sources/spotify/spotify_tokens.json',
    'services/sources/apple_music/apple_music_tokens.json',
    'services/sources/tidal/tidal_tokens.json',
    'services/sources/plex/plex_tokens.json',
    'services/sources/jellyfin/jellyfin_tokens.json',
    'services/sources/radio/radio_last_station.json',
    'services/sources/radio/radio_favourites.json',
]

# Shared HTTP client session (created lazily in async context)
_http_session = None

async def get_http_session():
    global _http_session
    if _http_session is None or _http_session.closed:
        _http_session = ClientSession()
    return _http_session

# ——— track current "byte1" state (LED/backlight bits) ———
state_byte1 = 0x00
last_power_press_time = 0  # For debouncing power button
POWER_DEBOUNCE_TIME = 0.5  # Seconds to ignore repeated power button presses
power_button_state = 0  # 0 = released, 1 = pressed
power_button_pressed_at = 0.0  # wall time of the current press (long-press detection)
# Hold the power button this long to send ALL-STANDBY (local standby +
# ML broadcast so link speakers in other rooms power down too).
POWER_LONGPRESS_ALL_STANDBY = 5.0

# Any physical input on a dark screen wakes the BS5c, exactly like a short
# power press: backlight on, click, and a touch on the router so the
# auto-standby idle clock restarts. The waking input itself is swallowed —
# a wheel turn on a black screen should light it up, not scroll a menu or
# change a volume you can't see. The laser needs a real movement: the sensor
# jitters by ±1 position at rest, which must never wake the screen at night.
LASER_WAKE_DELTA = 3      # positions (arc is 3..123)
_laser_ref_off = None     # laser position first seen with the screen off

def is_backlight_on():
    """Check backlight state from the hardware state byte."""
    return (state_byte1 & 0x40) != 0

def bs5_send(data: bytes):
    """Low-level HID write."""
    if dev is None:
        return
    try:
        dev.write(data)
    except Exception as e:
        logger.error("HID write failed: %s", e)

def bs5_send_cmd(byte1, byte2=0x00):
    """Build & send HID report."""
    bs5_send(bytes([byte1, byte2]))

def do_click():
    """Send click bit on top of current state."""
    global state_byte1
    bs5_send_cmd(state_byte1 | 0x01)

def set_led(mode: str):
    """mode in {'on','off','blink'}"""
    global state_byte1
    state_byte1 &= ~(0x80 | 0x10)       # clear LED bits
    if mode == 'on':
        state_byte1 |= 0x80
    elif mode == 'blink':
        state_byte1 |= 0x10
    bs5_send_cmd(state_byte1)

# Single worker so on/off xrandr calls can't reorder; running them off
# the caller's thread keeps a slow HDMI mode-set (up to the 2s timeout)
# from freezing the event loop that serves the hardware-event WebSocket.
_xrandr_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="xrandr")

def _run_xrandr(on: bool):
    """Control screen using xrandr (Linux only, skip on Mac)."""
    try:
        env = os.environ.copy()
        env["DISPLAY"] = ":0"
        subprocess.run(
            ["xrandr", "--output", "HDMI-1"] +
            (["--mode", "1024x768", "--rate", "60"] if on else ["--off"]),
            env=env,
            stderr=subprocess.PIPE,
            stdout=subprocess.PIPE,
            check=False,
            timeout=2
        )
    except FileNotFoundError:
        # xrandr not available (e.g., on macOS) - skip screen control
        pass
    except Exception as e:
        logger.warning("xrandr failed: %s", e)

# True while a camera overlay is up that switched on a dark screen. Closing
# the overlay (from HA or on the device) then puts the screen back to sleep
# instead of leaving it on until auto-standby. Cleared by any other screen
# change (see set_backlight).
_camera_woke_screen = False


def set_backlight(on: bool):
    """Turn backlight bit on/off."""
    global state_byte1, _camera_woke_screen

    # Anything else setting the screen (power button, wheel wake, HA's
    # screen_on/off/wake, ...) means it is no longer the camera overlay's to
    # restore. show_camera re-arms the flag after its own wake.
    _camera_woke_screen = False

    if on:
        state_byte1 |= 0x40
    else:
        state_byte1 &= ~0x40
    bs5_send_cmd(state_byte1)

    _xrandr_pool.submit(_run_xrandr, on)

def toggle_backlight():
    """Toggle backlight state."""
    current = is_backlight_on()
    new_state = not current
    logger.info("Toggling backlight from %s to %s", current, new_state)
    set_backlight(new_state)

def get_service_logs(service: str, lines: int = 100) -> list:
    """Fetch logs for a systemd service using journalctl."""
    try:
        result = subprocess.run(
            ['journalctl', '-u', service, '-n', str(lines), '--no-pager', '-o', 'short'],
            capture_output=True, text=True, timeout=5
        )
        return result.stdout.strip().split('\n') if result.stdout else []
    except Exception as e:
        return [f'Error fetching logs: {e}']

def get_system_info() -> dict:
    """Get system information including uptime, temp, memory, and service status."""
    info = {}
    try:
        # Uptime
        result = subprocess.run(['uptime', '-p'], capture_output=True, text=True, timeout=2)
        info['uptime'] = result.stdout.strip().replace('up ', '') if result.stdout else '--'

        # CPU Temperature
        try:
            with open('/sys/class/thermal/thermal_zone0/temp', 'r') as f:
                temp = int(f.read().strip()) / 1000
                info['cpu_temp'] = f'{temp:.1f}C'
        except Exception:
            info['cpu_temp'] = '--'

        # Memory usage
        result = subprocess.run(['free', '-h'], capture_output=True, text=True, timeout=2)
        if result.stdout:
            lines = result.stdout.strip().split('\n')
            if len(lines) >= 2:
                parts = lines[1].split()
                if len(parts) >= 3:
                    info['memory'] = f'{parts[2]} / {parts[1]}'

        # IP Address
        try:
            result = subprocess.run(['hostname', '-I'], capture_output=True, text=True, timeout=2)
            if result.stdout:
                info['ip_address'] = result.stdout.strip().split()[0]
        except Exception:
            info['ip_address'] = '--'

        # Hostname
        try:
            result = subprocess.run(['hostname'], capture_output=True, text=True, timeout=2)
            info['hostname'] = result.stdout.strip() if result.stdout else '--'
        except Exception:
            info['hostname'] = '--'

        # Backlight status
        info['backlight'] = 'On' if is_backlight_on() else 'Off'

        # Version: prefer VERSION file (written by OTA + deploy.sh) over
        # `git describe`. The .git dir, if present from a clone install,
        # is not touched by OTA, so git describe goes stale after update.
        info['git_tag'] = '--'
        try:
            with open(os.path.join(BS5C_BASE_PATH, 'VERSION')) as f:
                v = f.read().strip()
                if v:
                    info['git_tag'] = v
        except Exception:
            pass
        if info['git_tag'] == '--':
            try:
                result = subprocess.run(
                    ['git', 'describe', '--tags', '--always'],
                    capture_output=True, text=True, timeout=2,
                    cwd=BS5C_BASE_PATH
                )
                if result.stdout and result.stdout.strip():
                    info['git_tag'] = result.stdout.strip()
            except Exception:
                pass

        # Device UUID (stable, generated by lib/beacon.py on first run)
        info['device_id'] = '--'
        try:
            with open(os.path.join(BS5C_BASE_PATH, 'device_id')) as f:
                v = f.read().strip()
                if v:
                    info['device_id'] = v
        except Exception:
            pass

        # Audio HAT info (from install-time detection)
        info['audio_hat'] = None
        try:
            with open('/etc/beosound5c/audio-hat') as f:
                hat = {}
                for line in f:
                    if '=' in line:
                        k, v = line.strip().split('=', 1)
                        hat[k.lower()] = v
                if hat.get('hat_name'):
                    info['audio_hat'] = hat.get('hat_name')
        except Exception:
            pass

        # Service status — discover all beo-* units dynamically
        info['services'] = {}
        try:
            result = subprocess.run(
                ['systemctl', 'list-units', 'beo-*', '--no-legend', '--no-pager', '--plain'],
                capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.strip().splitlines():
                parts = line.split()
                if not parts:
                    continue
                unit = parts[0]  # e.g. "beo-input.service" or "beo-health.timer"
                # Skip timers — they're background infra, not user-facing
                if unit.endswith('.timer'):
                    continue
                svc = unit.removesuffix('.service')
                active = parts[2] if len(parts) > 2 else 'unknown'  # "active" or "failed" etc.
                info['services'][svc] = 'Running' if active == 'active' else active.capitalize()
        except Exception:
            pass

        # Config from JSON file
        info['config'] = {}
        try:
            import json as _json
            for p in ['/etc/beosound5c/config.json', 'config.json']:
                if os.path.exists(p):
                    with open(p) as f:
                        info['config'] = _json.load(f)
                    break
        except Exception as e:
            logger.error('Config read error: %s', e)

    except Exception as e:
        logger.error('System info error: %s', e)
    return info

def get_network_status() -> dict:
    """Ping default gateway and internet (8.8.8.8) to check connectivity."""
    net = {}
    try:
        result = subprocess.run(
            ['ip', 'route', 'show', 'default'],
            capture_output=True, text=True, timeout=2
        )
        if result.stdout:
            parts = result.stdout.strip().split()
            if 'via' in parts:
                gw = parts[parts.index('via') + 1]
                net['gateway'] = gw
                result = subprocess.run(
                    ['ping', '-c', '1', '-W', '1', gw],
                    capture_output=True, text=True, timeout=3
                )
                if result.returncode == 0 and 'time=' in result.stdout:
                    net['gateway_ping'] = result.stdout.split('time=')[1].split()[0]
                else:
                    net['gateway_ping'] = 'timeout'
        # Ping internet
        result = subprocess.run(
            ['ping', '-c', '1', '-W', '1', '8.8.8.8'],
            capture_output=True, text=True, timeout=3
        )
        if result.returncode == 0 and 'time=' in result.stdout:
            net['internet_ping'] = result.stdout.split('time=')[1].split()[0]
        else:
            net['internet_ping'] = 'timeout'
    except Exception as e:
        logger.error('Network check error: %s', e)
    return net

def _parse_semver(tag: str) -> tuple:
    """Parse 'v0.7.0', 'v0.7.0-dev.21', 'v0.7.0-21-gabc' into a comparable int tuple."""
    import re
    t = re.sub(r'[-+].*$', '', tag.lstrip('v'))
    try:
        return tuple(int(x) for x in t.split('.'))
    except ValueError:
        return (0, 0, 0)


def _is_newer(latest: str, current: str) -> bool:
    return _parse_semver(latest) > _parse_semver(current)


def _get_current_version() -> str:
    """Read installed version from VERSION file, fallback to git describe."""
    try:
        with open(os.path.join(BS5C_BASE_PATH, 'VERSION')) as f:
            v = f.read().strip()
            if v:
                return v
    except Exception:
        pass
    try:
        result = subprocess.run(
            ['git', 'describe', '--tags', '--always'],
            capture_output=True, text=True, timeout=2, cwd=BS5C_BASE_PATH
        )
        if result.stdout.strip():
            return result.stdout.strip()
    except Exception:
        pass
    return '--'


async def _fetch_latest_release():
    """Fetch latest GitHub release info. Cached for 1 hour."""
    now = time.time()
    if _update_cache['data'] and now - _update_cache['fetched_at'] < _UPDATE_CACHE_TTL:
        return _update_cache['data']
    try:
        session = await get_http_session()
        async with session.get(
            GITHUB_RELEASES_URL,
            headers={'Accept': 'application/vnd.github.v3+json', 'User-Agent': 'beosound5c'},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            result = {
                'latest': data.get('tag_name', ''),
                'release_url': data.get('html_url', ''),
                'tarball_url': data.get('tarball_url', ''),
                'release_notes': (data.get('body') or '').strip(),
                'published_at': data.get('published_at', ''),
            }
            _update_cache['data'] = result
            _update_cache['fetched_at'] = now
            return result
    except Exception as e:
        logger.warning('GitHub release check failed: %s', e)
        return None


def _active_beo_services() -> list:
    """Names of the beo-* units systemd currently reports active."""
    res = subprocess.run(
        ['systemctl', 'list-units', 'beo-*.service', '--state=active',
         '--no-legend', '--no-pager', '--plain'],
        capture_output=True, text=True, timeout=5,
    )
    # A restart helper unit must never restart itself (it would loop).
    return [line.split()[0].removesuffix('.service')
            for line in res.stdout.splitlines()
            if line.split() and 'update-restart' not in line.split()[0]]


def _restart_plan(services) -> list:
    """Shell steps that restart the given active beo-* services, in an order
    that survives the caller's own restart. Python twin of
    services/system/restart-services.sh for the paths that cannot reach it
    as root: the system panel's restart-all, and the OTA fallback when
    post-update.sh is missing or fails.

    The helper that runs these steps is spawned by beo-input and therefore
    lives in beo-input's cgroup — start_new_session does not change that.
    The moment systemd stops beo-input, the helper dies with it, and
    `systemctl restart a b c` issues its jobs one unit at a time, so every
    unit listed after beo-input was silently never restarted (alphabetical
    order put it third: on a Sonos device the router, player and sources
    kept running the old code until the next reboot). beo-input therefore
    goes last, on its own, after beo-ui has been restarted against the
    fresh backends. Steps are joined with ';' so one failed restart does
    not skip the rest.
    """
    services = [s for s in services if 'update-restart' not in s]
    backend = [s for s in services if s not in ('beo-ui', 'beo-input')]
    parts = ['sleep 2']
    if backend:
        parts.append(f"sudo systemctl restart {' '.join(backend)}")
    if 'beo-ui' in services:
        parts.append('sleep 3')
        parts.append('sudo systemctl restart beo-ui')
    if 'beo-input' in services:
        parts.append('sudo systemctl restart beo-input')
    return parts


def _spawn_restart(parts) -> None:
    """Run the restart steps detached, so the HTTP reply gets out first."""
    subprocess.Popen(
        ['bash', '-c', '; '.join(parts)],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


async def _run_update():
    """Download and install the latest release, then restart all beo-* services."""
    global _update_in_progress, _update_step
    import tempfile, shutil

    tmp_dir = tempfile.mkdtemp(prefix='beo5c-update-')
    try:
        release = await _fetch_latest_release()
        if not release or not release.get('tarball_url'):
            raise RuntimeError('No release info available')

        latest_tag = release['latest']
        tarball_path = os.path.join(tmp_dir, 'release.tar.gz')
        extract_dir = os.path.join(tmp_dir, 'src')
        os.makedirs(extract_dir)

        logger.info('[update] Downloading %s', latest_tag)
        _update_step = 'downloading'
        session = await get_http_session()
        async with session.get(
            release['tarball_url'],
            headers={'User-Agent': 'beosound5c'},
            timeout=aiohttp.ClientTimeout(total=120),
            allow_redirects=True,
        ) as resp:
            if resp.status not in (200, 302):
                raise RuntimeError(f'Download failed: HTTP {resp.status}')
            with open(tarball_path, 'wb') as f:
                async for chunk in resp.content.iter_chunked(65536):
                    f.write(chunk)

        logger.info('[update] Extracting')
        _update_step = 'extracting'
        await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: subprocess.run(
                ['tar', 'xzf', tarball_path, '-C', extract_dir, '--strip-components=1'],
                capture_output=True, timeout=60, check=True,
            ),
        )

        logger.info('[update] Installing files to %s', BS5C_BASE_PATH)
        _update_step = 'installing'
        exclude_args = []
        for exc in _UPDATE_EXCLUDES:
            exclude_args += ['--exclude', exc]
        await asyncio.get_running_loop().run_in_executor(
            None,
            lambda: subprocess.run(
                ['rsync', '-a'] + exclude_args + [extract_dir + '/', BS5C_BASE_PATH + '/'],
                capture_output=True, timeout=60, check=True,
            ),
        )

        # Write new VERSION file and invalidate cache
        with open(os.path.join(BS5C_BASE_PATH, 'VERSION'), 'w') as f:
            f.write(latest_tag + '\n')
        _update_cache['data'] = None
        _update_cache['fetched_at'] = 0.0

        # Run post-update script as root (sudoers, daemon-reload, pip packages).
        # Non-fatal — log and continue if it fails (e.g. missing sudoers entry
        # on a device that hasn't run install.sh since v0.8).
        _update_step = 'post-update'
        post_update = os.path.join(BS5C_BASE_PATH, 'install', 'post-update.sh')
        if os.path.isfile(post_update):
            logger.info('[update] Running post-update script')
            try:
                result = await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda: subprocess.run(
                        ['sudo', post_update],
                        capture_output=True, text=True, timeout=120,
                    ),
                )
                if result.returncode == 0:
                    logger.info('[update] Post-update done')
                    restart_scheduled = True
                else:
                    logger.warning('[update] Post-update failed (non-fatal): %s', result.stderr.strip())
            except Exception as e:
                logger.warning('[update] Post-update error (non-fatal): %s', e)

        _update_step = 'restarting'
        if restart_scheduled:
            logger.info('[update] Service restart scheduled by post-update.sh')
        else:
            logger.info('[update] Scheduling service restart in-process (post-update.sh unavailable)')
            services = await asyncio.get_running_loop().run_in_executor(
                None, _active_beo_services)
            _spawn_restart(_restart_plan(services))

        # _update_in_progress deliberately stays True here: the restart is
        # imminent and this process is about to be killed. But if the
        # detached restart never happens (e.g. missing sudoers entry, so
        # the `sudo systemctl restart` inside the bash -c fails), the flag
        # would otherwise stay True forever and /update/run would 409 on
        # every retry. Clear it after a generous deadline — if we're still
        # alive by then, the restart didn't happen.
        _background_tasks.spawn(_clear_update_flag_after_deadline(),
                                name='update_restart_deadline')

    except Exception as e:
        logger.error('[update] Failed: %s', e)
        _update_in_progress = False
        _update_step = 'idle'
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def _clear_update_flag_after_deadline(deadline: float = 120.0):
    """Reset the update flag if the scheduled restart never killed us."""
    global _update_in_progress, _update_step
    await asyncio.sleep(deadline)
    if _update_in_progress:
        logger.warning('[update] Service restart did not happen within %.0fs '
                       '— clearing update-in-progress flag', deadline)
        _update_in_progress = False
        _update_step = 'idle'


async def handle_update_check(request):
    """GET /update/check — current version vs latest GitHub release."""
    current = _get_current_version()

    release = await _fetch_latest_release()

    result = {'current': current, 'update_in_progress': _update_in_progress, 'update_step': _update_step}
    if release:
        latest = release['latest']
        result['latest'] = latest
        result['update_available'] = _is_newer(latest, current) and not _update_in_progress
        result['release_url'] = release['release_url']
        result['release_notes'] = release['release_notes']
    else:
        result['error'] = 'Could not reach GitHub'

    return web.json_response(result, headers={'Access-Control-Allow-Origin': '*'})


async def handle_update_run(request):
    """POST /update/run — start background update, return 202 immediately."""
    global _update_in_progress
    if not request_origin_ok(request):
        return _forbidden_cross_origin(request, 'POST /update/run')

    cors = _cors_headers(request)
    if request.method == 'OPTIONS':
        return web.Response(headers={
            **cors,
            'Access-Control-Allow-Methods': 'POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        })

    if _update_in_progress:
        return web.json_response(
            {'status': 'already_in_progress'},
            status=409,
            headers=cors,
        )

    release = await _fetch_latest_release()
    if not release:
        return web.json_response(
            {'status': 'error', 'message': 'Cannot reach GitHub'},
            status=503,
            headers=cors,
        )

    current = _get_current_version()
    if not _is_newer(release['latest'], current):
        return web.json_response(
            {'status': 'up_to_date'},
            headers=cors,
        )

    _update_in_progress = True
    _background_tasks.spawn(_run_update(), name='system_update')

    return web.json_response(
        {'status': 'started', 'latest': release['latest']},
        status=202,
        headers=cors,
    )


def _local_host_names() -> set:
    """Names and addresses by which this device legitimately answers.

    Used to tell "the setup page on this device" apart from "some other web
    page in the owner's browser" — see :func:`request_origin_ok`.
    """
    names = {'localhost', '127.0.0.1', '::1', '[::1]'}
    try:
        hostname = subprocess.run(['hostname'], capture_output=True, text=True,
                                  timeout=2).stdout.strip()
        if hostname:
            names.add(hostname.lower())
            names.add(f'{hostname.lower()}.local')
    except Exception:
        pass
    try:
        ips = subprocess.run(['hostname', '-I'], capture_output=True, text=True,
                             timeout=2).stdout.split()
        names.update(ip.lower() for ip in ips)
    except Exception:
        pass
    return names


def request_origin_ok(request) -> bool:
    """False when a request comes from a web page on some other site.

    These endpoints have no authentication — a trusted LAN is the security
    model (see the README).  That is a different thing from being reachable
    by *any* site the owner happens to visit, though: browsers will happily
    let evil.example.com POST to a private address, so without this check,
    loading a page while on the same network is enough to rewrite a device's
    config or kick off an update.

    Legitimate callers are the setup UI (served by beo-http on port 80, which
    proxies here and forwards the browser's Origin and Host), Home Assistant
    and curl (no Origin header at all), and the local kiosk.  Anything whose
    Origin names a host this device does not answer to is rejected.
    """
    origin = request.headers.get('Origin', '').strip()
    if not origin:
        return True                      # not a browser page: HA, curl, kiosk
    if origin.lower() == 'null':
        return False                     # sandboxed iframe / file:// document

    try:
        origin_host = (urllib.parse.urlsplit(origin).hostname or '').lower()
    except ValueError:
        return False
    if not origin_host:
        return False

    # The host the client used to reach us (forwarded by the port-80 proxy).
    # If the page came from that same host, it is our own UI.
    forwarded = (request.headers.get('X-Forwarded-Host')
                 or request.headers.get('Host') or '')
    forwarded_host = forwarded.rsplit(':', 1)[0].strip('[]').lower() if forwarded else ''
    if forwarded_host and origin_host == forwarded_host:
        return True

    return origin_host in _local_host_names()


def _cors_headers(request) -> dict:
    """CORS headers for endpoints that change state.

    No wildcard: echo the caller's Origin only once it has passed
    :func:`request_origin_ok`, so a rejected site cannot read the response.
    """
    origin = request.headers.get('Origin', '').strip()
    if origin and request_origin_ok(request):
        return {'Access-Control-Allow-Origin': origin, 'Vary': 'Origin'}
    return {'Vary': 'Origin'}


def _forbidden_cross_origin(request, endpoint: str):
    """403 for a cross-site browser request to a mutating endpoint."""
    logger.warning('Rejected cross-origin %s from Origin=%r (host=%r)',
                   endpoint, request.headers.get('Origin'),
                   request.headers.get('X-Forwarded-Host') or request.headers.get('Host'))
    return web.json_response(
        {'status': 'error',
         'message': 'Cross-origin request rejected — open the setup page on the device itself'},
        status=403,
        headers={'Vary': 'Origin'},
    )


def _get_device_ip() -> str:
    """Return the primary LAN IP address of this device."""
    try:
        result = subprocess.run(['hostname', '-I'], capture_output=True, text=True, timeout=2)
        if result.stdout:
            return result.stdout.strip().split()[0]
    except Exception:
        pass
    return '127.0.0.1'


async def handle_qrcode(request):
    """GET /qrcode — QR code PNG pointing to this device's config page."""
    try:
        import qrcode as _qrcode
        import io
        ip = _get_device_ip()
        url = f'http://{ip}/config'
        qr = _qrcode.QRCode(
            error_correction=_qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=2,
        )
        qr.add_data(url)
        qr.make(fit=True)
        # Standard black-on-white — inverted QR codes scan poorly on many
        # phone cameras.
        img = qr.make_image(fill_color='black', back_color='white')
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        return web.Response(
            body=buf.getvalue(),
            content_type='image/png',
            headers={'Access-Control-Allow-Origin': '*', 'Cache-Control': 'no-cache'},
        )
    except ImportError:
        return web.json_response(
            {'error': 'qrcode package not installed'},
            status=503,
            headers={'Access-Control-Allow-Origin': '*'},
        )
    except Exception as e:
        logger.warning('QR code generation failed: %s', e)
        return web.Response(status=500, headers={'Access-Control-Allow-Origin': '*'})


async def handle_discover_sonos(request):
    """GET /discover/sonos — find Sonos speakers on the local network."""
    try:
        import soco
        loop = asyncio.get_event_loop()

        def _find():
            # SSDP multicast — fast when it works.
            devices = soco.discover(timeout=5) or set()
            if not devices:
                # Multicast is routinely blocked on WiFi (client isolation)
                # and across VLANs/subnets, so discover() comes back empty on
                # plenty of real networks. Fall back to a direct IP scan of the
                # local subnet, which only needs unicast to reach the speakers.
                try:
                    from soco import discovery as _disc
                    devices = _disc.scan_network(
                        multi_household=False,
                        scan_timeout=0.5,
                        max_threads=256,
                    ) or set()
                except Exception as e:
                    logger.debug('Sonos scan_network fallback failed: %s', e)
            return devices

        devices = await loop.run_in_executor(None, _find)
        result = sorted(
            [{'ip': d.ip_address, 'name': d.player_name} for d in devices],
            key=lambda x: x['name'],
        )
        return web.json_response(result, headers={'Access-Control-Allow-Origin': '*'})
    except ImportError:
        return web.json_response(
            {'error': 'soco not installed'},
            status=503,
            headers={'Access-Control-Allow-Origin': '*'},
        )
    except Exception as e:
        logger.warning('Sonos discovery failed: %s', e)
        return web.json_response([], headers={'Access-Control-Allow-Origin': '*'})


async def handle_discover_bluesound(request):
    """GET /discover/bluesound — find BluOS/Bluesound players via mDNS (_musc._tcp)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            'avahi-browse', '-r', '-t', '-p', '_musc._tcp',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        devices = []
        seen: set = set()
        for line in stdout.decode(errors='replace').splitlines():
            parts = line.split(';')
            # avahi-browse -p resolved record: =;<iface>;<proto>;<name>;<type>;<domain>;<host>;<addr>;<port>;<txt>
            if len(parts) < 9 or parts[0] != '=' or parts[2] != 'IPv4':
                continue
            name, addr = parts[3], parts[7]
            if addr and addr not in seen:
                seen.add(addr)
                devices.append({'name': name, 'ip': addr})
        devices.sort(key=lambda x: x['name'])
        return web.json_response(devices, headers={'Access-Control-Allow-Origin': '*'})
    except asyncio.TimeoutError:
        return web.json_response([], headers={'Access-Control-Allow-Origin': '*'})
    except FileNotFoundError:
        logger.debug('avahi-browse not found — Bluesound discovery unavailable')
        return web.json_response([], headers={'Access-Control-Allow-Origin': '*'})
    except Exception as e:
        logger.warning('Bluesound discovery failed: %s', e)
        return web.json_response([], headers={'Access-Control-Allow-Origin': '*'})


async def handle_discover_heos(request):
    """GET /discover/heos — find Denon HEOS devices via SSDP.

    HEOS announces over SSDP (not mDNS), so avahi is useless here. Send an
    M-SEARCH for the Denon device type and collect responder IPs, then read
    each device's friendly name from its UPnP description XML (port 60006).
    """
    import socket

    ssdp_request = (
        'M-SEARCH * HTTP/1.1\r\n'
        'HOST: 239.255.255.250:1900\r\n'
        'MAN: "ssdp:discover"\r\n'
        'MX: 2\r\n'
        'ST: urn:schemas-denon-com:device:ACT-Denon:1\r\n'
        '\r\n'
    ).encode()

    found_ips: list = []

    class _SsdpProtocol(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            transport.sendto(ssdp_request, ('239.255.255.250', 1900))

        def datagram_received(self, data, addr):
            if addr[0] not in found_ips:
                found_ips.append(addr[0])

    try:
        loop = asyncio.get_event_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.bind(('', 0))
        transport, _ = await loop.create_datagram_endpoint(
            _SsdpProtocol, sock=sock)
        try:
            await asyncio.sleep(3)
        finally:
            transport.close()

        devices = []
        async with ClientSession() as session:
            for ip in found_ips:
                name = 'HEOS Device'
                try:
                    url = f'http://{ip}:60006/upnp/desc/aios_device/aios_device.xml'
                    async with session.get(
                        url, timeout=aiohttp.ClientTimeout(total=3)
                    ) as resp:
                        text = await resp.text()
                    import re
                    m = re.search(r'<friendlyName>([^<]+)</friendlyName>', text)
                    if m:
                        name = m.group(1)
                except Exception as e:
                    logger.debug('HEOS friendlyName fetch failed for %s: %s', ip, e)
                devices.append({'ip': ip, 'name': name})
        devices.sort(key=lambda x: x['name'])
        return web.json_response(devices, headers={'Access-Control-Allow-Origin': '*'})
    except Exception as e:
        logger.warning('HEOS discovery failed: %s', e)
        return web.json_response([], headers={'Access-Control-Allow-Origin': '*'})


async def handle_discover_wiim(request):
    """GET /discover/wiim — find WiiM/LinkPlay players via SSDP.

    LinkPlay announces as a generic UPnP MediaRenderer (not mDNS), so we
    M-SEARCH for that, then confirm each responder is LinkPlay by reading
    getStatusEx (only LinkPlay answers with a uuid + wmrm_version)."""
    import socket

    ssdp_request = (
        'M-SEARCH * HTTP/1.1\r\n'
        'HOST: 239.255.255.250:1900\r\n'
        'MAN: "ssdp:discover"\r\n'
        'MX: 2\r\n'
        'ST: urn:schemas-upnp-org:device:MediaRenderer:1\r\n'
        '\r\n'
    ).encode()

    found_ips: list = []

    class _SsdpProtocol(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            transport.sendto(ssdp_request, ('239.255.255.250', 1900))

        def datagram_received(self, data, addr):
            if addr[0] not in found_ips:
                found_ips.append(addr[0])

    try:
        loop = asyncio.get_event_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        sock.bind(('', 0))
        transport, _ = await loop.create_datagram_endpoint(_SsdpProtocol, sock=sock)
        try:
            await asyncio.sleep(3)
        finally:
            transport.close()

        devices = []
        async with ClientSession() as session:
            for ip in found_ips:
                for scheme in ('https', 'http'):
                    try:
                        url = f'{scheme}://{ip}/httpapi.asp?command=getStatusEx'
                        async with session.get(
                            url, ssl=False,
                            timeout=aiohttp.ClientTimeout(total=3)) as resp:
                            info = await resp.json(content_type=None)
                    except Exception:
                        continue
                    if isinstance(info, dict) and info.get('uuid'):
                        devices.append({'ip': ip,
                                        'name': info.get('ssid')
                                        or info.get('DeviceName') or ip})
                    break
        devices.sort(key=lambda x: x['name'])
        return web.json_response(devices, headers={'Access-Control-Allow-Origin': '*'})
    except Exception as e:
        logger.warning('WiiM discovery failed: %s', e)
        return web.json_response([], headers={'Access-Control-Allow-Origin': '*'})


def _avahi_txt(parts: list) -> dict:
    """TXT records out of an ``avahi-browse -p`` resolved line
    (field 9: ``"k=v" "k=v" …``) as a dict."""
    if len(parts) < 10:
        return {}
    out = {}
    for item in parts[9].split('" "'):
        item = item.strip().strip('"')
        if '=' in item:
            k, v = item.split('=', 1)
            out[k] = v
    return out


async def handle_discover_bno(request):
    """GET /discover/mozart and /discover/ase — find Bang & Olufsen network
    speakers via mDNS. Mozart products advertise ``_bangolufsen._tcp`` (TXT
    fn=friendly name, sn, tn, in); ASE products ``_beoremote._tcp`` (TXT
    name, jid, type, productType) — per the B&O app's own discovery code
    (private/apk/FINDINGS.md §1)."""
    service = '_beoremote._tcp' if request.path.rstrip('/').endswith('/ase') else '_bangolufsen._tcp'
    try:
        proc = await asyncio.create_subprocess_exec(
            'avahi-browse', '-r', '-t', '-p', service,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=10)
        devices = []
        seen: set = set()
        for line in stdout.decode(errors='replace').splitlines():
            parts = line.split(';')
            if len(parts) < 9 or parts[0] != '=' or parts[2] != 'IPv4':
                continue
            name, addr = parts[3], parts[7]
            # Prefer the friendly name from TXT (fn= on Mozart, name= on ASE)
            # over the service instance name.
            txt = _avahi_txt(parts)
            name = txt.get('fn') or txt.get('name') or name
            if addr and addr not in seen:
                seen.add(addr)
                devices.append({'name': name, 'ip': addr})
        devices.sort(key=lambda x: x['name'])
        return web.json_response(devices, headers={'Access-Control-Allow-Origin': '*'})
    except asyncio.TimeoutError:
        return web.json_response([], headers={'Access-Control-Allow-Origin': '*'})
    except FileNotFoundError:
        logger.debug('avahi-browse not found — B&O discovery unavailable')
        return web.json_response([], headers={'Access-Control-Allow-Origin': '*'})
    except Exception as e:
        logger.warning('B&O discovery failed: %s', e)
        return web.json_response([], headers={'Access-Control-Allow-Origin': '*'})


async def _ha_api_status(session, url: str, token: str = '') -> int | None:
    """HTTP status of ``<url>/api/`` (200 = token OK, 401 = HA without a
    valid token), or None when nothing answers. Self-signed HTTPS is
    accepted: this only checks reachability, it never sends data on."""
    headers = {'Authorization': f'Bearer {token}'} if token else {}
    try:
        async with session.get(f"{url.rstrip('/')}/api/", headers=headers, ssl=False,
                               timeout=aiohttp.ClientTimeout(total=4)) as resp:
            return resp.status
    except Exception:
        return None


_HA_FALLBACK_HOSTS = ('homeassistant.local', 'homeassistant', 'ha.local', 'hass.local')


async def handle_discover_ha(request):
    """GET /discover/ha — find Home Assistant from the Pi.

    The config page used to probe homeassistant.local from the browser, but
    that is a cross-origin fetch HA doesn't allow (CORS), so it reported
    "Not found" for every install. Here HA's own mDNS advert
    (``_home-assistant._tcp``) is browsed and each candidate URL is checked
    from the Pi; the usual hostnames are tried when mDNS finds nothing."""
    cors = {'Access-Control-Allow-Origin': '*'}
    candidates: list[tuple[str, list[str]]] = []   # (name, urls to try in order)
    try:
        proc = await asyncio.create_subprocess_exec(
            'avahi-browse', '-r', '-t', '-p', '_home-assistant._tcp',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
        seen = set()
        for line in stdout.decode(errors='replace').splitlines():
            parts = line.split(';')
            if len(parts) < 9 or parts[0] != '=' or parts[2] != 'IPv4':
                continue
            addr, port = parts[7], parts[8] or '8123'
            if addr in seen:
                continue
            seen.add(addr)
            txt = _avahi_txt(parts)
            urls = [u for u in (txt.get('internal_url'), txt.get('base_url')) if u]
            urls.append(f'http://{addr}:{port}')
            candidates.append((txt.get('location_name') or parts[3], urls))
    except FileNotFoundError:
        logger.debug('avahi-browse not found — HA mDNS discovery unavailable')
    except Exception as e:   # includes TimeoutError: fall back to hostnames
        logger.debug('HA mDNS discovery: %s', e)
    if not candidates:
        candidates = [(h, [f'http://{h}:8123']) for h in _HA_FALLBACK_HOSTS]

    async def first_reachable(name, urls):
        for url in dict.fromkeys(urls):
            if await _ha_api_status(session, url) in (200, 401, 403):
                return {'name': name, 'url': url.rstrip('/')}
        return None

    async with aiohttp.ClientSession() as session:
        results = await asyncio.gather(*(first_reachable(n, u) for n, u in candidates))
    found, seen_urls = [], set()
    for r in results:
        if r and r['url'] not in seen_urls:
            seen_urls.add(r['url'])
            found.append(r)
    logger.info('HA discovery: %s', ', '.join(r['url'] for r in found) or 'nothing found')
    return web.json_response(found, headers=cors)


async def handle_ha_test(request):
    """POST /config/test-ha {url, token} — check HA from the Pi, which is where the
    services will talk to it from (a browser fetch is blocked by CORS).
    A blank token means the one already saved in secrets.env."""
    if not request_origin_ok(request):
        return _forbidden_cross_origin(request, 'POST /config/test-ha')
    cors = _cors_headers(request)
    if request.method == 'OPTIONS':
        return web.Response(headers={**cors,
                                     'Access-Control-Allow-Methods': 'POST, OPTIONS',
                                     'Access-Control-Allow-Headers': 'Content-Type'})
    try:
        body = await request.json()
    except Exception:
        body = {}
    url = (body.get('url') or '').strip()
    if not re.match(r'^https?://', url):
        return web.json_response({'status': None, 'error': 'bad url'}, status=400, headers=cors)
    token = (body.get('token') or '').strip() or os.getenv('HA_TOKEN', '')
    async with aiohttp.ClientSession() as session:
        status = await _ha_api_status(session, url, token)
    return web.json_response({'status': status, 'token_used': bool(token)}, headers=cors)


SECRETS_PATH = '/etc/beosound5c/secrets.env'


def _render_secrets(existing: str, updates: dict) -> str:
    """Return secrets.env content with `updates` applied, other lines kept."""
    new_lines = []
    seen: set = set()
    for line in existing.splitlines(keepends=True):
        key = line.split('=', 1)[0].strip() if '=' in line else None
        if key and key in updates:
            val = updates[key].replace('\\', '\\\\').replace('"', '\\"')
            new_lines.append(f'{key}="{val}"\n')
            seen.add(key)
        else:
            new_lines.append(line if line.endswith('\n') else line + '\n')
    for key, val in updates.items():
        if key not in seen:
            val_esc = val.replace('\\', '\\\\').replace('"', '\\"')
            new_lines.append(f'{key}="{val_esc}"\n')
    return ''.join(new_lines)


def _write_secrets_sync(updates: dict) -> None:
    """Apply `updates` to secrets.env. Raises OSError if it can't.

    The file is owned by the service user and 0600 (the installer sets that up,
    post-update.sh migrates older root-owned files), so this writes it directly.
    It used to go through `sudo cat` / `sudo tee`, which only worked because
    Raspberry Pi OS Imager grants the first user blanket NOPASSWD sudo — on any
    install without that file, credentials entered in the setup UI were dropped
    with nothing but a log line.  Writing as the owner needs no sudo at all.

    Atomic: a new file is written alongside and renamed over the old one, so a
    power cut mid-save can't leave the device with half a token.
    """
    try:
        with open(SECRETS_PATH) as f:
            existing = f.read()
    except FileNotFoundError:
        existing = ''

    content = _render_secrets(existing, updates)

    directory = os.path.dirname(SECRETS_PATH) or '.'
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix='.secrets.env.')
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(content)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, SECRETS_PATH)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


async def _write_secrets(updates: dict) -> bool:
    """Write secrets.env off the event loop. Returns True on success."""
    try:
        await asyncio.get_running_loop().run_in_executor(
            None, _write_secrets_sync, updates)
        return True
    except Exception as e:
        logger.error('Secrets write failed (%s): %s', SECRETS_PATH, e)
        return False


async def handle_line_in_picture(request):
    """/config/line-in-picture — the picture shown while Sonos plays Line-in.

    GET returns it (404 if none is chosen), POST stores the image in the body,
    and POST with an empty body removes it. Under /config because beo-http
    passes that prefix on to us."""
    if not request_origin_ok(request):
        return _forbidden_cross_origin(request, f'{request.method} /config/line-in-picture')
    cors = _cors_headers(request)
    if request.method == 'OPTIONS':
        return web.Response(headers={
            **cors,
            'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        })
    if request.method == 'GET':
        if not os.path.isfile(line_in_picture.path()):
            return web.Response(status=404, headers=cors)
        return web.FileResponse(line_in_picture.path(),
                                headers={**cors, 'Cache-Control': 'no-store'})
    data = await request.read()   # aiohttp refuses more than 1 MB
    loop = asyncio.get_running_loop()
    try:
        if data:
            await loop.run_in_executor(None, line_in_picture.save, data)
        else:
            await loop.run_in_executor(None, line_in_picture.remove)
    except ValueError as e:
        return web.json_response({'status': 'error', 'message': str(e)},
                                 status=400, headers=cors)
    except OSError as e:
        logger.error('Could not store the Line-in picture: %s', e)
        return web.json_response({'status': 'error', 'message': 'Could not store the picture'},
                                 status=500, headers=cors)
    logger.info('Line-in picture %s', 'stored' if data else 'removed')
    return web.json_response({'status': 'ok'}, headers=cors)


async def handle_config_save(request):
    """POST /config — write a new config.json and restart all beo-* services."""
    if not request_origin_ok(request):
        return _forbidden_cross_origin(request, 'POST /config')

    cors = _cors_headers(request)
    if request.method == 'OPTIONS':
        return web.Response(headers={
            **cors,
            'Access-Control-Allow-Methods': 'POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        })

    try:
        body = await request.json()
    except Exception:
        return web.json_response(
            {'status': 'error', 'message': 'Invalid JSON'},
            status=400,
            headers=cors,
        )

    if not isinstance(body, dict) or not body.get('device'):
        return web.json_response(
            {'status': 'error', 'message': 'Config must be a JSON object with a "device" field'},
            status=400,
            headers=cors,
        )

    # Saving via the web UI implies setup is done — flip the first-boot flag so
    # the BS5 stops auto-opening System/Config on the next reload.
    body['setup_complete'] = True

    # Telemetry consent — controls the NO_TELEMETRY opt-out file, not config.json
    telemetry = body.pop('_telemetry', None)
    if telemetry is not None:
        optout_path = os.path.join(BS5C_BASE_PATH, 'NO_TELEMETRY')
        try:
            if telemetry:
                if os.path.isfile(optout_path):
                    os.remove(optout_path)
            else:
                with open(optout_path, 'a'):
                    pass
        except OSError as e:
            logger.warning('Could not update NO_TELEMETRY: %s', e)

    # Extract secrets — they go to secrets.env, not config.json
    raw_secrets = body.pop('_secrets', None) or {}
    _SECRET_KEY_MAP = {'ha_token': 'HA_TOKEN', 'mqtt_user': 'MQTT_USER', 'mqtt_password': 'MQTT_PASSWORD'}
    secrets_to_write = {
        _SECRET_KEY_MAP[k]: v
        for k, v in raw_secrets.items()
        if k in _SECRET_KEY_MAP and v
    }

    # Fill in the real Sonos zone name when it's missing or the generic
    # default. Picking a speaker from discovery auto-fills output_name, but
    # typing the IP manually leaves it as "Sonos" — query the speaker itself
    # so the UI shows e.g. "Sheep Lounge" instead. Never overrides a name the
    # user chose; never blocks the save (5s cap, best-effort).
    volume_cfg = body.get('volume')
    player_cfg = body.get('player') or {}
    if (isinstance(volume_cfg, dict)
            and player_cfg.get('type') == 'sonos' and player_cfg.get('ip')
            and (volume_cfg.get('output_name') or '').strip().lower() in ('', 'sonos')):
        try:
            import soco
            zone_name = await asyncio.wait_for(
                asyncio.get_event_loop().run_in_executor(
                    None, lambda: soco.SoCo(player_cfg['ip']).player_name),
                timeout=5,
            )
            if zone_name:
                volume_cfg['output_name'] = zone_name
                logger.info('Sonos output_name auto-derived: %s', zone_name)
        except Exception as e:
            logger.info('Could not derive Sonos zone name: %r', e)

    config_path = '/etc/beosound5c/config.json'
    config_json = json.dumps(body, indent=2, ensure_ascii=False)

    try:
        # Write via sudo tee so the service user doesn't need direct write access
        proc = await asyncio.create_subprocess_exec(
            'sudo', 'tee', config_path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(config_json.encode()), timeout=10)
        if proc.returncode != 0:
            msg = stderr.decode().strip() if stderr else 'sudo tee failed'
            logger.error('Config write failed: %s', msg)
            return web.json_response(
                {'status': 'error', 'message': msg},
                status=500,
                headers=cors,
            )
    except asyncio.TimeoutError:
        return web.json_response(
            {'status': 'error', 'message': 'Timeout writing config'},
            status=500,
            headers=cors,
        )

    # Credentials go to secrets.env. If that write fails the config is already
    # saved, so don't fail the whole request — but say so, or the owner is left
    # believing a token was stored when it wasn't.
    secrets_warning = None
    if secrets_to_write:
        if await _write_secrets(secrets_to_write):
            logger.info('Secrets updated: %s', ', '.join(secrets_to_write.keys()))
        else:
            secrets_warning = (
                f'Settings saved, but credentials could not be written to '
                f'{SECRETS_PATH}. Check its owner and permissions '
                f'(should be the beosound5c user, mode 600).'
            )

    logger.info('Config saved to %s — scheduling reconcile', config_path)

    # Reconcile services after a short delay so the HTTP response can be sent
    # before this process is itself restarted. reconcile-services.sh enables/
    # starts the right player + sources for the new config, disables/stops the
    # old ones, and try-restarts running beo-* services so they pick up changes.
    reconcile_script = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        'system', 'reconcile-services.sh',
    )

    async def _reconcile():
        await asyncio.sleep(1.5)

        # Reload the kiosk FIRST so it re-reads the new config. reconcile-
        # services.sh deliberately skips beo-ui (the arc menu re-fetches on
        # media-WS reconnect), but a config *save* also changes menu visibility
        # and the setup_complete flag — both of which the kiosk only evaluates
        # at page load. This must run *before* the reconcile below, because
        # reconcile-services.sh restarts beo-input last (this very process), and
        # anything after that call would be killed with our own cgroup. The
        # kiosk's menu-manager retries /router/menu with backoff, so reloading
        # ahead of the backend reconcile is safe.
        try:
            await asyncio.create_subprocess_exec(
                'sudo', 'systemctl', 'restart', 'beo-ui',
            )
        except Exception as e:
            logger.error('beo-ui restart after config save failed: %s', e)

        try:
            await asyncio.create_subprocess_exec(
                'sudo', 'bash', reconcile_script,
            )
        except Exception as e:
            logger.error('Service reconcile failed: %s', e)

    _background_tasks.spawn(_reconcile(), name='config_reconcile')

    if secrets_warning:
        return web.json_response(
            {'status': 'warning', 'message': secrets_warning},
            headers=cors,
        )

    return web.json_response(
        {'status': 'ok', 'message': 'Config saved, services restarting'},
        headers=cors,
    )


def get_bt_remotes() -> list:
    """Get paired Bluetooth devices with connection info."""
    remotes = []
    try:
        result = subprocess.run(
            # `paired-devices` was removed in BlueZ 5.65 (Bookworm ships 5.66)
            ['bluetoothctl', 'devices', 'Paired'],
            capture_output=True, text=True, timeout=5
        )
        if not result.stdout:
            return remotes

        for line in result.stdout.strip().split('\n'):
            # Format: "Device XX:XX:XX:XX:XX:XX Name"
            parts = line.strip().split(' ', 2)
            if len(parts) < 3 or parts[0] != 'Device':
                continue
            mac = parts[1]
            name = parts[2]

            remote = {'mac': mac, 'name': name, 'connected': False, 'rssi': None, 'battery': None, 'icon': 'input-gaming'}

            # Get detailed info for each device
            try:
                info_result = subprocess.run(
                    ['bluetoothctl', 'info', mac],
                    capture_output=True, text=True, timeout=3
                )
                if info_result.stdout:
                    for info_line in info_result.stdout.split('\n'):
                        info_line = info_line.strip()
                        if info_line.startswith('Connected:'):
                            remote['connected'] = 'yes' in info_line.lower()
                        elif info_line.startswith('RSSI:'):
                            try:
                                # Format: "RSSI: 0xffffffcc" or "RSSI: -52"
                                val = info_line.split(':', 1)[1].strip()
                                if val.startswith('0x'):
                                    rssi = int(val, 16)
                                    if rssi > 0x7FFFFFFF:
                                        rssi -= 0x100000000
                                    remote['rssi'] = rssi
                                else:
                                    remote['rssi'] = int(val)
                            except (ValueError, IndexError):
                                pass
                        elif info_line.startswith('Battery Percentage:'):
                            try:
                                # Format: "Battery Percentage: 0x55 (85)"
                                val = info_line.split('(')[1].rstrip(')')
                                remote['battery'] = int(val)
                            except (ValueError, IndexError):
                                pass
                        elif info_line.startswith('Icon:'):
                            remote['icon'] = info_line.split(':', 1)[1].strip()
            except Exception as e:
                logger.error('BT info error for %s: %s', mac, e)

            remotes.append(remote)
    except Exception as e:
        logger.error('BT remotes error: %s', e)
    return remotes


async def _run_cmd(*args, timeout: float = 3.0) -> int:
    """Run a subprocess without blocking the asyncio event loop."""
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0


BT_PAIR_SCAN_SECS = 60       # how long to look for a remote in pairing mode
BT_PAIR_REMOTE_NAME = 'BEORC'  # BLE name a BeoRemote One advertises
_bt_pairing_task = None
_bt_pairing_message = ''


async def _bluetoothctl(*args, timeout: float = 5.0) -> str:
    """Run one bluetoothctl command and return its stdout ('' on timeout)."""
    proc = await asyncio.create_subprocess_exec(
        'bluetoothctl', *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return ''
    return out.decode(errors='replace')


def parse_bt_devices(text: str) -> dict:
    """`bluetoothctl devices` output -> {mac: name}."""
    devices = {}
    for line in text.splitlines():
        parts = line.strip().split(' ', 2)
        if len(parts) == 3 and parts[0] == 'Device':
            devices[parts[1]] = parts[2]
    return devices


def is_pairable_remote(name: str, info: str) -> bool:
    """A BeoRemote One that is advertising right now and isn't paired yet.

    BlueZ keeps every device it has ever seen, but only reports an RSSI for
    one heard during the current discovery — so a stale cache entry (or a
    remote that isn't in pairing mode) is never picked.
    """
    if BT_PAIR_REMOTE_NAME not in name.upper():
        return False
    lines = [l.strip() for l in info.splitlines()]
    if 'Paired: yes' in lines:
        return False
    return any(l.startswith('RSSI:') for l in lines)


_ANSI_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]|\x01|\x02')


async def _bt_pair_with_agent(mac: str, timeout: float = 25.0) -> str:
    """Pair *mac* from a bluetoothctl session that has a pairing agent.

    One-shot `bluetoothctl pair <mac>` registers no agent, and a BeoRemote
    One asks to confirm the pairing — with no agent BlueZ refuses it
    ("No agent available for request type 2"), and pairing only works on a
    Pi where something else happens to run one. So feed bluetoothctl its
    commands over stdin (that keeps its agent) and accept every
    "(yes/no)" prompt it raises while pairing. Returns its output.
    """
    proc = await asyncio.create_subprocess_exec(
        'bluetoothctl', '--agent', 'NoInputNoOutput',
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT)

    def send(line: str):
        proc.stdin.write(line.encode() + b'\n')

    out = ''
    answered = 0
    paired_sent = False
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                chunk = await asyncio.wait_for(
                    proc.stdout.read(4096), deadline - time.monotonic())
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            out += _ANSI_RE.sub('', chunk.decode(errors='replace'))
            # bluetoothctl reads stdin before its agent is up; a pair sent
            # then runs agentless, so wait for it.
            if not paired_sent and 'Agent registered' in out:
                send('default-agent')
                send(f'pair {mac}')
                await proc.stdin.drain()
                paired_sent = True
            # Answer prompts we haven't answered yet (Accept pairing,
            # Confirm passkey, Authorize service).
            prompts = out.count('(yes/no)')
            if prompts > answered:
                for _ in range(prompts - answered):
                    send('yes')
                answered = prompts
                await proc.stdin.drain()
            if ('Pairing successful' in out or 'Failed to pair' in out
                    or 'not available' in out):
                break
        send('quit')
        await proc.stdin.drain()
        await asyncio.wait_for(proc.wait(), 3)
    except (asyncio.TimeoutError, ConnectionResetError, BrokenPipeError):
        pass
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    for line in out.splitlines():
        if ('Failed to pair' in line or 'Pairing successful' in line
                or 'not available' in line or 'No agent' in line):
            logger.info('BT pairing: bluetoothctl: %s', line.strip())
    return out


async def _bt_pairing_status(status: str, message: str):
    global _bt_pairing_message
    _bt_pairing_message = message
    logger.info('BT pairing: %s', message)
    await broadcast(json.dumps({'type': 'bt_pairing', 'status': status, 'message': message}))


async def _find_pairable_remote() -> str | None:
    """Scan until a BeoRemote One in pairing mode shows up; return its MAC."""
    # Non-interactive bluetoothctl drops discovery when it exits, so keep
    # this one alive (--timeout) for the whole scan window.
    scan = await asyncio.create_subprocess_exec(
        'bluetoothctl', '--timeout', str(BT_PAIR_SCAN_SECS), 'scan', 'on',
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + BT_PAIR_SCAN_SECS
        while time.monotonic() < deadline:
            await asyncio.sleep(2)
            for mac, name in parse_bt_devices(await _bluetoothctl('devices')).items():
                if is_pairable_remote(name, await _bluetoothctl('info', mac)):
                    return mac
        return None
    finally:
        if scan.returncode is None:
            scan.terminate()
            await scan.wait()


async def _run_bt_pairing():
    try:
        await _bluetoothctl('power', 'on')
        await _bt_pairing_status(
            'started', 'Searching... put the remote in pairing mode '
                       '(LIST > Settings > Pairing > Pair)')
        mac = await _find_pairable_remote()
        if not mac:
            await _bt_pairing_status(
                'error', 'No remote found — check it shows "Open for pairing" and try again')
            return
        await _bt_pairing_status('progress', f'Found remote {mac}, pairing...')
        await _bt_pair_with_agent(mac)
        if 'Paired: yes' not in await _bluetoothctl('info', mac):
            await _bt_pairing_status('error', 'Pairing failed — try again')
            return
        await _bluetoothctl('trust', mac)
        await _bt_pairing_status('progress', 'Paired, connecting...')
        await _bluetoothctl('--timeout', '10', 'connect', mac, timeout=15)
        await _bt_pairing_status('completed', f'Remote paired ({mac})')
    except Exception as e:
        logger.exception('BT pairing error')
        await _bt_pairing_status('error', f'Pairing error: {e}')


async def start_bt_pairing() -> dict:
    """Scan for a BeoRemote One in pairing mode, then pair, trust and connect it.

    Runs in the background; progress goes to every UI client as `bt_pairing`
    messages. A second request while one is running just reports progress.
    """
    global _bt_pairing_task
    if _bt_pairing_task and not _bt_pairing_task.done():
        return {'status': 'progress', 'message': _bt_pairing_message}
    _bt_pairing_task = _background_tasks.spawn(_run_bt_pairing(), name='bt_pairing')
    return {'status': 'started', 'message': 'Starting Bluetooth...'}


# Live log streaming
log_stream_processes = {}

async def start_log_stream(ws, service: str):
    """Start streaming logs for a service."""
    global log_stream_processes

    # Stop any existing stream for this websocket
    await stop_log_stream(ws)

    try:
        process = subprocess.Popen(
            ['journalctl', '-u', service, '-f', '-n', '50', '--no-pager', '-o', 'short'],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )
        log_stream_processes[id(ws)] = process
        logger.info('Log stream started for %s', service)

        # Read and send log lines in background
        async def stream_logs():
            try:
                while process.poll() is None:
                    line = await asyncio.get_running_loop().run_in_executor(
                        None, process.stdout.readline
                    )
                    if line and id(ws) in log_stream_processes:
                        try:
                            await ws.send(json.dumps({
                                'type': 'log_line',
                                'service': service,
                                'line': line.rstrip()
                            }))
                        except Exception:
                            break
                    await asyncio.sleep(0.01)
            except Exception as e:
                logger.error('Log stream error: %s', e)

        _background_tasks.spawn(stream_logs(), name=f"log_stream_{service}")
    except Exception as e:
        logger.error('Log stream failed to start: %s', e)

async def stop_log_stream(ws):
    """Stop log streaming for a websocket."""
    global log_stream_processes
    ws_id = id(ws)
    if ws_id in log_stream_processes:
        process = log_stream_processes[ws_id]
        process.terminate()
        del log_stream_processes[ws_id]
        logger.info('Log stream stopped')

_ALLOWED_SERVICES = {
    'beo-bluetooth', 'beo-masterlink', 'beo-router', 'beo-input', 'beo-http', 'beo-ui',
    'beo-player-sonos', 'beo-player-bluesound', 'beo-player-local',
    'beo-source-cd', 'beo-source-spotify', 'beo-source-plex', 'beo-source-radio',
    'beo-source-usb', 'beo-source-news', 'beo-source-tidal', 'beo-source-apple-music',
    'beo-source-jellyfin', 'beo-source-airplay', 'beo-airplay-out',
    'beo-source-inputs', 'beo-cast',
    'beo-librespot', 'beo-shairport', 'beo-health', 'beo-beo6',
}

async def restart_service(action: str):
    """Restart a service or reboot the system."""
    logger.info('Executing restart action: %s', action)
    try:
        if action == 'reboot':
            subprocess.Popen(['sudo', 'reboot'])  # fire-and-forget, non-blocking
        elif action == 'restart-all':
            # Same ordering rule as the OTA restart: this handler runs inside
            # beo-input, so beo-input must be the last unit touched.
            services = await asyncio.get_running_loop().run_in_executor(
                None, _active_beo_services)
            _spawn_restart(_restart_plan(services))
        elif action.startswith('restart-'):
            service = 'beo-' + action.replace('restart-', '')
            # CD source: eject disc first, use correct service name
            if service == 'beo-cd':
                try:
                    await _run_cmd('eject', '/dev/sr0', timeout=5)
                except asyncio.TimeoutError:
                    logger.warning('eject /dev/sr0 timed out — proceeding with restart')
                service = 'beo-source-cd'
            if service not in _ALLOWED_SERVICES:
                logger.warning('Blocked restart of unknown service: %s', service)
                return
            subprocess.Popen(['sudo', 'systemctl', 'restart', service])
    except Exception as e:
        logger.error('Restart error: %s', e)

async def refresh_spotify_playlists(ws):
    """Run the Spotify playlist fetch script."""
    logger.info('Starting Spotify playlist refresh')
    try:
        # Run fetch_playlists.py in background
        spotify_dir = os.path.join(BS5C_BASE_PATH, 'services/sources/spotify')
        process = subprocess.Popen(
            ['python3', os.path.join(spotify_dir, 'fetch.py')],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=spotify_dir
        )

        # Send initial status
        await ws.send(json.dumps({
            'type': 'spotify_refresh',
            'status': 'started',
            'message': 'Fetching playlists from Spotify...'
        }))

        # Wait for completion (non-blocking via executor)
        def wait_for_process():
            stdout, stderr = process.communicate(timeout=120)
            return process.returncode, stdout, stderr

        returncode, stdout, stderr = await asyncio.get_running_loop().run_in_executor(
            None, wait_for_process
        )

        if returncode == 0:
            logger.info('Spotify playlist refresh completed')
            await ws.send(json.dumps({
                'type': 'spotify_refresh',
                'status': 'completed',
                'message': 'Playlists updated successfully'
            }))
        else:
            logger.error('Spotify playlist refresh failed: %s', stderr)
            await ws.send(json.dumps({
                'type': 'spotify_refresh',
                'status': 'error',
                'message': f'Error: {stderr[:200] if stderr else "Unknown error"}'
            }))

    except subprocess.TimeoutExpired:
        process.kill()
        logger.warning('Spotify playlist refresh timed out')
        await ws.send(json.dumps({
            'type': 'spotify_refresh',
            'status': 'error',
            'message': 'Refresh timed out after 2 minutes'
        }))
    except Exception as e:
        logger.error('Spotify error: %s', e)
        await ws.send(json.dumps({
            'type': 'spotify_refresh',
            'status': 'error',
            'message': str(e)
        }))

# ——— HTTP Webhook Server ———

async def handle_camera_stream(request):
    """Proxy camera stream from Home Assistant to avoid CORS issues."""
    ha_url = cfg("home_assistant", "url", default="http://homeassistant.local:8123")
    ha_token = os.getenv('HA_TOKEN', '')

    # The caller names the camera. There is no sensible default: entity ids
    # belong to the owner's Home Assistant, and guessing one just produces a
    # confusing 404 from HA instead of a clear error here.
    entity = request.query.get('entity', '')
    if not entity:
        return web.json_response(
            {'error': 'missing "entity" parameter'}, status=400,
            headers={'Access-Control-Allow-Origin': '*'})

    response = None
    try:
        session = await get_http_session()
        headers = {'Authorization': f'Bearer {ha_token}'} if ha_token else {}

        camera_url = f'{ha_url}/api/camera_proxy_stream/{entity}'
        logger.info('Proxying camera stream from: %s', camera_url)

        # Per-request timeout: the shared session's default total=300 would
        # kill the MJPEG stream at exactly 5 minutes. No total limit while
        # streaming — only a per-read timeout so a dead camera still errors.
        async with session.get(
            camera_url, headers=headers,
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=30),
        ) as resp:
            if resp.status == 200:
                response = web.StreamResponse(
                    status=200,
                    headers={
                        'Content-Type': resp.content_type or 'multipart/x-mixed-replace;boundary=frame',
                        'Access-Control-Allow-Origin': '*',
                        'Cache-Control': 'no-cache, no-store, must-revalidate',
                    }
                )
                await response.prepare(request)

                async for chunk in resp.content.iter_any():
                    await response.write(chunk)

                return response
            else:
                logger.warning('Camera HA returned status: %s', resp.status)
                return web.json_response(
                    {'error': f'Camera unavailable: HTTP {resp.status}'},
                    status=resp.status,
                    headers={'Access-Control-Allow-Origin': '*'}
                )
    except Exception as e:
        logger.error('Camera error: %s', e)
        if response is not None and response.prepared:
            # Stream already started — headers are sent, so a second
            # (JSON) response is impossible. Just end the stream.
            return response
        return web.json_response(
            {'error': str(e)},
            status=500,
            headers={'Access-Control-Allow-Origin': '*'}
        )

async def handle_camera_snapshot(request):
    """Get a single snapshot from camera via Home Assistant."""
    ha_url = cfg("home_assistant", "url", default="http://homeassistant.local:8123")
    ha_token = os.getenv('HA_TOKEN', '')

    entity = request.query.get('entity', '')
    if not entity:
        return web.json_response(
            {'error': 'missing "entity" parameter'}, status=400,
            headers={'Access-Control-Allow-Origin': '*'})

    try:
        session = await get_http_session()
        headers = {'Authorization': f'Bearer {ha_token}'} if ha_token else {}

        camera_url = f'{ha_url}/api/camera_proxy/{entity}'
        logger.info('Getting camera snapshot from: %s', camera_url)

        async with session.get(camera_url, headers=headers) as resp:
            if resp.status == 200:
                content = await resp.read()
                return web.Response(
                    body=content,
                    content_type=resp.content_type or 'image/jpeg',
                    headers={'Access-Control-Allow-Origin': '*'}
                )
            else:
                logger.warning('Camera HA returned status: %s', resp.status)
                return web.json_response(
                    {'error': f'Camera unavailable: HTTP {resp.status}'},
                    status=resp.status,
                    headers={'Access-Control-Allow-Origin': '*'}
                )
    except Exception as e:
        logger.error('Camera error: %s', e)
        return web.json_response(
            {'error': str(e)},
            status=500,
            headers={'Access-Control-Allow-Origin': '*'}
        )

async def _forward_to_router(event_type: str, data: dict):
    """Forward a UI event to the router's broadcast endpoint for WS delivery."""
    try:
        s = await get_http_session()
        async with s.post(
            ROUTER_BROADCAST_URL,
            json={'type': event_type, 'data': data},
            timeout=aiohttp.ClientTimeout(total=2),
        ) as resp:
            logger.debug('→ router broadcast %s: HTTP %d', event_type, resp.status)
    except Exception as e:
        logger.warning('Router broadcast %s failed: %s', event_type, e)


MAX_OVERLAY_CAMERAS = 2

# Id of the latest show_camera overlay. The UI echoes it back in
# camera_closed, so a close only restores the screen for that overlay and not
# for one opened on the device (Security view GO), which carries no id.
_camera_overlay_id = 0


def _camera_overlay_closed():
    """Restore the screen state from before show_camera turned it on."""
    global _camera_woke_screen
    if _camera_woke_screen:
        _camera_woke_screen = False
        logger.info('Camera overlay had woken the screen - turning it off again')
        set_backlight(False)



def normalize_show_camera_cameras(params: dict) -> list:
    """Normalize show_camera params into a [{'title','entity'}] list.

    Two accepted forms — the array, which mirrors the "cameras" shape in
    config.json:

        {"cameras": [{"title": "Front door", "entity": "<entity id>"}, ...]}

    and the older singular pair, kept so existing HA automations keep
    working:

        {"title": "Doorbell", "camera_entity": "<entity id>"}

    An empty result means "use the cameras from config.json" — every
    parameter is optional. Entries without an entity are dropped and the
    list is capped at MAX_OVERLAY_CAMERAS (the overlay has two slots).
    """
    raw = params.get('cameras')
    if isinstance(raw, list):
        cameras = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            entity = str(item.get('entity') or '').strip()
            if not entity:
                continue
            cameras.append({
                'entity': entity,
                'title': str(item.get('title') or '').strip(),
            })
            if len(cameras) == MAX_OVERLAY_CAMERAS:
                break
        if len(raw) > len(cameras):
            logger.warning(
                'show_camera: %d camera(s) given, using %d (max %d, entries '
                'without an entity are skipped)',
                len(raw), len(cameras), MAX_OVERLAY_CAMERAS)
        return cameras

    entity = str(params.get('camera_entity') or '').strip()
    if entity:
        return [{'entity': entity,
                 'title': str(params.get('title') or '').strip()}]
    return []


async def process_command(data: dict) -> dict:
    """Process an incoming command (from HTTP webhook or MQTT).

    Returns a result dict with 'status' and other fields.
    """
    global _camera_woke_screen, _camera_overlay_id
    command = data.get('command', '')
    params = data.get('params', {})

    if command == 'screen_on':
        logger.info('Turning screen ON')
        set_backlight(True)
        return {'status': 'ok', 'screen': 'on'}

    elif command == 'screen_off':
        logger.info('Turning screen OFF')
        set_backlight(False)
        # Also power off audio output (BeoLab 5 etc.)
        try:
            s = await get_http_session()
            await s.post(ROUTER_OUTPUT_OFF, timeout=aiohttp.ClientTimeout(total=2))
        except Exception:
            pass
        return {'status': 'ok', 'screen': 'off'}

    elif command == 'screen_toggle':
        logger.info('Toggling screen')
        toggle_backlight()
        return {'status': 'ok', 'screen': 'on' if is_backlight_on() else 'off'}

    elif command == 'show_page':
        page = params.get('page', 'now_playing')
        logger.info('Showing page: %s', page)
        await _forward_to_router('navigate', {'page': page})
        return {'status': 'ok', 'page': page}

    elif command == 'restart':
        target = params.get('target', 'all')
        logger.info('Restarting: %s', target)
        if target == 'system':
            await restart_service('reboot')
        else:
            await restart_service('restart-all')
        return {'status': 'ok', 'restart': target}

    elif command == 'wake':
        page = params.get('page', 'now_playing')
        logger.info('Waking up and showing: %s', page)
        set_backlight(True)
        # Tell the router this is user/HA activity so its auto-standby
        # idle clock resets. Otherwise `_standby_dispatched` stays True
        # forever after the first dispatch (HA's wake/screen_on commands
        # bypass /router/event and /router/volume).
        try:
            s = await get_http_session()
            await s.post(ROUTER_TOUCH, timeout=aiohttp.ClientTimeout(total=2))
        except Exception:
            pass
        await _forward_to_router('navigate', {'page': page})
        return {'status': 'ok', 'screen': 'on', 'page': page}

    elif command == 'status':
        # get_system_info() runs ~7 blocking subprocess.run calls with multi-
        # second timeouts; stay off the event loop.
        info = await asyncio.get_running_loop().run_in_executor(None, get_system_info)
        info['screen'] = 'on' if is_backlight_on() else 'off'
        return {'status': 'ok', **info}

    elif command == 'next_screen':
        logger.info('Next screen')
        set_backlight(True)
        await _forward_to_router('navigate', {'page': 'next'})
        return {'status': 'ok', 'action': 'next_screen'}

    elif command == 'prev_screen':
        logger.info('Previous screen')
        set_backlight(True)
        await _forward_to_router('navigate', {'page': 'previous'})
        return {'status': 'ok', 'action': 'prev_screen'}

    elif command == 'show_camera':
        cameras = normalize_show_camera_cameras(params)

        if cameras:
            logger.info('Showing camera overlay: %s',
                        ', '.join(c['entity'] for c in cameras))
        else:
            # No cameras named — the overlay falls back to config.json.
            logger.info('Showing camera overlay: cameras from config')
        woke = not is_backlight_on()
        set_backlight(True)
        # After set_backlight, which clears the flag on any screen change.
        _camera_woke_screen = woke
        _camera_overlay_id += 1
        payload = {'action': 'show', 'actions': params.get('actions', {}),
                   'overlay_id': _camera_overlay_id}
        if cameras:
            payload['cameras'] = cameras
        await _forward_to_router('camera_overlay', payload)
        return {'status': 'ok', 'command': 'show_camera',
                'cameras': len(cameras)}

    elif command == 'dismiss_camera':
        logger.info('Dismissing camera overlay')
        await _forward_to_router('camera_overlay', {'action': 'hide'})
        _camera_overlay_closed()
        return {'status': 'ok', 'command': 'dismiss_camera'}

    elif command == 'camera_closed':
        # Sent by the UI when the overlay closes on the device itself
        # (GO or auto-timeout); the overlay is already hidden there. Only
        # the overlay show_camera opened last may restore the screen.
        if params.get('overlay_id') == _camera_overlay_id:
            _camera_overlay_closed()
        return {'status': 'ok', 'command': 'camera_closed'}

    elif command == 'add_menu_item':
        preset = params.get('preset')
        logger.info('Adding menu item (preset=%s)', preset)
        data = {'action': 'add'}
        if preset:
            data['preset'] = preset
        else:
            data.update({
                'title': params.get('title', 'Item'),
                'path': params.get('path', 'menu/item'),
                'after': params.get('after', 'menu/playing')
            })
        await _forward_to_router('menu_item', data)
        return {'status': 'ok', 'command': 'add_menu_item'}

    elif command == 'remove_menu_item':
        path = params.get('path')
        preset = params.get('preset')
        logger.info('Removing menu item (path=%s, preset=%s)', path, preset)
        data = {'action': 'remove'}
        if path:
            data['path'] = path
        if preset:
            data['preset'] = preset
        await _forward_to_router('menu_item', data)
        return {'status': 'ok', 'command': 'remove_menu_item'}

    elif command in ('hide_menu_item', 'show_menu_item'):
        path = params.get('path')
        action = 'hide' if command == 'hide_menu_item' else 'show'
        logger.info('%s menu item: %s', action.capitalize(), path)
        await _forward_to_router('menu_item', {'action': action, 'path': path})
        return {'status': 'ok', 'command': command}

    elif command == 'broadcast':
        # Forward an arbitrary event to UI via router WS
        evt_type = params.get('type', 'unknown')
        evt_data = params.get('data', {})
        logger.info('Broadcasting event: %s', evt_type)
        await _forward_to_router(evt_type, evt_data)
        return {'status': 'ok', 'command': 'broadcast', 'event_type': evt_type}

    else:
        return {'status': 'error', 'message': f'Unknown command: {command}'}


async def handle_webhook(request):
    """Handle incoming webhook requests from Home Assistant (HTTP)."""
    # Handle CORS preflight
    if request.method == 'OPTIONS':
        return web.Response(headers={
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        })

    try:
        data = await request.json()
        logger.info('Webhook received: %s', data)

        result = await process_command(data)

        status_code = 400 if result.get('status') == 'error' else 200
        response = web.json_response(result, status=status_code)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response

    except json.JSONDecodeError:
        response = web.json_response({'status': 'error', 'message': 'Invalid JSON'}, status=400)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response
    except Exception as e:
        logger.error('Webhook error: %s', e)
        response = web.json_response({'status': 'error', 'message': str(e)}, status=500)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response


async def handle_mqtt_command(data: dict):
    """Handle incoming commands via MQTT (fire-and-forget, no response needed)."""
    logger.info('MQTT command received: %s', data)
    try:
        await process_command(data)
    except Exception as e:
        logger.error('MQTT command error: %s', e)

async def handle_health(request):
    """Health check endpoint."""
    return web.json_response({
        'status': 'ok',
        'service': 'beo-input',
        'screen': 'on' if is_backlight_on() else 'off',
        'hid_connected': dev is not None,
    })

async def handle_info(request):
    """GET /info — device info (IP, hostname, telemetry state) for UI use."""
    return web.json_response(
        {
            'ip_address': _get_device_ip(),
            'hostname': subprocess.run(['hostname'], capture_output=True, text=True).stdout.strip(),
            'telemetry': not os.path.isfile(os.path.join(BS5C_BASE_PATH, 'NO_TELEMETRY')),
        },
        headers={'Access-Control-Allow-Origin': '*'},
    )

async def handle_led(request):
    """Quick LED control for visual feedback. GET /led?mode=pulse|on|off|blink"""
    mode = request.query.get('mode', 'pulse')

    if mode == 'pulse':
        # Quick pulse: on then off after 100ms
        set_led('on')
        asyncio.get_running_loop().call_later(0.1, lambda: set_led('off'))
    else:
        set_led(mode)

    return web.Response(text='ok')

async def handle_forward(request):
    """Forward event to Home Assistant via configured transport (webhook/MQTT/both)."""
    # Handle CORS preflight
    if request.method == 'OPTIONS':
        return web.Response(headers={
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'POST, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        })

    try:
        data = await request.json()
        logger.info('Forwarding via transport (%s): %s', transport.mode, data)

        await transport.send_event(data)

        response = web.json_response({'status': 'forwarded', 'transport': transport.mode})
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response

    except json.JSONDecodeError:
        response = web.json_response({'status': 'error', 'message': 'Invalid JSON'}, status=400)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response
    except Exception as e:
        logger.error('Forward error: %s', e)
        response = web.json_response({'status': 'error', 'message': str(e)}, status=500)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response

# Own logos per media_player source, e.g. web/assets/sources/kpn-tv.png for
# source "KPN TV". A TV (LG webOS, Samsung, ...) reports the HDMI input or
# app as `source` with no artwork, or only a small app icon; a logo here
# takes precedence.
SOURCE_LOGO_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               '..', 'web', 'assets', 'sources')
SOURCE_LOGO_EXTS = ('png', 'svg', 'jpg', 'webp')


def source_logo_slug(name: str) -> str:
    """'Pathé Thuis' -> 'pathe-thuis'."""
    ascii_name = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9]+', '-', ascii_name.lower()).strip('-')


def find_source_logo(source: str, logo_dir: str = None):
    """URL path of the logo for a media_player source, or None."""
    slug = source_logo_slug(source or '')
    if not slug:
        return None
    logo_dir = logo_dir or SOURCE_LOGO_DIR
    for ext in SOURCE_LOGO_EXTS:
        if os.path.isfile(os.path.join(logo_dir, f'{slug}.{ext}')):
            return f'/assets/sources/{slug}.{ext}'
    return None


def showing_from_state(data: dict, ha_url: str, logo_dir: str = None) -> dict:
    """Turn an HA media_player state into the SHOWING view's payload."""
    attrs = data.get('attributes', {})
    source = attrs.get('source') or ''
    result = {
        'title': attrs.get('media_title', '—'),
        # Apple TV reports app_name; TVs usually only report source.
        'app_name': attrs.get('app_name') or source or '—',
        'friendly_name': attrs.get('friendly_name', '—'),
        'artwork': attrs.get('entity_picture', ''),
        'state': data.get('state', 'unknown')
    }
    # Prepend HA URL to artwork if relative
    if result['artwork'] and not result['artwork'].startswith('http'):
        result['artwork'] = f'{ha_url}{result["artwork"]}'
    logo = find_source_logo(source, logo_dir)
    if logo:
        result['artwork'] = logo
    return result


async def handle_appletv(request):
    """Fetch Apple TV media info from Home Assistant."""
    # Handle CORS preflight
    if request.method == 'OPTIONS':
        return web.Response(headers={
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        })

    ha_url = cfg("home_assistant", "url", default="http://homeassistant.local:8123")
    ha_token = os.getenv('HA_TOKEN', '')
    entity_id = cfg("showing", "entity_id")
    if not entity_id:
        response = web.json_response({'error': 'showing.entity_id not configured', 'title': '—', 'app_name': '—', 'friendly_name': '—', 'artwork': '', 'state': 'error'})
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response

    try:
        session = await get_http_session()
        headers = {'Authorization': f'Bearer {ha_token}'} if ha_token else {}
        async with session.get(f'{ha_url}/api/states/{entity_id}', headers=headers) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    response = web.json_response(showing_from_state(data, ha_url))
                else:
                    response = web.json_response({'error': 'Failed to fetch', 'title': '—', 'app_name': '—', 'friendly_name': '—', 'artwork': '', 'state': 'unavailable'}, status=resp.status)
                response.headers['Access-Control-Allow-Origin'] = '*'
                return response
    except Exception as e:
        logger.error('Apple TV error: %s', e)
        response = web.json_response({'error': str(e), 'title': '—', 'app_name': '—', 'friendly_name': '—', 'artwork': '', 'state': 'error'})
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response

async def handle_people(request):
    """Fetch all person.* entities from Home Assistant."""
    # Handle CORS preflight
    if request.method == 'OPTIONS':
        return web.Response(headers={
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        })

    ha_url = cfg("home_assistant", "url", default="http://homeassistant.local:8123")
    ha_token = os.getenv('HA_TOKEN', '')

    # No HA token means Home Assistant was never configured — don't probe
    # (the system page polls this every 30s, which on an HA-less device
    # produced an error log line every cycle, forever).
    if not ha_token:
        response = web.json_response([])
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response

    try:
        session = await get_http_session()
        headers = {'Authorization': f'Bearer {ha_token}'} if ha_token else {}
        async with session.get(f'{ha_url}/api/states', headers=headers) as resp:
                if resp.status == 200:
                    all_states = await resp.json()
                    # Filter for person.* entities, excluding system users
                    excluded_users = {'person.mqtt', 'person.ha_user', 'person.ha-user'}
                    people = []
                    for entity in all_states:
                        entity_id = entity.get('entity_id', '')
                        if entity_id.startswith('person.') and entity_id not in excluded_users:
                            attrs = entity.get('attributes', {})
                            entity_picture = attrs.get('entity_picture', '')
                            # Prepend HA URL to picture if relative
                            if entity_picture and not entity_picture.startswith('http'):
                                entity_picture = f'{ha_url}{entity_picture}'
                            people.append({
                                'entity_id': entity_id,
                                'friendly_name': attrs.get('friendly_name', entity_id.replace('person.', '').title()),
                                'state': entity.get('state', 'unknown'),
                                'entity_picture': entity_picture
                            })
                    response = web.json_response(people)
                else:
                    response = web.json_response({'error': 'Failed to fetch'}, status=resp.status)
                response.headers['Access-Control-Allow-Origin'] = '*'
                return response
    except Exception as e:
        logger.error('People error: %s', e)
        response = web.json_response({'error': str(e)})
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response

async def handle_ha_panel(request):
    """Resolve the entities listed in home_assistant.panel for the HOME view.

    One bulk /api/states call rather than one request per entity: a house
    typically exposes a few thousand entities, and a handful of sequential
    round trips across the network costs more than fetching once and
    filtering here.

    Entities are returned in the order they are configured — the view renders
    them as listed, not in whatever order Home Assistant answers.
    """
    if request.method == 'OPTIONS':
        return web.Response(headers={
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        })

    panel = cfg("home_assistant", "panel", default=[]) or []
    ha_url = cfg("home_assistant", "url", default="http://homeassistant.local:8123")
    ha_token = os.getenv('HA_TOKEN', '')

    # Nothing configured, or HA was never set up: answer without probing,
    # so the view can say which and the log stays quiet.
    if not panel:
        response = web.json_response([])
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response
    if not ha_token:
        response = web.json_response({'error': 'no_token'}, status=503)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response

    wanted = {}
    for item in panel:
        if isinstance(item, str):
            wanted.setdefault(item, {})
        elif isinstance(item, dict) and item.get('entity'):
            wanted.setdefault(item['entity'], item)

    try:
        session = await get_http_session()
        headers = {'Authorization': f'Bearer {ha_token}'}
        async with session.get(f'{ha_url}/api/states', headers=headers) as resp:
            if resp.status != 200:
                response = web.json_response(
                    {'error': f'Home Assistant returned {resp.status}'},
                    status=resp.status)
                response.headers['Access-Control-Allow-Origin'] = '*'
                return response
            all_states = await resp.json()
    except Exception as e:
        logger.error('HA panel error: %s', e)
        response = web.json_response({'error': str(e)}, status=502)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response

    by_id = {e.get('entity_id'): e for e in all_states}
    result = []
    for entity_id, conf in wanted.items():
        entity = by_id.get(entity_id)
        attrs = (entity or {}).get('attributes', {})
        # A missing entity is reported rather than dropped: a silently short
        # list hides a typo in the config, which is the likeliest cause.
        result.append({
            'entity_id': entity_id,
            'label': conf.get('label') or attrs.get('friendly_name') or entity_id,
            'state': entity.get('state', 'unknown') if entity else 'unavailable',
            'unit': attrs.get('unit_of_measurement', ''),
            'icon': conf.get('icon', ''),
            'available': entity is not None,
        })

    response = web.json_response(result)
    response.headers['Access-Control-Allow-Origin'] = '*'
    return response

async def handle_bt_remotes(request):
    """Get paired Bluetooth remotes."""
    # Handle CORS preflight
    if request.method == 'OPTIONS':
        return web.Response(headers={
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': 'GET, OPTIONS',
            'Access-Control-Allow-Headers': 'Content-Type',
        })

    try:
        remotes = await asyncio.get_running_loop().run_in_executor(None, get_bt_remotes)
        response = web.json_response(remotes)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response
    except Exception as e:
        logger.error('BT remotes error: %s', e)
        response = web.json_response({'error': str(e)}, status=500)
        response.headers['Access-Control-Allow-Origin'] = '*'
        return response

async def handler(ws, path=None):
    clients.add(ws)
    # Ask router to re-probe all sources so menu items are up-to-date for this new client
    _background_tasks.spawn(_notify_sources_resync(), name="notify_sources_resync")
    recv_task = asyncio.create_task(receive_commands(ws))
    try:
        await ws.wait_closed()
    finally:
        recv_task.cancel()
        clients.remove(ws)
        await stop_log_stream(ws)  # Clean up any active log streams


async def _notify_sources_resync():
    """Ask router to re-probe all sources (handles any service that restarted)."""
    try:
        session = await get_http_session()
        async with session.post(ROUTER_RESYNC,
                                timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status == 200:
                data = await resp.json()
                resynced = data.get('resynced', [])
                if resynced:
                    logger.info('Sources resynced for new client: %s', resynced)
    except Exception as e:
        logger.debug('Source resync skipped (router not reachable): %s', e)

async def broadcast(msg: str):
    if not clients:
        return
    await asyncio.gather(
        *(ws.send(msg) for ws in clients),
        return_exceptions=True
    )

async def receive_commands(ws):
    async for raw in ws:
        try:
            msg = json.loads(raw)
            logger.debug('WS received: %s', msg)

            # Handle hardware commands
            if msg.get('type') != 'command':
                continue

            cmd    = msg.get('command')
            params = msg.get('params', {})
            if cmd == 'click':
                do_click()
            elif cmd == 'led':
                set_led(params.get('mode','on'))
            elif cmd == 'backlight':
                set_backlight(bool(params.get('on',True)))
            elif cmd == 'get_logs':
                service = params.get('service', 'beo-input')
                lines = params.get('lines', 100)
                logs = await asyncio.get_running_loop().run_in_executor(
                    None, get_service_logs, service, lines)
                await ws.send(json.dumps({'type': 'logs', 'service': service, 'logs': logs}))
            elif cmd == 'start_log_stream':
                await start_log_stream(ws, params.get('service', 'beo-masterlink'))
            elif cmd == 'stop_log_stream':
                await stop_log_stream(ws)
            elif cmd == 'get_system_info':
                info = await asyncio.get_running_loop().run_in_executor(
                    None, get_system_info)
                await ws.send(json.dumps({'type': 'system_info', **info}))
            elif cmd == 'get_network_status':
                net = await asyncio.get_running_loop().run_in_executor(None, get_network_status)
                await ws.send(json.dumps({'type': 'network_status', **net}))
            elif cmd == 'restart_service':
                await restart_service(params.get('action', ''))
            elif cmd == 'refresh_playlists':
                await refresh_spotify_playlists(ws)
            elif cmd == 'get_bt_remotes':
                remotes = await asyncio.get_running_loop().run_in_executor(None, get_bt_remotes)
                await ws.send(json.dumps({'type': 'bt_remotes', 'remotes': remotes}))
            elif cmd == 'start_bt_pairing':
                result = await start_bt_pairing()
                await ws.send(json.dumps({'type': 'bt_pairing', **result}))
        except Exception as e:
            logger.error('WebSocket error: %s', e)

# ——— HID parse & broadcast loop ———

def parse_report(rep: list, loop=None):
    global last_power_press_time, power_button_state, power_button_pressed_at
    if len(rep) < 4:
        logger.warning("Truncated HID report (%d bytes), ignoring", len(rep))
        return None, None, None, None
    nav_evt = vol_evt = btn_evt = None
    laser_pos = rep[2]

    if rep[0] != 0:
        d = rep[0]
        nav_evt = {
            'direction': 'clock' if d < 0x80 else 'counter',
            'speed':     d if d < 0x80 else 256-d
        }
    if rep[1] != 0:
        d = rep[1]
        vol_evt = {
            'direction': 'clock' if d < 0x80 else 'counter',
            'speed':     d if d < 0x80 else 256-d
        }
    
    # Handle power button with state machine
    b = rep[3]
    is_power_pressed = (b & 0x80) != 0  # Check if power bit is set
    
    # Only create button events for non-power buttons
    if b in BTN_MAP and b != 0x80:
        btn_evt = {'button': BTN_MAP[b]}
    
    # State machine for power button
    if is_power_pressed:
        # Button is pressed
        if power_button_state == 0:  # Was released before
            power_button_state = 1  # Now pressed
            power_button_pressed_at = time.time()
            logger.info("Power button pressed")
    else:
        # Button is released
        if power_button_state == 1:  # Was pressed before
            power_button_state = 0  # Now released
            held = time.time() - power_button_pressed_at if power_button_pressed_at else 0.0
            logger.info("Power button released (held %.1fs)", held)

            current_time = time.time()
            if held >= POWER_LONGPRESS_ALL_STANDBY:
                # Long-press → ALL STANDBY: screen off + local standby +
                # ML broadcast (the router handles the fan-out on 'alloff').
                logger.info("Power long-press (%.1fs) -> ALL STANDBY", held)
                do_click()
                if is_backlight_on():
                    set_backlight(False)
                try:
                    asyncio.run_coroutine_threadsafe(_send_all_standby(), loop)
                except Exception:
                    pass
                last_power_press_time = current_time
            # Check debounce time
            elif current_time - last_power_press_time > POWER_DEBOUNCE_TIME:
                logger.info("Power button action triggered")
                toggle_backlight()
                do_click()
                # Screen off: pause what plays here, power off the speakers
                # (they power on via playback)
                if not is_backlight_on():
                    try:
                        asyncio.run_coroutine_threadsafe(_standby_press_off(), loop)
                    except Exception:
                        pass
                last_power_press_time = current_time
                # Create button event for power button release
                btn_evt = {'button': 'power'}
            else:
                logger.debug("Power button debounced (pressed too soon)")

    return nav_evt, vol_evt, btn_evt, laser_pos

async def _send_all_standby():
    """Forward an 'alloff' event to the router (long-press power).

    The router does the local standby (player stop, output power off,
    screen off), broadcasts STANDBY on the ML bus, and falls through to
    HA so automations can react too.
    """
    try:
        s = await get_http_session()
        await s.post(ROUTER_EVENT, json={
            'device_name': 'BeoSound5c',
            'source': 'input',
            'action': 'alloff',
            'device_type': 'All',
            'count': 1,
        }, timeout=aiohttp.ClientTimeout(total=2))
    except Exception as e:
        logger.warning('All-standby forward failed: %s', e)


async def _standby_press_off():
    """Short press turned the screen off: pause the music, then the speakers."""
    await _output_power(ROUTER_PAUSE_LOCAL)
    await _output_power(ROUTER_OUTPUT_OFF)

async def _output_power(url):
    """Fire-and-forget call to router output power endpoint."""
    try:
        s = await get_http_session()
        await s.post(url, timeout=aiohttp.ClientTimeout(total=2))
    except Exception:
        pass

_hid_alive = True   # cleared when scan_loop thread dies

HID_RETRY_INTERVAL = 3  # seconds between device scan retries

def input_wakes(nav_evt, vol_evt, btn_evt, laser_pos):
    """Return why this HID report should wake a dark screen, or None.

    Pure decision (apart from tracking the laser's resting position while
    the screen is off) so it can be unit-tested without hardware. The power
    button is excluded: parse_report already toggled the screen for it.
    """
    global _laser_ref_off
    if is_backlight_on():
        _laser_ref_off = None
        return None
    if nav_evt:
        return 'nav wheel'
    if vol_evt:
        return 'volume wheel'
    if btn_evt and btn_evt.get('button') != 'power':
        return f"{btn_evt['button']} button"
    if laser_pos is not None:
        if _laser_ref_off is None:
            _laser_ref_off = laser_pos
        elif abs(laser_pos - _laser_ref_off) >= LASER_WAKE_DELTA:
            return 'laser'
    return None


def wake_from_input(reason: str, loop):
    """Wake the screen the way a short power press does."""
    logger.info("%s while screen off -> wake", reason)
    set_backlight(True)
    do_click()
    try:
        asyncio.run_coroutine_threadsafe(_output_power(ROUTER_TOUCH), loop)
    except Exception:
        pass


def scan_loop(loop):
    global dev, _hid_alive

    while _hid_alive:
        # --- Try to find and open the device ---
        if dev is None:
            devices = hid.enumerate(VID, PID)
            if not devices:
                time.sleep(HID_RETRY_INTERVAL)
                continue
            try:
                d = hid.device()
                d.open(VID, PID)
                d.set_nonblocking(True)
                dev = d
                logger.info("Opened BS5 @ VID:PID=%04x:%04x", VID, PID)
                # Send current state (backlight/LED bits) to hardware on connect
                bs5_send_cmd(state_byte1)
            except Exception as e:
                logger.warning("Failed to open BS5: %s", e)
                time.sleep(HID_RETRY_INTERVAL)
                continue

        # --- Read loop (runs while device is connected) ---
        last_laser = None
        first = True
        last_probe_time = time.monotonic()
        HID_PROBE_INTERVAL = 60  # seconds between liveness probes
        try:
            while True:
                rpt = dev.read(64, timeout_ms=50)
                if rpt:
                    rep = list(rpt)
                    nav_evt, vol_evt, btn_evt, laser_pos = parse_report(rep, loop)
                    if laser_pos is None:
                        continue

                    wake_reason = input_wakes(nav_evt, vol_evt, btn_evt, laser_pos)
                    if wake_reason:
                        wake_from_input(wake_reason, loop)
                        nav_evt = vol_evt = btn_evt = None

                    for evt_type, evt in (
                        ('nav',    nav_evt),
                        ('volume', vol_evt),
                        ('button', btn_evt),
                    ):
                        if evt:
                            asyncio.run_coroutine_threadsafe(
                                broadcast(json.dumps({'type':evt_type,'data':evt})),
                                loop
                            )

                    if first or laser_pos != last_laser:
                        asyncio.run_coroutine_threadsafe(
                            broadcast(json.dumps({'type':'laser','data':{'position':laser_pos}})),
                            loop
                        )
                        last_laser, first = laser_pos, False

                # Periodic liveness probe: re-send current state to device.
                # A stale handle will throw here, triggering reconnect.
                now = time.monotonic()
                if now - last_probe_time > HID_PROBE_INTERVAL:
                    dev.write(bytes([state_byte1, 0x00]))
                    last_probe_time = now

                time.sleep(0.001)
        except Exception as e:
            logger.warning("BS5 disconnected: %s — will retry", e)
            try:
                dev.close()
            except Exception:
                pass
            dev = None
            time.sleep(HID_RETRY_INTERVAL)

    _hid_alive = False

# ——— Main & server start ———

async def main():
    # Start transport (webhook/MQTT/both for HA communication)
    transport.set_command_handler(handle_mqtt_command)
    await transport.start()
    logger.info("Transport started (mode: %s)", transport.mode)

    ws_srv = await websockets.serve(handler, '0.0.0.0', 8765)
    logger.info("WebSocket server listening on ws://0.0.0.0:8765")

    # Start HTTP webhook server
    app = web.Application()
    app.router.add_post('/webhook', handle_webhook)
    app.router.add_options('/webhook', handle_webhook)  # CORS preflight
    app.router.add_post('/forward', handle_forward)
    app.router.add_options('/forward', handle_forward)  # CORS preflight
    app.router.add_get('/appletv', handle_appletv)
    app.router.add_options('/appletv', handle_appletv)  # CORS preflight
    app.router.add_get('/people', handle_people)
    app.router.add_options('/people', handle_people)  # CORS preflight
    app.router.add_get('/ha/panel', handle_ha_panel)
    app.router.add_options('/ha/panel', handle_ha_panel)  # CORS preflight
    app.router.add_get('/health', handle_health)
    app.router.add_get('/info', handle_info)
    app.router.add_get('/led', handle_led)
    app.router.add_get('/bt/remotes', handle_bt_remotes)
    app.router.add_options('/bt/remotes', handle_bt_remotes)  # CORS preflight
    app.router.add_get('/camera/stream', handle_camera_stream)
    app.router.add_get('/camera/snapshot', handle_camera_snapshot)
    app.router.add_get('/update/check', handle_update_check)
    app.router.add_post('/update/run', handle_update_run)
    app.router.add_options('/update/run', handle_update_run)
    app.router.add_get('/qrcode', handle_qrcode)
    app.router.add_get('/discover/sonos', handle_discover_sonos)
    app.router.add_get('/discover/bluesound', handle_discover_bluesound)
    app.router.add_get('/discover/heos', handle_discover_heos)
    app.router.add_get('/discover/wiim', handle_discover_wiim)
    app.router.add_get('/discover/mozart', handle_discover_bno)
    app.router.add_get('/discover/ase', handle_discover_bno)
    app.router.add_get('/discover/ha', handle_discover_ha)
    app.router.add_post('/config/test-ha', handle_ha_test)
    app.router.add_options('/config/test-ha', handle_ha_test)
    app.router.add_post('/config', handle_config_save)
    app.router.add_options('/config', handle_config_save)
    app.router.add_get('/config/line-in-picture', handle_line_in_picture)
    app.router.add_post('/config/line-in-picture', handle_line_in_picture)
    app.router.add_options('/config/line-in-picture', handle_line_in_picture)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    http_site = web.TCPSite(runner, '0.0.0.0', 8767)
    await http_site.start()
    logger.info("HTTP webhook server listening on http://0.0.0.0:8767")

    # Start HID scanning thread
    threading.Thread(target=scan_loop, args=(asyncio.get_running_loop(),), daemon=True).start()

    # Turn screen on at startup so the display is always visible after boot
    set_backlight(True)

    # Startup beacon (fire-and-forget, opt-out via NO_TELEMETRY file)
    asyncio.create_task(send_beacon(BS5C_BASE_PATH))

    # Start systemd watchdog heartbeat
    asyncio.create_task(watchdog_loop())

    # Event-loop lag detector
    loop_monitor = LoopMonitor().start()

    try:
        # Wait for server to close
        await ws_srv.wait_closed()
    finally:
        await loop_monitor.stop()
        await _background_tasks.cancel_all()
        await transport.stop()
        if _http_session and not _http_session.closed:
            await _http_session.close()

if __name__ == '__main__':
    asyncio.run(main())
