/**
 * Tests for the lists' movement and drawing (web/softarc/smooth-list.js).
 */
const { describe, it } = require('node:test');
const assert = require('node:assert/strict');

global.window = {};
global.ArcMath = require('../../../web/js/arc-utils.js').ArcMath;
const { ListMotion, SmoothArcList } = require('../../../web/softarc/smooth-list.js');

const FRAME = 1 / 60;

/** Turn the wheel: [[cards, seconds until the next step], ...]; every frame's position. */
function turn(steps, after = 2, start = 3) {
    const motion = new ListMotion(start);
    const seen = [];
    let target = start, carry = 0;
    const run = (seconds) => {
        for (carry += seconds; carry > 0; carry -= FRAME) seen.push(motion.step(target, FRAME));
    };
    for (const [cards, wait] of steps) { target += cards; run(wait); }
    const stopped = seen.length;
    run(after);
    return { seen, stopped, end: seen.at(-1), target };
}

describe('moving with the wheel', () => {
    it('flows between the steps of a steady turn', () => {
        for (const [cards, wait] of [[0.1, 0.09], [0.25, 0.045], [1, 0.025]]) {
            const { seen, stopped } = turn(Array(30).fill([cards, wait]));
            const moves = seen.slice(20, stopped).map((x, i, all) => x - (all[i - 1] ?? x)).slice(1);
            const mean = moves.reduce((a, b) => a + b) / moves.length;
            assert.ok(Math.min(...moves) > mean * 0.35, `stands still at ${cards}`);
            assert.ok(Math.max(...moves) < mean * 1.7, `jumps at ${cards}`);
        }
    });

    it('does not depend on the frame rate', () => {
        const ends = [1 / 30, 1 / 60, 1 / 144].map(dt => {
            const m = new ListMotion(0);
            m.step(4, dt);
            for (let t = dt; t < 0.2 - 1e-9; t += dt) m.step(4, dt);
            return m.at;
        });
        assert.ok(Math.max(...ends) - Math.min(...ends) < 0.1, ends.join());
    });
});

describe('coming to rest', () => {
    // A turn at a speed that stops dead, so far past a card
    const stops = (cards, wait, past) => turn([...Array(12).fill([cards, wait]), [past, wait]]);
    const back = ({ seen, stopped }) => {
        let furthest = -Infinity, most = 0;
        for (const x of seen.slice(stopped)) { furthest = Math.max(furthest, x); most = Math.max(most, furthest - x); }
        return most;
    };

    it('is always on a card, within 0.7 s', () => {
        for (const [cards, wait] of [[0.5, 0.02], [0.25, 0.045], [0.1, 0.09], [0.05, 0.12]]) {
            for (let past = 0.05; past < 1; past += 0.05) {
                const { seen, stopped, end } = stops(cards, wait, past);
                assert.ok(Math.abs(end - Math.round(end)) < 0.001, `${end}`);
                assert.ok(Math.abs(seen[stopped + 42] - end) < 0.02, `${cards} ${past}`);
            }
        }
    });

    it('does not stand still beside a card first', () => {
        for (let past = 0.05; past < 1; past += 0.05) {
            const { seen, stopped, end } = stops(0.25, 0.045, past);
            let still = 0;
            for (let i = stopped + 1; i < seen.length; i++) {
                const halted = Math.abs(seen[i] - seen[i - 1]) < 0.002 && Math.abs(seen[i] - end) > 0.04;
                still = halted ? still + 1 : 0;
                assert.ok(still <= 2, `at ${past}`);
            }
        }
    });

    it('goes on rather than back after a fast turn', () => {
        for (let past = 0.2; past < 1; past += 0.05) {
            assert.ok(back(stops(0.5, 0.02, past)) < 0.03, `${past}`);
        }
        assert.ok(back(stops(0.5, 0.02, 0.1)) < 0.1);
    });

    it('comes back from a nudge', () => {
        assert.ok(Math.abs(turn([[0.05, 0.1], [0.05, 0.1]]).end - 3) < 0.001);
        assert.ok(Math.abs(turn([[-0.2, 0.1]]).end - 3) < 0.001);
    });

    it('never goes past the ends', () => {
        for (let t = 0; t <= 1; t += 0.05) {
            const m = new ListMotion(t);
            for (let i = 0; i < 5; i++) m.step(t + 0.001 * i, FRAME);
            m.step(0, FRAME);
            assert.equal(Math.abs(m.rest), 0);
            m.step(1, FRAME);
            assert.equal(m.rest, 1);
        }
    });

    it('lets slow steps add up', () => {
        assert.ok(Math.abs(turn(Array(20).fill([0.05, 0.3])).end - 4) < 0.001);
    });

    it('is not moved by being told where it rests', () => {
        const m = new ListMotion(3);
        for (let i = 0; i < 100; i++) m.step(3.3, FRAME);
        m.step(3, FRAME);
        assert.equal(m.quiet, 1);
    });
});

