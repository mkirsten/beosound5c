/**
 * Tests for web/sources/audio_input/view.js: one script, several inputs.
 * Run with: node --test tests/unit/js/test_audio_input.js
 */
const { describe, it, beforeEach } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SRC = fs.readFileSync(
    path.join(__dirname, '../../../web/sources/audio_input/view.js'), 'utf8');
let ctx, els, calls, status;

function load(id) {
    ctx.document.currentScript = { dataset: { preset: id } };
    vm.runInContext(SRC, ctx);
    ctx.document.currentScript = null;
    return ctx.window.SourcePresets[id];
}
const settle = () => new Promise(r => setTimeout(r, 5));

describe('audio input view', () => {
    beforeEach(() => {
        els = {}; calls = [];
        status = { name: 'Record <b>', icon: 'vinyl-record', connected: true, play_state: 'idle' };
        ctx = vm.createContext({
            window: {}, document: { getElementById: i => els[i] || null },
            setInterval: () => 1, clearInterval: () => {},
            fetch: async (url, opts) => { calls.push([url, opts]); return { ok: true, json: async () => status }; },
        });
    });

    it('registers each input separately', () => {
        load('phono'); load('tape');
        assert.equal(ctx.window.SourcePresets.phono.item.path, 'menu/phono');
        assert.equal(ctx.window.SourcePresets.tape.item.path, 'menu/tape');
        assert.match(ctx.window.SourcePresets.tape.view.content, /audio-input-tape/);
    });

    it('GO toggles on its own page only', async () => {
        const p = load('phono');
        assert.equal(p.controller.handleButton('go'), false);
        assert.equal(calls.length, 0);
        els['audio-input-phono'] = { innerHTML: '' };
        assert.equal(p.controller.handleButton('left'), false);
        assert.equal(p.controller.handleButton('go'), true);
        await settle();
        assert.match(calls[0][0], /:8783\/phono\/command$/);
        assert.deepEqual(JSON.parse(calls[0][1].body), { command: 'toggle' });
    });

    it('escapes the name and rejects odd icons', async () => {
        const el = els['audio-input-phono'] = { innerHTML: '' };
        status.icon = 'x" onload="y';
        load('phono').onMount();
        await settle();
        assert.match(el.innerHTML, /Record &lt;b&gt;/);
        assert.match(el.innerHTML, /ph-waveform/);
        assert.match(el.innerHTML, /Press GO to play/);
    });

    it('says when the input is unplugged', async () => {
        const el = els['audio-input-phono'] = { innerHTML: '' };
        status.connected = false;
        load('phono').onMount();
        await settle();
        assert.match(el.innerHTML, /Not connected/);
    });
});
