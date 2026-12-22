/**
 * Tests for music video sync arithmetic (web/js/video-sync.js).
 *
 * Run with: node --test tests/unit/js/test_video_sync.js
 */

const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const sync = require('../../../web/js/video-sync.js');

const at = (positionMs, durationMs = 200_000) => ({ positionMs, durationMs, playing: true });

describe('target', () => {
    it('follows the track', () => assert.equal(sync.target(at(60_000), 201, 0), 60));
    it('applies the offset either way, never below zero', () => {
        assert.equal(sync.target(at(60_000), 201, 500), 60.5);
        assert.equal(sync.target(at(100), 201, -500), 0);
    });
    it('refuses a different edit', () => {
        assert.equal(sync.target(at(60_000), 230, 0), null);
        assert.equal(sync.target(at(60_000), 180, 0), null);
    });
    it('refuses when a position or duration is unknown', () => {
        assert.equal(sync.target(null, 200, 0), null);
        assert.equal(sync.target(at(1_000, 0), 200, 0), null);
        assert.equal(sync.target(at(1_000), NaN, 0), null);
        assert.equal(sync.target(at(1_000), Infinity, 0), null);
    });
    it('stops at the end of the video', () => assert.equal(sync.target(at(199_000), 198, 0), null));
});

describe('correction', () => {
    it('leaves a close match alone', () =>
        assert.deepEqual(sync.correction(10, 10.1), { seek: false, rate: 1 }));
    it('speeds up when behind and slows down when ahead, within limits', () => {
        assert.equal(sync.correction(10, 11.9).rate, 1.1);
        assert.equal(sync.correction(11.9, 10).rate, 0.9);
        assert.ok(Math.abs(sync.correction(10, 10.25).rate - 1.05) < 1e-9);
    });
    it('seeks when far off', () => assert.equal(sync.correction(10, 15).seek, true));
});
