/**
 * Lists that move like the laser pointer: a spring that flows from one step of
 * the wheel to the next. Cards are made once and only moved.
 *
 * Load after script.js. SmoothArcList is an ArcList with its drawing and its
 * movement replaced; what the wheel and the buttons do is ArcList's.
 */

/** 0 up to `from`, 1 from `to` on, and no corners in between. */
function smooth(x, from, to) {
    const t = Math.min(1, Math.max(0, (x - from) / (to - from)));
    return t * t * (3 - 2 * t);
}

/** The position that follows the wheel. Times in seconds, distances in cards. */
class ListMotion {
    constructor(at = 0) {
        this.place(at);
    }

    /** Put it somewhere, still. */
    place(at) {
        this.at = at;
        this.speed = 0;
        this.target = at;
        this.sinceStep = 1;  // since the wheel last moved the target
        this.interval = 0.1; // between its steps
        this.rhythm = 0.1;   // the same, as it is
        this.rate = 0;       // how fast the wheel turns, cards a second
        this.rest = Math.round(at); // the card it would come to rest on
        this.quiet = 1;      // 0 while the wheel turns, 1 when it has stopped
    }

    /**
     * One frame on; returns the new position. While the wheel turns it follows
     * the target. As the wheel slows, cards have weight: the list is drawn to
     * whole cards, and by the time it would stand still it is on one. The
     * target itself is left alone, so slow steps still add up.
     */
    step(target, dt) {
        this.sinceStep += dt;
        this.rate *= Math.exp(-dt / 0.12);
        if (target !== this.target) {
            // Told the card it is resting on already: not the wheel
            if (target !== this.rest || this.quiet < 1) this._stepped(target);
            this.target = target;
        }
        // Slow: lingers a little on each card, without sticking
        const slow = 0.5 - 0.5 * smooth(this.rate, 0.8, 3);
        // Quiet for longer than the wheel's own rhythm: comes to rest
        const wait = Math.max(0.03, this.rhythm * 1.2);
        this.quiet = smooth(this.sinceStep, wait, wait + 0.12);
        const notched = target - slow * Math.sin(2 * Math.PI * target) / (2 * Math.PI);
        const goal = notched + (this.rest - notched) * this.quiet;

        const omega = 2 / this.interval;
        this._spring(goal, omega + (Math.min(omega, 13) - omega) * this.quiet, dt);
        return this.at;
    }

    _stepped(target) {
        const way = target - this.target;
        this.interval = Math.min(0.14, Math.max(0.06, this.sinceStep));
        this.rhythm += (Math.min(0.14, this.sinceStep) - this.rhythm) * 0.5;
        this.rate += Math.abs(way) / 0.12;
        this.sinceStep = 0;
        // The nearest; but going fast it goes on to the next, not back
        const on = 0.5 + 0.35 * smooth(this.rate, 2, 6);
        this.rest = way > 0 ? Math.floor(target + on) : Math.ceil(target - on);
    }

    // Critically damped, exact for any dt
    _spring(goal, omega, dt) {
        const away = this.at - goal;
        const push = (this.speed + omega * away) * dt, fade = Math.exp(-omega * dt);
        this.at = goal + (away + push) * fade;
        this.speed = (this.speed - omega * push) * fade;
        if (Math.abs(this.at - goal) < 0.0005 && Math.abs(this.speed) < 0.005) {
            this.at = goal;
            this.speed = 0;
        }
    }
}

const SmoothArcBase = typeof ArcList === 'undefined' ? class {} : ArcList;

class SmoothArcList extends SmoothArcBase {
    startAnimation() {
        this.container.classList.add('smooth-list');
        const motion = this._motion || (this._motion = new ListMotion());
        let last = null, drawn = this.currentIndex;

        const animate = (now) => {
            const dt = last === null ? 0 : Math.min(0.05, Math.max(0, (now - last) / 1000));
            last = now;
            // Another list, or put somewhere else
            if (this.currentIndex !== motion.at) motion.place(this.currentIndex);
            this.currentIndex = motion.step(this.targetIndex, dt);

            // At rest: the wheel goes on from this card
            if (motion.quiet === 1 && this.targetIndex !== motion.rest
                    && motion.sinceStep > (motion.rest === Math.round(this.targetIndex) ? 1 : 0.4)) {
                this.targetIndex = Math.max(0, Math.min(this.items.length - 1, motion.rest));
            }

            this.checkForSelectionClick();
            if (this.currentIndex !== drawn && !this.isAnimating
                    && !this.container.classList.contains('transitioning-to-parent')) {
                drawn = this.currentIndex;
                this._draw(false);
            }
            this.animationFrame = requestAnimationFrame(animate);
        };
        this.animationFrame = requestAnimationFrame(animate);
    }

