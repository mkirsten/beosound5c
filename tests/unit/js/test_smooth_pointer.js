/**
 * The pointer moves between the laser's steps and ends exactly where the
 * laser points.
 *
 * Run with: node --test tests/unit/js/test_smooth_pointer.js
 */
const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STEP = 0.5;       // degrees the pointer moves per laser position
const FRAME = 1000 / 60;

function setup({ smooth = true } = {}) {
    let now = 0, frame = null;
    const sprite = { style: {} };
    const ctx = vm.createContext({
        console, setTimeout() {}, window: { addEventListener() {} },
        performance: { now: () => now },
        requestAnimationFrame: (fn) => { frame = fn; return 1; },
        cancelAnimationFrame: () => { frame = null; },
        AppConfig: { smoothPointer: smooth },
        arcs: { cx: 1147, cy: 387 },
        document: { addEventListener() {}, getElementById: (id) => (id === 'pointerSprite' ? sprite : null) },
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../../web/js/ui-store.js'), 'utf8'), ctx);
    const store = Object.create(vm.runInContext('UIStore', ctx).prototype);
    Object.assign(store, { menu: { radius: 1000 }, wheelPointerAngle: 180 });
    store.updatePointer();
    const shown = () => 180 + parseFloat(/rotate\(([-\d.]+)deg\)/.exec(sprite.style.transform)[1]);
    const tick = () => { now += FRAME; const f = frame; frame = null; if (f) f(now); };
    /** Move *steps* positions, one every *ms*; return the angle after each frame. */
    const sweep = (steps, ms, settle = 1500) => {
        const seen = [shown()], start = now;
        let done = 0;
        while (now - start < steps * ms + settle) {
            while (done < steps && now - start >= (done + 1) * ms) {
                store.wheelPointerAngle += STEP;
                store.updatePointer();
                done++;
            }
            tick();
            seen.push(shown());
        }
        return seen;
    };
    return { store, sprite, shown, sweep, idle: () => frame === null };
}

describe('pointer', () => {
    it('is placed at once the first time', () => {
        const { shown, sprite } = setup();
        assert.equal(shown(), 180);
        assert.equal(sprite.style.transformOrigin, '1400px 50px');
    });

    for (const ms of [16, 40, 80, 160]) {
        it(`moves between steps ${ms} ms apart, without overshoot`, () => {
            const { store, sweep, idle } = setup();
            const a = sweep(40, ms);
            const moves = a.slice(1).map((x, i) => x - a[i]);
            assert.ok(Math.min(...moves) > -1e-3, 'moved backwards');
            assert.ok(Math.max(...a) <= store.wheelPointerAngle + 1e-3, 'overshoot');
            if (ms >= 80) assert.ok(Math.max(...moves) < STEP / 2, 'still jumps');
            const moving = moves.slice(0, Math.floor(40 * ms / FRAME));
            assert.ok(moving.filter(m => m < 1e-4).length < moving.length * 0.15, 'stands still');
            assert.equal(a.at(-1), store.wheelPointerAngle);
            assert.ok(idle(), 'keeps animating at rest');
        });
    }

    it('does not trail far behind a flick', () => {
        const { store, sweep } = setup();
        const a = sweep(40, 16, 0);
        assert.ok(store.wheelPointerAngle - a.at(-1) < 3);
    });

    it('jumps with the laser when ui.smooth_pointer is off (the default)', () => {
        const { store, shown, idle } = setup({ smooth: false });
        for (let i = 0; i < 5; i++) {
            store.wheelPointerAngle += STEP;
            store.updatePointer();
            assert.equal(shown(), store.wheelPointerAngle);
            assert.ok(idle(), 'animates although smoothing is off');
        }
    });
});
