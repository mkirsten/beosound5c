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

    // The line around the wheel: on the PLAYING view and over a music video.
    const PROGRESS_ORBIT = `
        <svg class="progress-orbit" width="200" height="576" viewBox="834 96 200 576" aria-hidden="true">
            <defs><linearGradient id="orbitGradient" gradientUnits="userSpaceOnUse" x1="0" y1="652" x2="0" y2="116">
                <stop offset="0" stop-color="rgb(var(--ink-rgb))" stop-opacity="0.2"/>
                <stop offset="1" stop-color="rgb(var(--ink-rgb))"/>
            </linearGradient></defs>
            <path d="M1003 652A304 304 0 0 1 1003 116"/>
            <path class="progress-orbit-done" d="M1003 652A304 304 0 0 1 1003 116" pathLength="1"/>
        </svg>`;

    const POLL_MS = 5000;     // how often the player is actually asked
    const TICK_MS = 1000;     // how often the digits are redrawn

    const DRAW_MS = 100;      // how often the orbit is redrawn: well under a pixel a step
    const CHANGE_MS = 400;    // the orbit fades out this long between tracks
    const CORRECTION_MS = 2500; // a step back smaller than this isn't a seek: wait instead
    const STALE_RETRY_MS = 400, STALE_RETRIES = 5;

    let pollTimer = null, tickTimer = null, drawTimer = null, staleTimer = null;
    let shownMs = null;       // where the orbit is, to keep it from stepping back
    let quietUntil = -Infinity;
    let previous = null;      // where the last track was: { positionMs, at }
    let staleTries = 0;
    let previewMs = null;     // where the wheel is, before the music follows
    let landing = null;       // just moved to: { positionMs, at }
    const LANDING_MS = 2500;  // a reading from before the move isn't news
    let asked = 0;            // answers to older questions are dropped
    let known = null;         // { positionMs, durationMs, atWallClock, playing }
    // Whether this player can report a position at all. Only then does the
    // row reserve its height; a Sonos never can, and must not get an empty
    // row with the track text pushed up above it.
    let supported = false;

    // The time appears in three places: the normal panel, the immersive
    // overlay and the text over a video.
    function rows() {
        return [
            document.getElementById('media-time'),
            document.querySelector('.immersive-info-time'),
            document.querySelector('.canvas-time'),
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
        const question = ++asked;
        try {
            const d = await askPosition();
            // Stopped while this was in flight: don't bring the clock back.
            if (!pollTimer || question !== asked) return;
            // Just after a track change a player may still give the old
            // track's position.
            if (previous) {
                const old = previous.positionMs + performance.now() - previous.at;
                if (d.supported && old > 5000 && Math.abs(d.position_ms - old) < 3000
                        && staleTries++ < STALE_RETRIES) {
                    clearTimeout(staleTimer);
                    staleTimer = setTimeout(() => { if (pollTimer) poll().then(tick); }, STALE_RETRY_MS);
                    return;
                }
                previous = null;
            }
            if (landing) {
                const since = performance.now() - landing.at;
                const expected = landing.positionMs + (d.state === 'playing' ? since : 0);
                if (since < LANDING_MS && Math.abs(d.position_ms - expected) > 3000) return;
                landing = null;
            }
            supported = !!d.supported;
            if (!d.supported || !d.duration_ms) { known = null; return; }
            known = {
                positionMs: d.position_ms,
                durationMs: d.duration_ms,
                atWallClock: performance.now(),
                // Paused time must not keep running, and the player is the
                // one that knows: the body class lags a broadcast behind.
                playing: d.state === 'playing',
                seekable: d.seekable === true,
            };
        } catch (e) {
            // A player that is down or does not answer leaves the row
            // blank rather than frozen on a stale number.
            if (question === asked) known = null;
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
            seekable: !!known.seekable,
        };
    }

    function tick() {
        draw();
        const nodes = rows();
        if (!nodes.length) return;
        let text = '', show = false;
        const at = position();
        if (at) {
            text = `${fmt(previewMs ?? at.positionMs)} / ${fmt(at.durationMs)}`;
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

    // The line around the wheel. Drawn from the clock, not animated between
    // readings: an animation runs backwards when the next track starts.
    function draw() {
        const orbits = [...(document.querySelectorAll?.('.progress-orbit') || [])];
        if (!orbits.length) return;
        const at = performance.now() < quietUntil ? null : position();
        for (const orbit of orbits) orbit.classList.toggle('has-time', !!at);
        if (!at) return;          // fading out: it stays where it was
        const back = shownMs === null ? 0 : shownMs - at.positionMs;
        if (previewMs !== null) shownMs = previewMs;
        else if (!(back > 0 && back < CORRECTION_MS)) shownMs = at.positionMs;
        const share = Math.min(1, shownMs / at.durationMs).toFixed(5);
        for (const orbit of orbits) {
            if (orbit.dataset.at === share) continue;
            orbit.dataset.at = share;
            orbit.style.setProperty('--at', share);
        }
    }

    // Paused or resumed: the next reading may be seconds away, and running on
    // until then would mean stepping back.
    function noteState(state) {
        const playing = state === 'playing' || state === 'TRANSITIONING';
        const at = position();
        if (!at || at.playing === playing) return;
        known = { ...known, positionMs: at.positionMs, atWallClock: performance.now(), playing };
        tick();
        if (pollTimer) poll().then(tick);
    }

    // The wheel shows where it would go (null: no more).
    function preview(ms) {
        previewMs = ms;
        if (ms === null) shownMs = null;
        tick();
    }

    // The music was sent there.
    function landed(ms) {
        previewMs = shownMs = null;
        if (known) known = { ...known, positionMs: ms, atWallClock: performance.now() };
        landing = { positionMs: ms, at: performance.now() };
        asked++;              // drop answers that are on their way
        tick();
    }

    // But it didn't go.
    function refused() {
        landing = shownMs = null;
        if (pollTimer) poll().then(tick);
    }

    // The user just paused, resumed or skipped: don't wait for the next poll.
    function checkSoon() {
        for (const ms of [250, 800, 2000]) {
            setTimeout(() => { if (pollTimer) poll().then(tick); }, ms);
        }
    }

    function start() {
        if (pollTimer) return;
        shownMs = null;
        drawTimer = setInterval(draw, DRAW_MS);
        poll().then(tick);
        pollTimer = setInterval(() => poll().then(tick), POLL_MS);
        tickTimer = setInterval(tick, TICK_MS);
    }

    function stop() {
        clearInterval(pollTimer); pollTimer = null;
        clearInterval(tickTimer); tickTimer = null;
        clearInterval(drawTimer); drawTimer = null;
        clearTimeout(staleTimer);
        previous = null;
        quietUntil = -Infinity;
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
        const at = position();
        // Called again while the old title fades: that is the same change.
        if (at) {
            previous = { positionMs: at.positionMs, at: performance.now() };
            staleTries = 0;
            quietUntil = performance.now() + CHANGE_MS;
        }
        known = null;
        shownMs = previewMs = landing = null;
        draw();
        if (pollTimer) poll().then(tick);
    }

    document.addEventListener?.('bs5c:media-update', (e) => noteState(e.detail?.data?.state));

    const api = { start, stop, reset, fmt, position, noteState, checkSoon, preview, landed, refused,
                  _set: (k) => { known = k; }, _tick: tick };

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;          // Node.js environment (unit tests)
    } else {
        window.ElapsedTime = api;
        window.PROGRESS_ORBIT = PROGRESS_ORBIT;
    }
})();
