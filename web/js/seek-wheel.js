/**
 * The wheel on full-screen PLAYING moves through the track.
 *
 * The line around the wheel and the time follow the wheel at once; the music
 * follows when it comes to rest. Nothing happens for what can't be moved
 * through: radio, a record, a player that doesn't offer it.
 */
(function () {
    'use strict';

    const REST_MS = 450;         // at rest this long: the music follows
    const MAX_STEP_MS = 15000;   // a fast spin
    const END_MS = 3000;         // not over the end, into the next track

    let target = null, timer = null, track = '';

    const trackNow = () => window.uiStore?.mediaInfo?.track_id || window.uiStore?.mediaInfo?.title || '';

    /** The wheel turned. True when it was for us: full screen on PLAYING. */
    function turn(direction, speed) {
        if (window.uiStore?.currentRoute !== 'menu/playing'
                || !(window.ImmersiveMode?.progress >= 1)) return false;
        const at = window.ElapsedTime?.position?.();
        if (!at || !at.seekable) { cancel(); return true; }
        if (target === null || track !== trackNow()) target = at.positionMs;
        track = trackNow();
        const step = Math.min(MAX_STEP_MS, 1000 + (speed || 1) * 500);
        const end = Math.max(0, at.durationMs - END_MS);
        target = Math.max(0, Math.min(end, target + (direction === 'clock' ? step : -step)));
        window.ElapsedTime.preview(target);
        clearTimeout(timer);
        timer = setTimeout(go, REST_MS);
        return true;
    }

    function cancel() {
        clearTimeout(timer);
        if (target !== null) window.ElapsedTime?.preview(null);
        target = null;
    }

    async function go() {
        const ms = Math.round(target);
        if (track !== trackNow()) { cancel(); return; }
        target = null;
        window.ElapsedTime.landed(ms);
        let ok = false;
        try {
            const resp = await fetch(`${AppConfig.routerUrl}/router/seek`, {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ position_ms: ms }),
            });
            ok = resp.ok;
        } catch (e) { /* said below */ }
        if (ok) document.dispatchEvent(new CustomEvent('bs5c:seeked'));
        else {
            console.warn('[SEEK] Refused');
            window.ElapsedTime.refused();
        }
    }

    document.addEventListener('bs5c:media-update', (e) => {
        if (e.detail?.reason === 'track_change') cancel();
    });

    window.SeekWheel = { turn };
})();
