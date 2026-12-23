/**
 * The music services' playlists (Spotify, TIDAL, Apple Music, Plex, Jellyfin):
 * round the wheel and smooth (smooth-list.js), GO opens a playlist and GO again
 * plays it, LEFT turns an opened playlist's order (playlist-browse.js), RIGHT
 * comes back out. Its order and place show under its name.
 *
 * A page can add to it: `_artistPhotos(level)` and `_actionCentered()`
 * (a card of its own, which GO works and LEFT leaves alone).
 */
class BrowseArcList extends SmoothArcList {
    constructor(config) {
        super({
            // A circle round the wheel (1146,384), clear of the seek line and
            // of the black disc (320). The list's middle is at 602,384.
            arc: { wheel: { x: 544, y: 0, radius: 415, step: 18, picture: 76 } },
            breadcrumbX: -280, // its name clear of the page's left edge
            ...config,
        });
    }

    _actionCentered() { return false; }
    _artistPhotos(level) {}

    // ── The order each playlist was last seen in ──

    get _ordersKey() { return `${this.config.storagePrefix || 'list'}_orders`; }

    savedOrder(playlistId) {
        try { return JSON.parse(localStorage.getItem(this._ordersKey) || '{}')[playlistId] || 'added'; }
        catch (e) { return 'added'; }
    }

    saveOrder(playlistId, key) {
        let saved = {};
        try { saved = JSON.parse(localStorage.getItem(this._ordersKey) || '{}'); } catch (e) { /* none */ }
        if (key === 'added') delete saved[playlistId]; else saved[playlistId] = key;
        try { localStorage.setItem(this._ordersKey, JSON.stringify(saved)); } catch (e) { /* no storage */ }
    }

    // ── GO opens, GO again plays ──

    async sendGoWebhook() {
        // Opening or closing: the list GO would act on isn't there yet
        if (this.isAnimating) return;
        // GO opens a playlist; GO again plays it. One that has no
        // tracks to show plays straight away.
        if (this.viewMode === 'parent') {
            const playlist = this.parentData[Math.round(this.currentIndex)];
            if (playlist?.[this.config.parentKey]?.length) return this.enterChildView();
        }
        if (this.viewMode === 'child' && this._levels?.length) {
            this.snapToNearest();
            const item = this.items[Math.round(this.currentIndex)];
            if (item?.folder) {
                this._flash();
                return this._openArtist(item);
            }
            // Not in the playlist's own order: from this song's place in it
            if (item && (this._levels.length > 1 || this._levels[0].order !== 'added')) {
                this._flash();
                return this._play(item.playIndex);
            }
        }
        return super.sendGoWebhook();
    }

    async enterChildView() {
        if (this.viewMode === 'parent') {
            // A card of the page's own — nothing to open (LEFT is a no-op here)
            if (this._actionCentered() || this.isAnimating) return;
            // Not one left from a playlist that had nothing to open
            this.selectedParent = null;
        }
        this.trackChosen = false;
        return super.enterChildView();
    }

    /** An opened playlist, in the order it was last seen in. */
    loadParentChildren() {
        const playlist = this.selectedParent;
        const tracks = playlist?.[this.config.parentKey];
        if (!tracks) return super.loadParentChildren();
        const level = this._orderLevel(tracks, this.savedOrder(playlist.id));
        this._levels = [level];
        this.viewMode = 'child';
        this.items = level.items;
        this.currentIndex = this.targetIndex = 0;
        this.render();
        this._setCrumb(null);
        this.updateCounter();
    }

    /** Coming back to the page with a playlist open: GO plays the song it was left on. */
    restoreState() {
        super.restoreState();
        if (this.viewMode === 'child') this.trackChosen = Math.round(this.currentIndex) !== 0;
    }

    checkForSelectionClick() {
        if (this.viewMode === 'child' && !this.isAnimating
                && Math.round(this.currentIndex) !== 0) {
            this.trackChosen = true;
        }
        return super.checkForSelectionClick();
    }

    /** Opened and not scrolled since: the playlist, so shuffle starts anywhere. */
    playsWholeParent() {
        return !this.trackChosen;
    }

    // ── LEFT turns the order, RIGHT comes back out ──

    handleButtonFromParent(button) {
        if (button === 'left' && this.viewMode === 'child') return this._nextOrder();
        return super.handleButtonFromParent(button);
    }

    handleKeyPress(e) {
        if (e.key === 'ArrowLeft' && this.viewMode === 'child') return this._nextOrder();
        return super.handleKeyPress(e);
    }

    async exitChildView() {
        if (this.viewMode === 'child' && !this.isAnimating && this._levels?.length > 1) {
            this.snapToNearest();
            this._levels.pop();
            const level = this._levels[this._levels.length - 1];
            this._showLevel(level, level.index);
            return;
        }
        // The card goes back among the playlists with its own name
        if (this.viewMode === 'child') this._setCrumb(null);
        this._levels = [];
        this._showOrder();
        return super.exitChildView();
    }

