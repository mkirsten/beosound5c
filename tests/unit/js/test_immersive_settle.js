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
