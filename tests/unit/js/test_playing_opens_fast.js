/**
 * PLAYING must show what is already known at once when it opens, and leaving
 * a source page must not restart that page.
 *
 * Run with: node --test tests/unit/js/test_playing_opens_fast.js
 */
const { describe, it, beforeEach } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const JS = path.join(__dirname, '../../../web/js');
const BLANK = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';

function load(file, extra = {}) {
    const win = { ...extra };
    const ctx = vm.createContext({
        window: win, console, setTimeout, clearTimeout,
        document: { addEventListener() {}, dispatchEvent() {}, body: { classList: { toggle() {}, remove() {} } } },
        CustomEvent: class {}, ...extra,
    });
    vm.runInContext(fs.readFileSync(path.join(JS, file), 'utf8'), ctx);
    return win;
}

describe('moving a source page', () => {
    const { moveIframe } = (() => {
        global.window = global.window || {};
        return require(path.join(JS, 'view-manager.js'));
    })();
    const parent = (over = {}) => {
        const calls = [];
        return { calls, isConnected: true, appendChild: () => calls.push('append'),
                 moveBefore: () => calls.push('move'), ...over };
    };

    it('keeps it running where the browser can', () => {
        const p = parent();
        moveIframe({ isConnected: true }, p);
        assert.deepEqual(p.calls, ['move']);
    });
    it('falls back where it cannot', () => {
        for (const [iframe, over] of [
            [{ isConnected: true }, { moveBefore: undefined }],
            [{ isConnected: false }, {}],
            [{ isConnected: true }, { moveBefore() { throw new Error('no'); } }]]) {
            const p = parent(over);
            moveIframe(iframe, p);
            assert.deepEqual(p.calls, ['append']);
        }
    });
});

describe('text', () => {
    const el = (text) => ({ textContent: text, style: { removeProperty(k) { delete this[k]; } } });
    const { crossfadeText } = load('media-manager.js');
    it('is shown at once when nothing was shown', () => {
        for (const start of ['', '—']) {
            const e = el(start);
            crossfadeText(e, 'Song');
            assert.equal(e.textContent, 'Song');
        }
    });
    it('still fades from one track to the next', () => {
        const e = el('Old');
        crossfadeText(e, 'New');
        assert.equal(e.textContent, 'Old');
        assert.equal(e.style.opacity, '0');
        clearTimeout(e._crossfadeTimer);
    });
});

describe('artwork', () => {
    let am;
    const img = (src) => ({ src, style: {}, offsetHeight: 0, getAttribute() { return this.src; } });
    beforeEach(() => {
        am = load('artwork-manager.js').ArtworkManager;
        for (const u of ['a.jpg', 'b.jpg']) am.cache[u] = { complete: true, src: u };
    });
    it('we already have is shown at once', () => {
        const i = img(BLANK);
        am.displayArtwork(i, 'a.jpg');
        assert.equal(i.src, 'a.jpg');
        assert.equal(i.style.opacity, 1);
    });
    it('still fades from one track to the next', () => {
        const i = img(BLANK);
        am.displayArtwork(i, 'a.jpg');
        am.displayArtwork(i, 'b.jpg');
        assert.equal(i.src, 'a.jpg');
        assert.equal(i.style.opacity, 0);
    });
});