    /** The movement comes to rest by itself. */
    setupSnapTimer() {}

    /** A button: the card it was pressed for, without a jump. */
    snapToNearest() {
        this.targetIndex = Math.max(0, Math.min(this.items.length - 1, Math.round(this.currentIndex)));
    }

    /** Draw the whole list, whatever state its cards are in. */
    render() {
        if (this.isAnimating) return;
        this._draw(true);
    }

    /** One more each side than can be seen, so pictures are there in time. */
    getVisibleItems() {
        return ArcMath.getVisibleItems(this.currentIndex, this.items, {
            middleIndex: this.MIDDLE_INDEX + 1,
            ...this.config.arc,
        });
    }

    _draw(afresh) {
        const child = this.viewMode === 'child';
        const cards = new Map();
        for (const el of this.container.querySelectorAll('.arc-item:not(.breadcrumb)')) {
            const isChild = el.dataset.childItem === 'true';
            if (isChild === child && el.smoothKey) cards.set(el.smoothKey, el);
            // The playlists stay, hidden, behind an opened one
            else if (isChild || !child) el.remove();
        }

        for (const item of this.getVisibleItems()) {
            // Not the id alone: a playlist can have a song twice
            const key = `${item.index} ${item.id}`;
            let el = cards.get(key);
            if (el) {
                cards.delete(key);
            } else {
                el = this._makeCard(item, child);
                el.smoothKey = key;
                this.container.appendChild(el);
            }
            if (afresh) this._resetCard(el, item, child);
            this._placeCard(el, item);
        }
        for (const el of cards.values()) el.remove();
        this._showCounter();
    }

    _makeCard(item, child) {
        const el = document.createElement('div');
        el.dataset.itemId = item.id;
        if (child) el.dataset.childItem = 'true';
        el.nameEl = document.createElement('div');
        el.nameEl.textContent = item.name;
        const picture = this.createImageElement(item);
        if (picture.loading) picture.loading = 'eager';
        el.append(el.nameEl, picture);
        this._resetCard(el, item, child);
        return el;
    }

    _resetCard(el, item, child) {
        el.className = 'arc-item';
        el.style.cssText = '';
        el.nameEl.className = 'item-name';
        el.nameEl.style.cssText = '';
        el.isCentre = undefined;
        // The list's own items don't always have them
        const parts = (this.parentData?.[item.index] || item)[this.config.parentKey];
        if (item.folder) el.classList.add('folder');
        else if (child || !parts || parts.length === 0) el.classList.add('leaf');
    }

    _placeCard(el, item) {
        el.style.transform = `translate(${item.x.toFixed(2)}px, ${item.y.toFixed(2)}px) scale(${item.scale.toFixed(4)})`;
        // The name grows on its way in: the same lines, larger
        const away = Math.min(1, Math.abs(item.relativePosition));
        el.nameEl.style.transform = `scale(${(1 - away * 0.222).toFixed(4)})`;
        const centre = item.isSelected;
        if (el.isCentre !== centre) {
            el.isCentre = centre;
            el.classList.toggle('selected', centre);
            el.nameEl.classList.toggle('selected', centre);
            el.nameEl.classList.toggle('unselected', !centre);
        }
    }

    _showCounter() {
        const text = `${Math.round(this.currentIndex) + 1} ${this.items.length}`;
        if (text === this._counterText) return;
        this._counterText = text;
        this.updateCounter();
    }

    updateCounter() {
        this.currentItemDisplay.textContent = Math.round(this.currentIndex) + 1;
        this.totalItemsDisplay.textContent = this.items.length;
    }
}

if (typeof module !== 'undefined' && module.exports) module.exports = { ListMotion, SmoothArcList };
