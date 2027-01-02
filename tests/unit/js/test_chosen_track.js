/**
 * GO on a song tells the source which song it is, not only its place in the
 * list (web/softarc/script.js): the source's list may have changed since.
 */
const { it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const CODE = fs.readFileSync(path.join(__dirname, '../../../web/softarc/script.js'), 'utf8');

async function go(tracks, currentIndex) {
    const sent = [];
    const quiet = { log() {}, warn() {}, error() {} };
    const ArcList = vm.runInNewContext(`${CODE}\n;ArcList`, {
        console: quiet, setTimeout, Date, document: { addEventListener() {} },
        window: { addEventListener() {} },
        fetch: async (url, options) => { sent.push(JSON.parse(options.body)); return { ok: true }; },
    });
    const list = Object.assign(Object.create(ArcList.prototype), {
        viewMode: 'child', currentIndex, items: tracks,
        config: { parentKey: 'tracks', context: 'spotify', sourceCommandUrl: 'http://source/command' },
        selectedParent: { id: 'p', tracks },
        container: { querySelector: () => null },
        snapToNearest() {}, getDeviceName: () => 'BS5', notifyEmulatorOfSelection() {},
        playsWholeParent: () => false,
    });
    await list.sendGoWebhook();
    return sent;
}

it('sends the song with its place', async () => {
    assert.deepEqual(await go([{ id: '0', uri: 'u0' }, { id: '1', uri: 'u1' }], 1),
        [{ command: 'play_playlist', playlist_id: 'p', track_index: 1, track_uri: 'u1' }]);
});

it('sends the place alone when the song has no URI', async () => {
    assert.deepEqual(await go([{ id: '0' }], 0),
        [{ command: 'play_playlist', playlist_id: 'p', track_index: 0 }]);
});
