/**
 * Tests for lists that go round the wheel (ArcMath, opts.wheel), as the music services' playlists do.
 */
const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

global.window = {};
const { ArcMath } = require('../../../web/js/arc-utils.js');

const PAGE = fs.readFileSync(path.join(__dirname, '../../../web/softarc/browse-list.js'), 'utf8');
const wheel = vm.runInNewContext('(' + PAGE.match(/arc: (\{ wheel: \{.*?\} \})/)[1] + ')').wheel;
const at = (pos) => ArcMath.getItemPosition(pos, { wheel });

describe('a list round the wheel', () => {
    it('keeps every picture the same distance from the middle of the wheel', () => {
        for (let pos = -4; pos <= 4; pos += 0.1) {
            const { x, y, scale } = at(pos);
            const r = Math.hypot(x + wheel.picture * scale - wheel.x, y - wheel.y);
            assert.ok(Math.abs(r - wheel.radius) < 1e-6, `at ${pos}: ${r}`);
        }
    });

    it('keeps every card clear of the seek line and the disc (320)', () => {
        for (let pos = -4; pos <= 4; pos += 0.1) {
            const { x, y, scale } = at(pos);
            const half = 64 * scale;
            const dx = Math.max(0, wheel.x - (x + wheel.picture * scale + half));
            const dy = Math.max(0, Math.abs(y - wheel.y) - half);
            assert.ok(Math.hypot(dx, dy) > 320 + 16, `at ${pos}`);
        }
    });

    it('never lets one card onto the next', () => {
        for (let pos = -4; pos < 3; pos += 0.1) {
            const a = at(pos), b = at(pos + 1);
            assert.ok(b.y - a.y > 64 * (a.scale + b.scale) || Math.abs(pos + 0.5) > 2.6, `at ${pos}`);
        }
    });

    it('leaves the other lists as they were', () => {
        const p = ArcMath.getItemPosition(-2);
        assert.equal(p.x, 100 + 2 * 220 * 0.35);
        assert.equal(p.y, -2 * (128 * 0.7 + 20));
    });
});
