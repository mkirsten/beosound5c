/**
 * Tests for the music services' playlists (web/softarc/browse-list.js): GO opens
 * a playlist, then plays it; LEFT turns its order.
 */
const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const CODE = fs.readFileSync(path.join(__dirname, '../../../web/softarc/browse-list.js'), 'utf8');

describe('GO and LEFT in a playlist', () => {

    function make(props) {
        const did = [];
        class SmoothArcList {
            async sendGoWebhook() { did.push('play'); }
            async enterChildView() { did.push('open'); this.viewMode = 'child'; }
            checkForSelectionClick() {}
        }
        const C = vm.runInNewContext(`${CODE}; BrowseArcList`, { SmoothArcList, Math, JSON,
            localStorage: { getItem: () => null, setItem() {} },
            PlaylistBrowse: require('../../../web/softarc/playlist-browse.js').PlaylistBrowse });
        const list = Object.create(C.prototype);
        const parentData = [{ id: 'a', tracks: [{}] }, { id: 'b', tracks: [] }];
        Object.assign(list, { viewMode: 'parent', config: { parentKey: 'tracks' },
            parentData, items: parentData, currentIndex: 0 }, props);
        return { list, did };
    }

    it('opens a playlist, then plays it', async () => {
        const { list, did } = make();
        await list.sendGoWebhook();
        assert.deepEqual(did, ['open']);
        assert.ok(list.playsWholeParent());
        await list.sendGoWebhook();
        assert.deepEqual(did, ['open', 'play']);
    });

    it('plays the chosen track once the wheel has turned', async () => {
        const { list } = make();
        await list.sendGoWebhook();
        list.currentIndex = 1;
        list.checkForSelectionClick();
        list.currentIndex = 0;
        list.checkForSelectionClick();
        assert.ok(!list.playsWholeParent());
    });

    it('does nothing while a playlist is opening', async () => {
        const { list, did } = make({ isAnimating: true });
        await list.sendGoWebhook();
        assert.deepEqual(did, []);
    });

    it('plays a playlist that has no tracks to show', async () => {
        const { list, did } = make({ currentIndex: 1 });
        await list.sendGoWebhook();
        assert.deepEqual(did, ['play']);
    });

    it('opens the selected one, not one left from before', async () => {
        const { list } = make({ selectedParent: { id: 'old' } });
        await list.sendGoWebhook();
        assert.equal(list.selectedParent, null);
    });

    it('LEFT turns the order and stays on the same song', () => {
        const tracks = [{ id: '1', name: 'Zebra' }, { id: '2', name: 'Apple' }, { id: '3', name: 'Mango' }];
        const { list } = make({ viewMode: 'child', selectedParent: { id: 'a', tracks },
            config: { parentKey: 'tracks' }, snapToNearest() {} });
        const shown = [];
        list._showLevel = (level, at) => { list.items = level.items; list.currentIndex = at; shown.push(level.order); };
        list._showOrder = () => {};
        list._artistPhotos = () => {};
        list._levels = [list._orderLevel(tracks, 'added')];
        list.items = list._levels[0].items;
        list.currentIndex = 1;                                  // Apple
        list._nextOrder();
        assert.equal(list.items[list.currentIndex].id, '2');    // newest first
        list._nextOrder();
        assert.deepEqual(list.items.map(i => i.id), ['2', '3', '1']);
        assert.equal(list.currentIndex, 0);
        list._nextOrder();
        assert.ok(list.items[list.currentIndex].folder);        // its artist
        list._nextOrder();
        assert.equal(list.items[list.currentIndex].id, '2');
        assert.deepEqual(shown, ['newest', 'az', 'artists', 'added']);
    });

    it("remembers each playlist's order, for each service apart", () => {
        const store = {};
        const localStorage = { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; } };
        class SmoothArcList {}
        const C = vm.runInNewContext(`${CODE}; BrowseArcList`, { SmoothArcList, JSON, localStorage });
        const spotify = Object.assign(Object.create(C.prototype), { config: { storagePrefix: 'spotify_arclist' } });
        const tidal = Object.assign(Object.create(C.prototype), { config: { storagePrefix: 'tidal_arclist' } });
        spotify.saveOrder('p1', 'az');
        assert.equal(spotify.savedOrder('p1'), 'az');
        assert.equal(spotify.savedOrder('p2'), 'added');
        assert.equal(tidal.savedOrder('p1'), 'added');
        spotify.saveOrder('p1', 'added');
        assert.deepEqual(JSON.parse(store.spotify_arclist_orders), {});
    });
});
