/**
 * PLAYING goes full screen soon after the laser comes to rest, and not while
 * it is still moving.
 *
 * Run with: node --test tests/unit/js/test_immersive_settle.js
 */
const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(path.join(__dirname, '../../../web/js/immersive-mode.js'), 'utf8');

function setup({ state = 'playing', demo = false } = {}) {
    let now = 0, timers = [], id = 0;
    const handlers = {}, hidden = [];
    const uiStore = { currentRoute: 'menu/spotify', menuVisible: true, wheelPointerAngle: 180,
        mediaInfo: { state }, setMenuVisible(v) { this.menuVisible = v; hidden.push([now, v]); } };
    const window = { uiStore, AppConfig: { demo: { enabled: demo } } };
    vm.runInContext(SRC, vm.createContext({
        window, console: { log() {} }, performance: { now: () => now },
        setTimeout: (fn, ms = 0) => { timers.push({ id: ++id, at: now + ms, fn }); return id; },
        clearTimeout: (t) => { timers = timers.filter(x => x.id !== t); },
        document: { readyState: 'complete', getElementById: () => null,
            addEventListener: (n, f) => { (handlers[n] ||= []).push(f); } },
    }));
    const run = (ms) => {
        const end = now + ms;
        for (;;) {
            const t = timers.filter(x => x.at <= end).sort((a, b) => a.at - b.at)[0];
            if (!t) break;
            timers = timers.filter(x => x !== t); now = t.at; t.fn();
        }
        now = end;
    };
    const fire = (n, detail) => (handlers[n] || []).forEach(f => f({ detail }));
    run(300);
    return { uiStore, window, run, fire, hidden,
        laser: () => fire('bs5c:wheel-change'),
        arrive() {
            uiStore.currentRoute = 'menu/playing';
            fire('bs5c:view-change', { from: 'menu/spotify', to: 'menu/playing' });
        } };
}

describe('full screen after the laser rests', () => {
    it('comes 1.5 s after arriving, not 30', () => {
        const s = setup();
        s.arrive(); s.laser();
        s.run(1400); assert.equal(s.hidden.length, 0);
        s.run(400); assert.equal(s.uiStore.menuVisible, false);
    });
    it('waits while the laser keeps moving', () => {
        const s = setup();
        s.arrive();
        for (let i = 0; i < 20; i++) { s.laser(); s.run(300); }
        assert.equal(s.hidden.length, 0);
        s.run(1500); assert.equal(s.uiStore.menuVisible, false);
    });
    it('does not come while nothing is playing', () => {
        const s = setup({ state: 'paused' });
        s.arrive(); s.laser(); s.run(60000);
        assert.equal(s.hidden.length, 0);
    });
    it('follows a GO on the PLAYING view', () => {
        const s = setup({ state: 'paused' });
        s.arrive(); s.laser(); s.run(5000);
        s.window.ImmersiveMode.noteLocalPlayIntent();
        s.uiStore.mediaInfo.state = 'playing';
        s.fire('bs5c:playback-started');
        s.run(1400); assert.equal(s.hidden.length, 0);
        s.run(200); assert.equal(s.uiStore.menuVisible, false);
    });
    it('is immediate for a start from elsewhere', () => {
        const s = setup();
        s.laser(); s.window.ImmersiveMode.armEagerEntry();
        s.arrive(); s.run(250);
        assert.equal(s.uiStore.menuVisible, false);
    });
    it('keeps the long wait in the browser emulator', () => {
        const s = setup({ demo: true });
        s.arrive(); s.laser(); s.run(20000);
        assert.equal(s.hidden.length, 0);
    });
});

// ── Where the artwork lands when it settles ───────────────────────────────
//
// settle() reads a rect and writes CSS lengths. Those are the same unit only
// while js/ui-scale.js is scaling by 1, which is the device and nothing else:
// on a 16:9 receiver, where the 1024x768 composition is fitted at 0.70,
// writing the rect straight back shrank the artwork to 70% of itself the
// instant it came to rest. Measured in the emulator at 960x540, 418.6px
// across before settling and 294.6px after.