describe('drawing', () => {
    class El {
        constructor() {
            this.dataset = {}; this.style = {}; this.children = []; this._c = new Set();
            this.classList = { add: c => this._c.add(c), contains: c => this._c.has(c),
                toggle: (c, on) => on ? this._c.add(c) : this._c.delete(c) };
        }
        set className(v) { this._c = new Set(v.split(' ')); }
        append(...c) { this.children.push(...c); }
        appendChild(c) { this.children.push(c); c.parent = this; }
        remove() { this.parent.children = this.parent.children.filter(c => c !== this); }
        querySelectorAll() { return this.children.filter(c => !c._c.has('breadcrumb')); }
    }

    function makeList(items) {
        global.document = { createElement: () => new El() };
        const list = Object.create(SmoothArcList.prototype);
        let pictures = 0;
        Object.assign(list, { items, currentIndex: 5, viewMode: 'child', MIDDLE_INDEX: 4,
            container: new El(), config: { parentKey: 'tracks' },
            currentItemDisplay: {}, totalItemsDisplay: {},
            createImageElement: () => { pictures++; return new El(); } });
        return { list, pictures: () => pictures };
    }
    const songs = Array.from({ length: 30 }, (_, i) => ({ id: `t${i}`, name: `${i}` }));

    it('moves the cards it has, and makes one for each that comes', () => {
        const { list, pictures } = makeList(songs);
        list.render();
        const first = pictures(), cards = [...list.container.children];
        for (list.currentIndex = 5; list.currentIndex < 5.45; list.currentIndex += 0.01) list._draw(false);
        assert.deepEqual(list.container.children, cards);
        for (; list.currentIndex < 8.4; list.currentIndex += 0.01) list._draw(false);
        assert.equal(pictures(), first + 3);
        assert.equal(list.container.children.length, 11);
    });

    it('draws both of a song that is there twice', () => {
        const { list } = makeList([...songs.slice(0, 5), ...songs.slice(0, 5)]);
        list.render();
        assert.equal(list.container.children.length, 10);
    });

    it('selects one card, the nearest', () => {
        const { list } = makeList(songs);
        for (list.currentIndex = 5; list.currentIndex < 7; list.currentIndex += 0.07) {
            list._draw(false);
            const on = list.container.children.filter(c => c.classList.contains('selected'));
            assert.equal(on.length, 1);
            assert.equal(on[0].dataset.itemId, `t${Math.round(list.currentIndex)}`);
        }
    });

    it('keeps the playlists behind an opened one, and the one on the left', () => {
        const { list } = makeList(songs);
        list.viewMode = 'parent';
        list.render();
        const before = list.container.children.length;
        list.container.children[0].classList.add('breadcrumb');
        list.viewMode = 'child';
        list.render();
        assert.equal(list.container.children.length, before + 11);
    });
});
