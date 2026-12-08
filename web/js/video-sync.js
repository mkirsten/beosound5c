/**
 * Keeping a music video in step with the track: the arithmetic only.
 * canvas-panel.js owns the <video> element and does what this says.
 *
 * The video comes from YouTube and the audio from elsewhere, so this can
 * only work when both are the same recording. Length is the test for that:
 * a video with an added intro or a different edit runs noticeably longer or
 * shorter, and is left to play freely.
 */
(function () {
    'use strict';

    const MAX_LENGTH_DIFF_S = 4;   // further apart than this: different edit
    const CLOSE_ENOUGH_S = 0.15;   // position readings are no better than this
    const SEEK_BEYOND_S = 2;       // too far to catch up by changing speed
    const MAX_RATE_CHANGE = 0.1;

    /**
     * Where the video should be, in seconds, or null if it can't be synced.
     * pos: ElapsedTime.position(). offsetMs: positive = video further ahead.
     */
    function target(pos, videoDurationS, offsetMs) {
        if (!pos || !pos.durationMs || !Number.isFinite(videoDurationS)) return null;
        if (Math.abs(videoDurationS - pos.durationMs / 1000) > MAX_LENGTH_DIFF_S) return null;
        const t = (pos.positionMs + (offsetMs || 0)) / 1000;
        if (t >= videoDurationS) return null;
        return Math.max(0, t);
    }

    /** How to get from currentS to targetS: { seek } or { rate }. */
    function correction(currentS, targetS) {
        const behind = targetS - currentS;
        if (Math.abs(behind) > SEEK_BEYOND_S) return { seek: true, rate: 1 };
        if (Math.abs(behind) < CLOSE_ENOUGH_S) return { seek: false, rate: 1 };
        const change = Math.max(-MAX_RATE_CHANGE, Math.min(MAX_RATE_CHANGE, behind / 5));
        return { seek: false, rate: 1 + change };
    }

    const api = { target, correction };
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;          // Node.js environment (unit tests)
    } else {
        window.VideoSync = api;
    }
})();
