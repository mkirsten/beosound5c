/**
 * The elapsed time on the PLAYING view.
 *
 * Two clocks, deliberately. The player is asked where it is every few
 * seconds, and between those answers the wall clock carries the number
 * forward. Asking once a second would be a request a second for a digit
 * that is entirely predictable in between; never asking would let drift and
 * seeks go unnoticed. This way the display ticks every second and the truth
 * arrives often enough that a seek shows up almost at once.
 *
 * It is not part of the media broadcast for the same reason: metadata
 * changes at track boundaries, a position changes always, and pushing it
 * would mean a message a second to every connected browser whether or not
 * any of them has a clock on screen.
 *
 * Nothing here runs unless PLAYING is mounted. See media-manager.js.
 */
(function () {
    'use strict';

    const POLL_MS = 5000;     // how often the player is actually asked
    const TICK_MS = 1000;     // how often the digits are redrawn

    let pollTimer = null, tickTimer = null;
    let known = null;         // { positionMs, durationMs, atWallClock, playing }
    // Whether this player can report a position at all. Only then does the
    // row reserve its height; a Sonos never can, and must not get an empty
    // row with the track text pushed up above it.
    let supported = false;

    // The track text appears in three places: the normal panel, the
    // immersive overlay, and the canvas panel's mirror of that overlay
    // drawn over a video. The first two are written here; the mirror is a
    // clone and picks the row up when canvas-panel re-syncs it.
    function rows() {
        return [
            document.getElementById('media-time'),
            document.querySelector('.immersive-info-time'),
        ].filter(Boolean);
    }

    function fmt(ms) {
        const total = Math.max(0, Math.round(ms / 1000));
        const m = Math.floor(total / 60);
        return `${m}:${String(total % 60).padStart(2, '0')}`;
    }

    function playerUrl(path) {
        return getServiceUrl('playerUrl', 8766) + path;
    }

    async function ask(url) {
        const r = await fetch(url, { cache: 'no-store' });
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        return r.json();
    }

    // Spotify Connect plays on a device the player service can't see, so
    // when the player has no answer the Spotify source may.
    async function askPosition() {
        let d = null, failure = null;
        try { d = await ask(playerUrl('/player/position')); } catch (e) { failure = e; }
        if (!d?.supported && window.uiStore?.activeSource === 'spotify') {
            try { return await ask(getServiceUrl('spotifyServiceUrl', 8771) + '/position'); }
            catch (e) { /* keep the player's answer */ }
        }
        if (failure) throw failure;
        return d;
    }

    async function poll() {
        try {
            const d = await askPosition();
            // Stopped while this was in flight: don't bring the clock back.
            if (!pollTimer) return;
            supported = !!d.supported;
            if (!d.supported || !d.duration_ms) { known = null; return; }
            known = {
                positionMs: d.position_ms,
                durationMs: d.duration_ms,
                atWallClock: performance.now(),
                // Paused time must not keep running, and the player is the
                // one that knows: the body class lags a broadcast behind.
                playing: d.state === 'playing',
            };
        } catch (e) {
            // A player that is down or does not answer leaves the row
            // blank rather than frozen on a stale number.
            known = null;
        }
    }

    // Where the track is right now, or null if nobody knows.
    function position() {
        if (!known) return null;
        const drift = known.playing ? performance.now() - known.atWallClock : 0;
        return {
            positionMs: Math.min(known.positionMs + drift, known.durationMs),
            durationMs: known.durationMs,
            playing: known.playing,
        };
    }

    function tick() {
        const nodes = rows();
        if (!nodes.length) return;
        let text = '', show = false;
        const at = position();
        if (at) {
            text = `${fmt(at.positionMs)} / ${fmt(at.durationMs)}`;
            show = true;
        }
        let changed = false;
        for (const node of nodes) {
            if (node.textContent !== text) { node.textContent = text; changed = true; }
            node.classList.toggle('has-time', show);
            node.classList.toggle('time-supported', supported);
        }
        // Anything copying this text — the canvas panel over a video — took
        // its copy at mount time and has no way to know the string moved on. Announced rather than called, so
        // the clock does not have to know who is listening. Only on a real
        // change: re-laying a mirror out every second would be work for
        // nothing, and a paused track changes nothing at all.
        if (changed) {
            document.dispatchEvent(new CustomEvent('bs5c:now-playing-text'));
        }
    }

    function start() {
        if (pollTimer) return;
        poll().then(tick);
        pollTimer = setInterval(() => poll().then(tick), POLL_MS);
        tickTimer = setInterval(tick, TICK_MS);
    }

    function stop() {
        clearInterval(pollTimer); pollTimer = null;
        clearInterval(tickTimer); tickTimer = null;
        known = null;
        supported = false;
        for (const node of rows()) {
            node.classList.remove('has-time', 'time-supported');
            node.textContent = '';
        }
    }

    // A track change resets the count without waiting for the next poll,
    // so the old track's elapsed time is never shown against the new one.
    function reset() {
        known = null;
        if (pollTimer) poll().then(tick);
    }

    const api = { start, stop, reset, fmt, position,
                  _set: (k) => { known = k; }, _tick: tick };

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;          // Node.js environment (unit tests)
    } else {
        window.ElapsedTime = api;
    }
})();
