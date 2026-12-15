/**
 * The line around the wheel on PLAYING: it doesn't run backwards.
 *
 * Run with: node --test tests/unit/js/test_progress_orbit.js
 */
const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(path.join(__dirname, '../../../web/js/elapsed.js'), 'utf8');

function setup() {
    let now = 100000, timers = [], id = 0;
    const seen = [], listeners = {};
    const player = { supported: true, position_ms: 60000, duration_ms: 240000, state: 'playing' };
    const classes = new Set();
    const orbit = { dataset: {}, classList: { toggle: (c, on) => on ? classes.add(c) : classes.delete(c) },
        style: { setProperty: (n, v) => seen.push(+v) } };
    const add = (fn, ms, every) => { timers.push({ id: ++id, at: now + ms, fn, every }); return id; };
    const window = {};
    vm.runInContext(SRC, vm.createContext({
        window, performance: { now: () => now }, getServiceUrl: () => 'http://x',
        fetch: async () => ({ ok: true, json: async () => ({ ...player }) }),
        setInterval: (fn, ms) => add(fn, ms, ms), setTimeout: (fn, ms) => add(fn, ms),
        clearInterval: (t) => { timers = timers.filter(x => x.id !== t); },
        clearTimeout: (t) => { timers = timers.filter(x => x.id !== t); },
        CustomEvent: class {},
        document: { getElementById: () => null, dispatchEvent() {}, querySelector: () => null,
            querySelectorAll: (s) => s === '.progress-orbit' ? [orbit] : [],
            addEventListener: (n, f) => { listeners[n] = f; } },
    }));
    const settle = async () => { for (let i = 0; i < 4; i++) await new Promise(r => setImmediate(r)); };
    return { player, seen, clock: window.ElapsedTime, visible: () => classes.has('has-time'), settle,
        at: () => seen[seen.length - 1] * player.duration_ms,
        state: (state) => listeners['bs5c:media-update']({ detail: { data: { state } } }),
        backwards: () => seen.some((v, i) => i && v < seen[i - 1]),
        async run(ms, { moving = true } = {}) {
            for (let end = now + ms; now < end;) {
                now += 50;
                if (moving) player.position_ms += 50;
                for (const t of timers.filter(x => x.at <= now)) {
                    if (t.every) t.at += t.every; else timers = timers.filter(x => x !== t);
                    t.fn();
                }
                await settle();
            }
        } };
}

describe('the progress line', () => {
    it('starts where the track is', async () => {
        const s = setup();
        s.clock.start(); await s.settle();
        assert.ok(Math.abs(s.seen[0] * 240000 - 60000) < 50);
        await s.run(12000);
        assert.ok(!s.backwards() && Math.abs(s.at() - s.player.position_ms) < 250);
    });
    it('stops at once when paused, without stepping back', async () => {
        const s = setup();
        s.clock.start(); await s.settle(); await s.run(6200);
        s.player.state = 'paused'; s.state('paused');
        const stopped = s.at();
        await s.run(8000, { moving: false });
        assert.ok(!s.backwards() && Math.abs(s.at() - stopped) < 250);
    });
    it('waits for a player that reports slightly less', async () => {
        const s = setup();
        s.clock.start(); await s.settle(); await s.run(3000);
        s.player.position_ms -= 1200;
        await s.run(9000);
        assert.ok(!s.backwards() && Math.abs(s.at() - s.player.position_ms) < 250);
    });
    it('follows a real seek back', async () => {
        const s = setup();
        s.clock.start(); await s.settle(); await s.run(3000);
        s.player.position_ms = 10000;
        await s.run(6000);
        assert.ok(Math.abs(s.at() - s.player.position_ms) < 250);
    });
    it('fades out between tracks and comes back at the new start', async () => {
        const s = setup();
        s.clock.start(); await s.settle(); await s.run(3000);
        s.player.position_ms = 0;
        s.clock.reset(); s.clock.reset();
        assert.equal(s.visible(), false);
        const drawn = s.seen.length;
        await s.run(300);
        assert.equal(s.visible(), false);
        assert.equal(s.seen.length, drawn);
        await s.run(400);
        assert.equal(s.visible(), true);
        assert.ok(s.at() < 1000);
    });
    it("doesn't show the old track's position for the new one", async () => {
        const s = setup();
        s.clock.start(); await s.settle(); await s.run(3000);
        s.clock.reset();
        await s.run(700);
        assert.equal(s.visible(), false);
        s.player.position_ms = 700;
        await s.run(600);
        assert.ok(s.visible() && s.at() < 2000);
    });
});
