/**
 * The full-screen layout of PLAYING is chosen in SYSTEM > Display.
 *
 * Run with: node --test tests/unit/js/test_playing_views.js
 */
const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = (name) => fs.readFileSync(path.join(__dirname, '../../../web/js', name), 'utf8');
const SETTINGS = read('display-settings.js'), IMMERSIVE = read('immersive-mode.js');

/** The router, and what one browser stores. */
function world({ kept = {}, stored = {}, up = true } = {}) {
    const w = { kept, stored, up, posts: [] };
    w.page = ({ shell = true } = {}) => {
        const timers = [], handlers = {}, body = new Set();
        const el = () => ({ classList: { add() {}, remove() {}, toggle() {} },
            style: { setProperty() {}, removeProperty() {} }, querySelector: () => null, querySelectorAll: () => [],
            children: [], appendChild() {} });
        const sheet = { media: 'not all' };
        const container = el();
        const window = { AppConfig: { routerUrl: 'http://r' },
            uiStore: { currentRoute: 'menu/playing', mediaInfo: { state: 'playing' }, setMenuVisible() {} },
            addEventListener: (n, f) => { handlers['window:' + n] = f; } };
        const context = vm.createContext({
            window, console: { log() {} }, performance: { now: () => 1e6 },
            CustomEvent: class { constructor(type) { this.type = type; } },
            localStorage: { getItem: k => w.stored[k] ?? null, setItem: (k, v) => { w.stored[k] = v; } },
            setTimeout: (fn) => timers.push(fn), clearTimeout() {},
            fetch: async (url, o) => {
                if (!w.up) throw new Error('down');
                if (o.method === 'POST') { w.posts.push(o.body); Object.assign(w.kept, JSON.parse(o.body)); }
                return { ok: true, json: async () => ({ ...w.kept }) };
            },
            document: { readyState: 'complete', createElement: el, getElementById: (id) => id === 'playing-layouts' ? sheet : container,
                body: { classList: { toggle: (c, on) => on ? body.add(c) : body.delete(c) } },
                addEventListener: (n, f) => { (handlers[n] ||= []).push(f); },
                dispatchEvent: (e) => (handlers[e.type] || []).forEach(f => f(e)) },
        });
        vm.runInContext(SETTINGS, context);
        if (shell) vm.runInContext(IMMERSIVE, context);
        const run = () => timers.splice(0).forEach(f => f());
        run();
        return { settings: window.DisplaySettings, mode: window.ImmersiveMode, body, run, sheet,
            storage: () => handlers['window:storage']({ key: 'bs5c-display' }) };
    };
    return w;
}

describe('the chosen layout', () => {
    it('is used, kept by the router, and there after a restart', async () => {
        const w = world();
        const page = w.page();
        assert.equal(page.mode.view, 'classic');
        page.settings.set('playing_view', 'edge');
        assert.deepEqual([page.mode.view, w.kept], ['edge', { playing_view: 'edge' }]);
        assert.equal(w.page().mode.view, 'edge');
    });
    it('is the one before, untouched, until something else is chosen', () => {
        const page = world().page();
        assert.deepEqual([page.mode.view, page.sheet.media], ['classic', 'not all']);
        page.settings.set('playing_view', 'orbit');
        assert.equal(page.sheet.media, 'all');
        page.settings.set('playing_view', 'classic');
        assert.deepEqual([page.mode.view, page.sheet.media], ['classic', 'not all']);
    });
    it('comes back when the browser forgets (hardened SD card)', async () => {
        const w = world({ kept: { playing_view: 'dock' } });
        const page = w.page();
        await page.settings.load();
        assert.ok(page.mode.view === 'dock' && page.body.has('playing-dock') && !page.body.has('playing-classic'));
    });
    it('changes the shell when SYSTEM, a page of its own, changes it', () => {
        const w = world({ up: false });
        const shell = w.page(), system = w.page({ shell: false });
        system.settings.set('playing_view', 'curve');
        shell.storage();
        assert.equal(shell.mode.view, 'curve');
    });
    it('changes with the glide while full screen', () => {
        const w = world();
        const page = w.page();
        page.mode.enter();
        page.settings.set('playing_view', 'edge');
        page.run();
        assert.ok(page.mode.view === 'edge' && page.body.has('playing-edge'));
    });
    it('is given to a router that has none yet', async () => {
        const w = world({ stored: { 'bs5c-display': '{"playing_view":"edge"}' } });
        await w.page().settings.load();
        assert.deepEqual(w.kept, { playing_view: 'edge' });
    });
    it('ignores what it does not know', () => {
        const w = world({ stored: { 'bs5c-display': '{"playing_view":"gone"}' } });
        const page = w.page();
        page.settings.set('playing_view', 'nonsense');
        assert.deepEqual([page.mode.view, w.posts], ['classic', []]);
    });
});