function el(rect, extra = {}) {
    const classes = new Set();
    return {
        style: {},
        offsetHeight: 0,
        classList: { add: c => classes.add(c), remove: c => classes.delete(c),
                     contains: c => classes.has(c), toggle: () => {} },
        getBoundingClientRect: () => rect,
        querySelector: () => null,
        appendChild: c => c,
        ...extra,
    };
}

/** A PLAYING view whose composition is rendered at `scale`. */
function withArtwork(scale) {
    const DESIGN_W = 1024;
    // What the artwork's zoom leaves on screen, at this scale.
    const art = el({ left: 120 + 49.3 * scale, top: 58.1 * scale,
                     width: 595.3 * scale, height: 595.3 * scale });
    const container = el({ left: 120, top: 0, width: DESIGN_W * scale,
                           height: 768 * scale },
                         { offsetWidth: DESIGN_W });
    container.querySelector = (sel) => (sel === '.media-view-artwork' ? art : el({}));

    let now = 0, timers = [], id = 0;
    const handlers = {};
    const uiStore = { currentRoute: 'menu/playing', menuVisible: true,
                      wheelPointerAngle: 180, mediaInfo: { state: 'playing' },
                      setMenuVisible(v) { this.menuVisible = v; } };
    const window = { uiStore, AppConfig: { demo: { enabled: false } } };
    vm.runInContext(SRC, vm.createContext({
        window, console: { log() {} }, performance: { now: () => now },
        setTimeout: (fn, ms = 0) => { timers.push({ id: ++id, at: now + ms, fn }); return id; },
        clearTimeout: (t) => { timers = timers.filter(x => x.id !== t); },
        requestAnimationFrame: (fn) => { timers.push({ id: ++id, at: now + 16, fn }); return id; },
        cancelAnimationFrame: (t) => { timers = timers.filter(x => x.id !== t); },
        document: { readyState: 'complete', getElementById: () => container,
                    createElement: () => el({}),
                    addEventListener: (n, f) => { (handlers[n] ||= []).push(f); } },
    }));
    const run = (ms) => {
        const end = now + ms;
        for (;;) {
            const t = timers.filter(x => x.at <= end).sort((a, b) => a.at - b.at)[0];
            if (!t) break;
            timers = timers.filter(x => x !== t); now = t.at; t.fn();
        }
        now = end;
    };
    run(300);
    window.ImmersiveMode.enter();
    run(2000);                       // past ARTWORK_MS + 50
    return { art, container, scale, px: (k) => parseFloat(art.style[k]) };
}

describe('the artwork settles where it already was', () => {
    for (const [name, scale] of [['the device, 1:1', 1],
                                 ['a 16:9 receiver, 0.70', 0.703125],
                                 ['a window larger than the design', 1.3672]]) {
        it(`does not move or resize it on ${name}`, () => {
            const s = withArtwork(scale);
            const was = s.art.getBoundingClientRect();
            // What the written lengths come to once the composition scales them.
            assert.ok(Math.abs(s.px('width') * scale - was.width) <= 1,
                `width ${s.px('width')} * ${scale} should land on ${was.width}`);
            assert.ok(Math.abs(s.px('height') * scale - was.height) <= 1);
            assert.ok(Math.abs(s.px('left') * scale + 120 - was.left) <= 1,
                `left ${s.px('left')} * ${scale} + 120 should land on ${was.left}`);
            assert.ok(Math.abs(s.px('top') * scale - was.top) <= 1);
        });
    }

    it('snaps to whole pixels on the screen, where the grid is', () => {
        const s = withArtwork(0.703125);
        const onScreen = s.px('width') * 0.703125;
        assert.ok(Math.abs(onScreen - Math.round(onScreen)) < 1e-6,
            `${onScreen} should be a whole pixel on screen`);
    });

    it('survives a container that has no width yet', () => {
        const s = withArtwork(1);
        s.container.offsetWidth = 0;
        assert.ok(Number.isFinite(s.px('width')));
    });
});
