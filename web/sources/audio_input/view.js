/**
 * Audio input preset (record player, line-in, ...).
 *
 * One script for every configured input: the menu loads it once per input, and
 * the script tag's data-preset says which one this run is for.
 *
 * There is nothing to browse, so the view is a status panel. GO starts and
 * pauses the input here; on PLAYING the router forwards GO itself.
 */
(() => {
    const id = document.currentScript?.dataset.preset;
    if (!id) return;

    const POLL_INTERVAL = 2000;
    const elementId = `audio-input-${id}`;
    const url = path =>
        `${window.AppConfig?.audioInputServiceUrl || 'http://localhost:8783'}/${id}${path}`;

    let timer = null;
    let lastRender = null;   // avoids pointless DOM writes
    let busy = false;

    const esc = s => String(s ?? '').replace(/[&<>"]/g, c => (
        { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

    function html(status) {
        if (!status) {
            return `<div class="airplay-headline">Input unavailable</div>
                    <div class="airplay-sub">The audio input service is not responding</div>`;
        }
        const icon = /^[a-z0-9-]+$/.test(status.icon || '') ? status.icon : 'waveform';
        const playing = status.play_state === 'playing';
        const [state, hint] = !status.connected
            ? ['Not connected', 'Check that the input is plugged in']
            : playing ? ['Playing', 'Press GO to pause']
                : [status.play_state === 'paused' ? 'Paused' : 'Ready', 'Press GO to play'];
        return `<i class="ph ph-${icon} audio-input-icon${playing ? ' playing' : ''}"></i>
                <div class="airplay-headline">${esc(status.name)}</div>
                <div class="airplay-sub">${state}</div>
                <div class="airplay-from">${hint}</div>`;
    }

    function render(status) {
        const el = document.getElementById(elementId);
        if (!el) return;
        const next = html(status);
        if (next === lastRender) return;
        lastRender = next;
        el.innerHTML = next;
    }

    async function refresh() {
        try {
            const resp = await fetch(url('/status'));
            render(resp.ok ? await resp.json() : null);
        } catch {
            render(null);
        }
    }

    async function toggle() {
        if (busy) return;
        busy = true;
        try {
            await fetch(url('/command'), {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ command: 'toggle' }),
            });
        } catch { /* refresh() shows that the service is gone */ }
        busy = false;
        refresh();
    }

    const controller = {
        get isActive() { return true; },
        updateMetadata() {},
        handleButton(button) {
            // Only on the input's own page. On PLAYING the router owns GO.
            if (button !== 'go' || !document.getElementById(elementId)) return false;
            toggle();
            return true;
        },
    };

    window.SourcePresets = window.SourcePresets || {};
    window.SourcePresets[id] = {
        controller,
        item: { title: id.replace(/_/g, ' ').toUpperCase(), path: `menu/${id}` },
        after: 'menu/playing',
        view: {
            title: id,
            content: `<div id="${elementId}" class="airplay-status"></div>`,
        },
        onAdd() {},
        onMount() {
            lastRender = null;
            refresh();
            if (timer) clearInterval(timer);
            timer = setInterval(refresh, POLL_INTERVAL);
        },
        onRemove() {
            if (timer) clearInterval(timer);
            timer = null;
            lastRender = null;
        },
        // No playing sub-preset: DEFAULT_PLAYING_PRESET shows the input's name.
    };
})();
