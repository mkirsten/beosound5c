/**
 * Tests for seeing a playlist in other orders (web/softarc/playlist-browse.js).
 */
const { describe, it } = require('node:test');
const assert = require('node:assert/strict');
const { PlaylistBrowse: B } = require('../../../web/softarc/playlist-browse.js');

const song = (id, artist, album, artistId = artist && artist.toLowerCase()) => ({
    id, name: `Song ${id}`, artist, album, album_id: album && `${album}-id`, image: `${id}.jpg`,
    artists: artist ? [{ id: artistId, name: artist }] : undefined,
});
const tracks = [
    song('1', 'Leonard Cohen', 'Ten New Songs'),
    song('2', 'The Beatles', 'Abbey Road'),
    song('3', 'adele', '21'),
    song('4', 'Leonard Cohen', 'Ten New Songs'),
    song('5', 'Leonard Cohen', 'Old Ideas'),
    song('6', 'Bach', 'Cello Suites'),
];

describe('by artist', () => {
    it('lists each artist once, A to Z, "The" aside, with their songs', () => {
        const items = B.artistItems(tracks);
        assert.deepEqual(items.map(i => i.artistName), ['adele', 'Bach', 'The Beatles', 'Leonard Cohen']);
        const cohen = items[3];
        assert.deepEqual(cohen.songs, [0, 3, 4]);
        assert.equal(cohen.name, 'Leonard Cohen\n3 songs');
        assert.equal(items[0].name, 'adele\n1 song');
        assert.equal(cohen.image, '1.jpg');
        assert.ok(items.every(i => i.folder));
    });

    it('groups older lists, without artist ids, by the names', () => {
        const old = tracks.map(({ artists, ...t }) => t);
        assert.equal(B.artistItems(old).length, 4);
    });

    it('groups by the first artist of a song with several', () => {
        const duet = { ...song('7', 'Leonard Cohen', 'Duets'), artists: [
            { id: 'leonard cohen', name: 'Leonard Cohen' }, { id: 'x', name: 'Someone' }] };
        const items = B.artistItems([...tracks, duet]);
        assert.deepEqual(items.find(i => i.artistName === 'Leonard Cohen').songs, [0, 3, 4, 6]);
    });
});

describe('orders', () => {
    it('turns through as added, newest first, A to Z and by artist, then round', () => {
        const seen = ['added'];
        for (let i = 0; i < 4; i++) seen.push(B.orderAfter(seen[seen.length - 1]));
        assert.deepEqual(seen, ['added', 'newest', 'az', 'artists', 'added']);
        assert.equal(B.orderName('newest'), 'Newest first');
    });

    it('puts the songs in each order by their places in the playlist', () => {
        const named = [{ name: 'Zebra' }, { name: 'the Apple' }, { name: 'banana' }, { name: '99 Problems' }];
        assert.deepEqual(B.songOrder(named, 'added'), [0, 1, 2, 3]);
        assert.deepEqual(B.songOrder(named, 'newest'), [3, 2, 1, 0]);
        assert.deepEqual(B.songOrder(named, 'az'), [3, 1, 2, 0]);
    });

    it('has a letter for each name, # for numbers', () => {
        assert.deepEqual(['The Beatles', 'élan', '99 Problems', ''].map(B.letterOf), ['B', 'E', '#', '#']);
    });
});

describe('song cards', () => {
    it('makes cards that play from their place in the playlist', () => {
        const items = B.songItems(tracks, [0, 3], (t) => ({ id: t.id, name: t.name }));
        assert.deepEqual(items.map(i => i.playIndex), [0, 3]);
    });
});

describe('photos', () => {
    it('takes the smallest that is sharp at 128 px', () => {
        const images = [{ url: 'big', width: 640 }, { url: 'mid', width: 320 }, { url: 'small', width: 160 }, { url: 'tiny', width: 64 }];
        assert.equal(B.photoOf(images), 'small');
        assert.equal(B.photoOf([{ url: 'tiny', width: 64 }]), 'tiny');
        assert.equal(B.photoOf([]), null);
    });
});
