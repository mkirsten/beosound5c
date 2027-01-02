/**
 * A playlist seen other ways than in its own order: newest first, A to Z, and
 * by artist (softarc/browse-list.js). Indices are the songs'
 * places in the playlist, which is what playing from one needs.
 */
const PlaylistBrowse = (() => {
    const UNKNOWN = 'Unknown artist';

    /** The first of a song's artists; older lists have only the joined names. */
    function mainArtist(track) {
        const first = track.artists && track.artists[0];
        if (first && first.name) return { id: first.id || null, name: first.name };
        return { id: null, name: track.artist || UNKNOWN };
    }

    const artistKey = (track) => {
        const a = mainArtist(track);
        return a.id || a.name.toLowerCase();
    };

    // "The Beatles" among the Bs
    const sortName = (name) => name.replace(/^the\s+/i, '');
    const byName = (a, b) => sortName(a).localeCompare(sortName(b), undefined, { sensitivity: 'base' });

    /** Cards for the songs at `indices`, named as the list names them. */
    function songItems(tracks, indices, nameOf) {
        const songs = indices.map(i => tracks[i]);
        return indices.map((i, at) => {
            const item = nameOf ? nameOf(tracks[i], at, songs) : { id: tracks[i].id, name: tracks[i].name };
            return {
                ...item,
                id: tracks[i].id,
                image: item.image || tracks[i].image,
                letter: letterOf(tracks[i].name),
                playIndex: i,
            };
        });
    }

    /** One card for each artist, A to Z, with how many of the songs are theirs. */
    function artistItems(tracks) {
        const groups = new Map();
        tracks.forEach((track, i) => {
            const key = artistKey(track);
            if (!groups.has(key)) groups.set(key, { key, artist: mainArtist(track), songs: [] });
            groups.get(key).songs.push(i);
        });
        return [...groups.values()]
            .sort((a, b) => byName(a.artist.name, b.artist.name))
            .map(g => ({
                letter: letterOf(g.artist.name),
                id: `artist:${g.key}`,
                name: `${g.artist.name}\n${g.songs.length} ${g.songs.length === 1 ? 'song' : 'songs'}`,
                image: tracks[g.songs[0]].image,
                folder: true,
                artistId: g.artist.id,
                artistName: g.artist.name,
                songs: g.songs,
            }));
    }

    /** The ways LEFT turns a playlist, in turn. */
    const ORDERS = [
        { key: 'added', name: 'As added' },
        { key: 'newest', name: 'Newest first' },
        { key: 'az', name: 'A–Z' },
        { key: 'artists', name: 'By artist' },
    ];
    const orderAfter = (key) => ORDERS[(ORDERS.findIndex(o => o.key === key) + 1) % ORDERS.length].key;
    const orderName = (key) => (ORDERS.find(o => o.key === key) || ORDERS[0]).name;

    /** The playlist's places, in that order (not the artists, which are cards of their own). */
    function songOrder(tracks, key) {
        const all = tracks.map((_, i) => i);
        if (key === 'newest') return all.reverse();
        if (key === 'az') return all.sort((a, b) => byName(tracks[a].name || '', tracks[b].name || '') || a - b);
        return all;
    }

    /** What a big letter shows of a name: its first letter, or # for a number. */
    function letterOf(name) {
        const first = sortName(name || '').trim().normalize('NFD').charAt(0).toUpperCase();
        return /[A-Z]/.test(first) ? first : '#';
    }

    /** From Spotify's sizes, the smallest still sharp at 128 px. */
    function photoOf(images) {
        const sharp = (images || []).filter(i => (i.width || 0) >= 160);
        const pick = sharp.length ? sharp[sharp.length - 1] : (images || [])[0];
        return pick ? pick.url : null;
    }

    return { ORDERS, orderAfter, orderName, songOrder, letterOf, mainArtist, songItems, artistItems, photoOf };
})();

if (typeof window !== 'undefined') window.PlaylistBrowse = PlaylistBrowse;
if (typeof module !== 'undefined' && module.exports) module.exports = { PlaylistBrowse };
