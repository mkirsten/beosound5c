/**
 * PLAYING is empty while there is nothing to show.
 *
 * Run with: node --test tests/unit/js/test_nothing_playing.js
 */
const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(path.join(__dirname, '../../../web/js/media-manager.js'), 'utf8');
const classes = new Set();
const ctx = vm.createContext({
    window: {}, console: { log() {} }, CustomEvent: class {}, setTimeout() {}, clearTimeout() {},
    document: { addEventListener() {}, dispatchEvent() {}, getElementById: () => null, querySelector: () => null,
        body: { classList: { add() {}, remove() {}, toggle: (c, on) => on ? classes.add(c) : classes.delete(c) } } },
});
vm.runInContext(SRC + ';globalThis.M = MediaManager;', ctx);

function shown(media) {
    new ctx.M().handleMediaUpdate(media);
    return classes.has('has-media');
}

describe('PLAYING shows something', () => {
    it('for a track, also paused', () => {
        assert.ok(shown({ title: 'A', state: 'playing' }));
        assert.ok(shown({ title: 'A', state: 'paused' }));
    });
    it('for music without a title', () => {
        assert.ok(shown({ title: '', state: 'playing' }));
    });
    it('not when idle, and not for dashes', () => {
        assert.ok(!shown({ title: '', artist: '', album: '', state: 'idle' }));
        assert.ok(!shown({ title: '—', artist: '—', state: 'stopped' }));
    });
});
