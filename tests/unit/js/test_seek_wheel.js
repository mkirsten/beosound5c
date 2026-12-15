/**
 * The wheel moves through the track on full-screen PLAYING.
 *
 * Run with: node --test tests/unit/js/test_seek_wheel.js
 */
const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = (n) => fs.readFileSync(path.join(__dirname, '../../../web/js', n), 'utf8');

async function setup({ progress = 1, route = 'menu/playing', seekable = true, accepts = true } = {}) {
    let now = 100000, timers = [], id = 0;
    const seeks = [], listeners = {}, drawn = [], events = [];
    const row = { textContent: '', classList: { toggle() {} } };
    const orbit = { dataset: {}, classList: { toggle() {} }, style: { setProperty: (n, v) => drawn.push(+v) } };
    const player = { supported: true, position_ms: 60000, duration_ms: 240000, state: 'playing', seekable };
    const add = (fn, ms, every) => { timers.push({ id: ++id, at: now + ms, fn, every }); return id; };
    const uiStore = { currentRoute: route, mediaInfo: { track_id: 'a' } };
    const window = { uiStore, ImmersiveMode: { progress } };
    const world = { accepts, playerMoves: true };
    vm.runInContext(read('elapsed.js') + read('seek-wheel.js'), vm.createContext({
        window, AppConfig: { routerUrl: 'http://r' }, console: { warn() {} },
        performance: { now: () => now }, getServiceUrl: () => 'http://x',
        fetch: async (url, o) => {
            if (!url.endsWith('/router/seek')) return { ok: true, json: async () => ({ ...player }) };
            seeks.push(JSON.parse(o.body).position_ms);
            if (world.accepts && world.playerMoves) player.position_ms = seeks.at(-1);
            return { ok: world.accepts };
        },
        setInterval: (fn, ms) => add(fn, ms, ms), setTimeout: (fn, ms) => add(fn, ms),
        clearInterval: (t) => { timers = timers.filter(x => x.id !== t); },
        clearTimeout: (t) => { timers = timers.filter(x => x.id !== t); },
        CustomEvent: class { constructor(type) { this.type = type; } },
        document: { getElementById: () => row, dispatchEvent: (e) => events.push(e.type),
            querySelector: () => null, querySelectorAll: (s) => s === '.progress-orbit' ? [orbit] : [],
            addEventListener: (n, f) => { (listeners[n] ||= []).push(f); } },
    }));
    const settle = async () => { for (let i = 0; i < 3; i++) await new Promise(r => setImmediate(r)); };
    const run = async (ms) => {
        for (const end = now + ms; now < end;) {
            now += 50;
            player.position_ms += 50;
            for (const t of timers.filter(x => x.at <= now)) {
                if (t.every) t.at += t.every; else timers = timers.filter(x => x !== t);
                t.fn();
            }
            await settle();
        }
    };
    window.ElapsedTime.start();
    await settle();
    return { seeks, run, row, events, player, uiStore, world, at: () => drawn.at(-1) * 240000,
        turn: (d, speed = 2) => window.SeekWheel.turn(d, speed), clock: window.ElapsedTime,
        fire: (n, detail) => listeners[n].forEach(f => f({ detail })) };
}

describe('the wheel on PLAYING', () => {
    it('shows where it goes at once, and sends the music once at rest', async () => {
        const s = await setup();
        for (let i = 0; i < 5; i++) { s.turn('clock'); await s.run(100); }
        assert.deepEqual(s.seeks, []);
        assert.equal(s.row.textContent, '1:10 / 4:00');
        assert.ok(Math.abs(s.at() - 70000) < 20);
        await s.run(500);
        assert.deepEqual(s.seeks, [70000]);
        assert.ok(s.events.includes('bs5c:seeked'));
    });
    it('goes back too, and the line with it', async () => {
        const s = await setup();
        for (let i = 0; i < 2; i++) s.turn('counter');
        await s.run(600);
        assert.deepEqual(s.seeks, [56000]);
        await s.run(3000);
        assert.ok(Math.abs(s.at() - s.player.position_ms) < 300);
    });
    it('goes further when spun', async () => {
        const s = await setup();
        s.turn('clock', 60);
        await s.run(600);
        assert.deepEqual(s.seeks, [75000]);
    });
    it('stays within the track', async () => {
        const s = await setup();
        for (let i = 0; i < 90; i++) s.turn('counter', 30);
        await s.run(600);
        for (let i = 0; i < 90; i++) s.turn('clock', 30);
        await s.run(600);
        assert.deepEqual(s.seeks, [0, 237000]);
    });
    it('does not flick back while the player still reports the old position', async () => {
        const s = await setup();
        s.world.playerMoves = false;        // slow to take it
        for (let i = 0; i < 5; i++) s.turn('clock', 30);
        await s.run(500);
        const went = s.at();
        s.clock.checkSoon();
        await s.run(1000);
        assert.ok(s.at() >= went, `${s.at()} < ${went}`);
    });
    it('returns to the music when refused', async () => {
        const s = await setup({ accepts: false });
        for (let i = 0; i < 5; i++) s.turn('clock', 30);
        await s.run(1500);
        assert.ok(Math.abs(s.at() - s.player.position_ms) < 300);
    });
    it('drops it when the track changes', async () => {
        const s = await setup();
        s.turn('clock');
        s.uiStore.mediaInfo.track_id = 'b';
        s.fire('bs5c:media-update', { reason: 'track_change', data: { state: 'playing' } });
        await s.run(1000);
        assert.deepEqual(s.seeks, []);
    });
    it('does nothing for a record or the radio', async () => {
        const s = await setup({ seekable: false });
        assert.equal(s.turn('clock'), true);
        await s.run(1000);
        assert.deepEqual(s.seeks, []);
    });
    it('is left alone elsewhere, and with the menu showing', async () => {
        assert.equal((await setup({ progress: 0 })).turn('clock'), false);
        assert.equal((await setup({ route: 'menu/spotify' })).turn('clock'), false);
    });
});