    /** The playlist in its next order, still on the song (or artist) it was on. */
    _nextOrder() {
        if (this.isAnimating || !this._levels?.length) return;
        const item = this.items[Math.round(this.currentIndex)];
        const tracks = this.selectedParent[this.config.parentKey];
        const key = PlaylistBrowse.orderAfter(this._levels[0].order);
        const level = this._orderLevel(tracks, key);
        // An artist's card holds its songs: back on the one it was found by
        if (item && !item.folder) this._onSong = item.playIndex;
        const songs = !item ? []
            : !item.folder ? [item.playIndex]
            : item.songs.includes(this._onSong) ? [this._onSong] : item.songs;
        const at = level.items.findIndex(i => (i.folder ? i.songs : [i.playIndex])
            .some(p => songs.includes(p)));
        this.snapToNearest();
        this._levels = [level];
        this._showLevel(level, Math.max(0, at));
        this.saveOrder(this.selectedParent.id, key);
        this._showOrder();
    }

    _orderLevel(tracks, key) {
        if (key === 'artists') return this._artistLevel(tracks);
        return { ...this._songLevel(tracks, PlaylistBrowse.songOrder(tracks, key), null, 'songs'),
                 order: key, letters: key === 'az' };
    }

    _openArtist(item) {
        const tracks = this.selectedParent[this.config.parentKey];
        this._push(this._songLevel(tracks, item.songs,
            { name: item.artistName, image: item.image, round: true }, 'artist'), 0);
    }

    _songLevel(tracks, indices, crumb, kind) {
        return { kind, crumb, index: 0,
                 items: PlaylistBrowse.songItems(tracks, indices, this.config.childNameMapper) };
    }

    _artistLevel(tracks) {
        const level = { kind: 'artists', order: 'artists', letters: true, crumb: null, index: 0,
                        items: PlaylistBrowse.artistItems(tracks) };
        this._artistPhotos(level);
        return level;
    }

    _push(level, at) {
        const here = this._levels[this._levels.length - 1];
        here.index = Math.round(this.currentIndex);
        this._levels.push(level);
        this._showLevel(level, at);
    }

    _showLevel(level, at) {
        this.items = level.items;
        this.currentIndex = this.targetIndex = Math.min(at, Math.max(0, level.items.length - 1));
        // Another list: its own cards
        this.container.querySelectorAll('.arc-item[data-child-item="true"]').forEach(el => el.remove());
        this.render();
        this._setCrumb(level.crumb);
        this.updateCounter();
    }

    // ── The card on the left ──

    /** It says where in the playlist this is: an artist, or (null) the playlist itself. */
    _setCrumb(crumb) {
        const card = this.container.querySelector('.arc-item.breadcrumb');
        const name = card?.querySelector('.item-name');
        const picture = card?.querySelector('img.item-image');
        if (!card || !name) return;
        if (!card.playlistLook) card.playlistLook = { name: name.textContent, image: picture?.src };
        const look = crumb || card.playlistLook;
        name.textContent = look.name;
        if (picture && look.image) picture.src = look.image;
        card.classList.toggle('folder', !!(crumb && crumb.round));
    }

    /** Under the opened playlist's name: its order, and where in it the list is. */
    _showOrder() {
        const card = this.container.querySelector('.arc-item.breadcrumb');
        const name = card?.querySelector('.item-name');
        const level = this.viewMode === 'child' && this._levels?.[0];
        let info = card?.querySelector('.crumb-info');
        if (!card || !name || !level) return info?.remove();
        if (!info) {
            info = document.createElement('div');
            info.className = 'crumb-info';
            info.innerHTML = '<div class="order"></div><div class="place"></div>';
            card.appendChild(info);
        }
        info.querySelector('.order').textContent = PlaylistBrowse.orderName(level.order);
        info.querySelector('.place').textContent =
            `${Math.round(this.currentIndex) + 1} of ${this.items.length}`;
        info.style.top = `${name.offsetTop + name.offsetHeight + 10}px`;
        info.style.right = `${card.offsetWidth - name.offsetLeft - name.offsetWidth}px`;
    }

    updateCounter() {
        super.updateCounter();
        this._showOrder();
    }

    /** Spinning fast through A to Z: which letter it is at, over the playlist's card. */
    _draw(afresh) {
        super._draw(afresh);
        const level = this._levels?.[this._levels.length - 1];
        if (this.viewMode !== 'child' || !level?.letters) return;
        const item = this.items[Math.round(this.currentIndex)];
        if ((this._motion?.rate || 0) < 5 || !item?.letter) return;
        let el = document.getElementById('big-letter');
        if (!el) {
            el = document.createElement('div');
            el.id = 'big-letter';
            document.body.appendChild(el);
        }
        el.textContent = item.letter;
        el.classList.add('on');
        clearTimeout(this._letterTimer);
        this._letterTimer = setTimeout(() => el.classList.remove('on'), 500);
    }

    _flash() {
        const goEl = this.container.querySelector('.arc-item.selected');
        if (goEl) {
            goEl.classList.add('go-flash');
            setTimeout(() => goEl.classList.remove('go-flash'), 400);
        }
    }

    async _play(trackIndex) {
        try {
            await fetch(this.config.sourceCommandUrl, {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ command: 'play_playlist',
                    playlist_id: this.selectedParent.id, track_index: trackIndex }),
            });
        } catch (e) { /* service unreachable */ }
    }
}

if (typeof window !== 'undefined') window.BrowseArcList = BrowseArcList;
if (typeof module !== 'undefined' && module.exports) module.exports = { BrowseArcList };
