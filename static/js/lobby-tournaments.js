// Tournaments in the lobby: list, create, register, start, details.
// Leans on window.lobby (PokerLobby) for modals, notifications, the socket and
// the variant list; everything else here is self-contained.
class LobbyTournaments {
    constructor(lobby) {
        this.lobby = lobby;
        this.tournaments = [];
        this.structures = [];
        this.detailsId = null;       // tournament shown in the details modal
        this.goingToTable = false;   // guards the one-time redirect when ours starts
        this.bind();
        this.load();
        this.loadStructures();
        // Level clocks and entrant counts move without an event for each tick.
        setInterval(() => this.load(), 20000);
    }

    esc(text) {
        return this.lobby.escapeHtml(String(text ?? ''));
    }

    // ---------------------------------------------------------------- loading

    async load() {
        try {
            const response = await fetch('/api/tournaments');
            const data = await response.json();
            if (!data.success) return;
            this.tournaments = data.tournaments || [];
            this.render();
        } catch (e) {
            console.error('Failed to load tournaments', e);
        }
    }

    async loadStructures() {
        try {
            const data = await (await fetch('/api/tournaments/structures')).json();
            this.structures = data.structures || [];
            const select = document.getElementById('tournament-structure');
            select.innerHTML = this.structures.map(s =>
                `<option value="${this.esc(s.name)}">${this.esc(s.display_name)}</option>`).join('');
            if (this.structures.some(s => s.name === 'turbo')) select.value = 'turbo';
            this.updateFormHints();
        } catch (e) {
            console.error('Failed to load blind structures', e);
        }
    }

    goToTable(tournament) {
        if (!tournament.table_id || this.goingToTable) return;
        this.goingToTable = true;
        this.lobby.showNotification(`${tournament.name} is starting. Taking you to your seat...`, 'success');
        setTimeout(() => { window.location.href = `/table/${tournament.table_id}`; }, 900);
    }

    upsert(tournament) {
        const index = this.tournaments.findIndex(t => t.id === tournament.id);
        if (index === -1) {
            this.tournaments.unshift(tournament);
        } else {
            // Broadcasts are not per-viewer: keep what we know about ourselves.
            const known = this.tournaments[index];
            if (tournament.is_registered === undefined) {
                tournament.is_registered = (tournament.standings || [])
                    .some(e => e.entry_id === window.currentUserId) || false;
                tournament.is_creator = known.is_creator;
            }
            this.tournaments[index] = tournament;
        }
        if (tournament.is_registered === undefined) {
            tournament.is_registered = (tournament.standings || []).some(e => e.entry_id === window.currentUserId);
            tournament.is_creator = tournament.creator_id === window.currentUserId;
        }
        this.render();
        if (this.detailsId === tournament.id) this.renderDetails(tournament);
    }

    // ---------------------------------------------------------------- events

    bind() {
        document.getElementById('create-tournament-btn').addEventListener('click', () => {
            if (!this.lobby.requireLogin()) return;
            this.openCreate();
        });
        document.getElementById('create-tournament-form').addEventListener('submit', (e) => {
            e.preventDefault();
            this.create();
        });
        document.getElementById('tournament-variant-search').addEventListener('input', (e) => {
            this.fillVariants(e.target.value);
        });
        document.getElementById('tournament-variant').addEventListener('change', () => this.onVariantChange());
        for (const id of ['tournament-betting', 'tournament-seats', 'tournament-buyin', 'tournament-structure']) {
            document.getElementById(id).addEventListener('input', () => this.updateFormHints());
        }

        // Cards and the details modal are re-rendered wholesale: delegate.
        document.addEventListener('click', (e) => {
            const button = e.target.closest('[data-tournament-action]');
            if (!button) return;
            e.preventDefault();
            this.act(button.dataset.tournamentAction, button.dataset.tournamentId);
        });

        const socket = this.lobby.socket;
        socket.on('tournament_updated', (data) => {
            if (!data || !data.tournament) return;
            const before = this.tournaments.find(t => t.id === data.tournament.id);
            this.upsert(data.tournament);
            const now = this.tournaments.find(t => t.id === data.tournament.id);
            if (before && before.state === 'registering' && now.state === 'running' && now.is_registered) {
                this.goToTable(now);
            }
        });
        socket.on('tournament_started', (data) => {
            if (data && data.table_id) this.goToTable({ name: data.name, table_id: data.table_id });
        });
    }

    async act(action, id) {
        const tournament = this.tournaments.find(t => t.id === id);
        if (!tournament) return;
        if (action === 'details') return this.showDetails(tournament);
        if (action === 'table') { window.location.href = `/table/${tournament.table_id}`; return; }
        if (!this.lobby.requireLogin()) return;
        if (action === 'cancel' && !window.confirm(`Cancel "${tournament.name}"? Everyone gets their buy-in back.`)) return;

        const body = action === 'start' ? { fill_bots: true } : {};
        try {
            const response = await fetch(`/api/tournaments/${id}/${action}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            const data = await response.json();
            if (!data.success) {
                this.lobby.showNotification(data.error || 'That did not work', 'error');
                return;
            }
            this.setBankroll(data.bankroll);
            this.upsert(data.tournament);
            const messages = {
                register: `Registered for ${tournament.name}`,
                unregister: 'Unregistered. Your buy-in was refunded.',
                cancel: 'Tournament cancelled',
            };
            if (messages[action]) this.lobby.showNotification(messages[action], 'success');
            if (data.tournament.state === 'running' && data.tournament.is_registered) this.goToTable(data.tournament);
        } catch (e) {
            this.lobby.showNotification('That did not work', 'error');
        }
    }

    setBankroll(amount) {
        if (amount === undefined || amount === null) return;
        const el = document.querySelector('.user-info .bankroll');
        if (el) el.textContent = `$${amount}`;
    }

    // ---------------------------------------------------------------- create

    playableVariants() {
        // Single games, plus the fixed mixes (HORSE, 8-Game, ...): a mixed
        // tournament plays one game of its rotation per level.
        return (this.lobby.variants || []).filter(v =>
            v.is_mixed ? (v.rotation || []).length > 0 : (v.betting_structures || []).length > 0);
    }

    openCreate() {
        document.getElementById('tournament-variant-search').value = '';
        this.fillVariants('');
        const select = document.getElementById('tournament-variant');
        if ([...select.options].some(o => o.value === 'hold_em')) select.value = 'hold_em';
        this.onVariantChange();
        this.lobby.showModal('create-tournament-modal');
        document.getElementById('tournament-buyin').value = 100;
        document.getElementById('tournament-allow-bots').checked = true;
    }

    fillVariants(filter) {
        const select = document.getElementById('tournament-variant');
        const previous = select.value;
        const needle = (filter || '').trim().toLowerCase();
        const groups = {};
        for (const v of this.playableVariants()) {
            if (needle && !v.display_name.toLowerCase().includes(needle)) continue;
            (groups[v.category || 'Other'] ||= []).push(v);
        }
        select.innerHTML = Object.keys(groups).sort().map(category =>
            `<optgroup label="${this.esc(category)}">` +
            groups[category].map(v => `<option value="${this.esc(v.name)}">${this.esc(v.display_name)}</option>`).join('') +
            '</optgroup>').join('');
        if ([...select.options].some(o => o.value === previous)) select.value = previous;
        this.onVariantChange();
    }

    onVariantChange() {
        const variant = this.playableVariants().find(v => v.name === document.getElementById('tournament-variant').value);
        const betting = document.getElementById('tournament-betting');
        const seats = document.getElementById('tournament-seats');
        if (!variant) {
            betting.innerHTML = '';
            seats.innerHTML = '';
            return;
        }
        const previousBetting = betting.value;
        const rotationHint = document.getElementById('tournament-rotation-hint');
        if (variant.is_mixed) {
            // Each game in the rotation brings its own betting structure.
            betting.innerHTML = '<option value="Mixed">Mixed</option>';
            betting.disabled = true;
            if (rotationHint) {
                rotationHint.textContent = `A new game each level: ${variant.rotation.join(' \u2192 ')}`;
                rotationHint.style.display = '';
            }
        } else {
            betting.disabled = false;
            if (rotationHint) rotationHint.style.display = 'none';
            betting.innerHTML = variant.betting_structures.map(s =>
                `<option value="${this.esc(s)}">${this.esc(s)}</option>`).join('');
            if (variant.betting_structures.includes(previousBetting)) betting.value = previousBetting;
            else if (variant.betting_structures.includes('No Limit')) betting.value = 'No Limit';
        }

        const low = Math.max(2, variant.min_players || 2);
        const high = Math.max(low, variant.max_players || 9);
        const previousSeats = parseInt(seats.value, 10);
        let html = '';
        for (let n = low; n <= high; n++) {
            html += `<option value="${n}">${n}${n === 2 ? ' (heads-up)' : ''}</option>`;
        }
        seats.innerHTML = html;
        seats.value = String(previousSeats >= low && previousSeats <= high ? previousSeats : Math.min(6, high));
        this.updateFormHints();
    }

    updateFormHints() {
        const structure = this.structures.find(s => s.name === document.getElementById('tournament-structure').value);
        const hint = document.getElementById('tournament-structure-hint');
        if (structure && hint) {
            const minutes = Math.round(structure.level_seconds / 6) / 10;
            hint.textContent = structure.description
                || `${structure.starting_stack.toLocaleString()} chips, ${minutes}-minute levels.`;
        }
        // Antes exist as a choice only where there are blinds and no fixed limit.
        const betting = document.getElementById('tournament-betting').value;
        document.getElementById('tournament-ante-group').style.display =
            (betting === 'Limit' || betting === 'Mixed') ? 'none' : '';

        const seats = parseInt(document.getElementById('tournament-seats').value, 10) || 0;
        const buyIn = parseInt(document.getElementById('tournament-buyin').value, 10) || 0;
        const preview = document.getElementById('tournament-prize-preview');
        if (preview) {
            preview.textContent = seats && buyIn
                ? `Full field of ${seats}: $${(seats * buyIn).toLocaleString()} prize pool.`
                : (seats ? 'Free to enter: no prize pool.' : '');
        }
    }

    async create() {
        const payload = {
            name: document.getElementById('tournament-name').value.trim(),
            variant: document.getElementById('tournament-variant').value,
            betting_structure: document.getElementById('tournament-betting').value,
            seats: parseInt(document.getElementById('tournament-seats').value, 10),
            buy_in: parseInt(document.getElementById('tournament-buyin').value, 10),
            structure: document.getElementById('tournament-structure').value,
            ante_style: document.getElementById('tournament-ante-style').value,
            allow_bots: document.getElementById('tournament-allow-bots').checked,
        };
        try {
            const response = await fetch('/api/tournaments', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload),
            });
            const data = await response.json();
            if (!data.success) {
                this.lobby.showNotification(data.error || data.message || 'Could not create the tournament', 'error');
                return;
            }
            this.lobby.closeModal('create-tournament-modal');
            this.lobby.showNotification('Tournament created. You are registered.', 'success');
            await this.load();
            const created = this.tournaments.find(t => t.id === data.tournament.id);
            if (created) this.showDetails(created);
            this.setBankroll(data.bankroll);
        } catch (e) {
            this.lobby.showNotification('Could not create the tournament', 'error');
        }
    }

    // ---------------------------------------------------------------- render

    stateLabel(t) {
        if (t.state === 'registering') return 'Registering';
        if (t.state === 'running') return `Level ${(t.level_index || 0) + 1}`;
        if (t.state === 'finished') return 'Finished';
        return 'Cancelled';
    }

    money(amount) {
        return `$${Number(amount || 0).toLocaleString()}`;
    }

    actionsFor(t) {
        const id = `data-tournament-id="${this.esc(t.id)}"`;
        const buttons = [];
        if (t.state === 'registering') {
            if (t.is_registered) {
                buttons.push(`<button class="btn btn-outline btn-small" data-tournament-action="unregister" ${id}>Unregister</button>`);
            } else {
                buttons.push(`<button class="btn btn-primary btn-small" data-tournament-action="register" ${id}>Register ${this.money(t.buy_in)}</button>`);
            }
            if (t.is_creator) {
                const label = t.allow_bots && t.entrants < t.max_entrants ? 'Start with bots' : 'Start now';
                if (t.allow_bots || t.entrants >= 2) {
                    buttons.push(`<button class="btn btn-success btn-small" data-tournament-action="start" ${id}>${label}</button>`);
                }
                buttons.push(`<button class="btn btn-danger btn-small" data-tournament-action="cancel" ${id}>Cancel</button>`);
            }
        } else if (t.state === 'running' && t.is_registered && t.table_id) {
            buttons.push(`<button class="btn btn-primary btn-small" data-tournament-action="table" ${id}>Go to table</button>`);
        } else if (t.state === 'running' && t.table_id) {
            buttons.push(`<button class="btn btn-secondary btn-small" data-tournament-action="table" ${id}>Watch</button>`);
        }
        buttons.push(`<button class="btn btn-outline btn-small" data-tournament-action="details" ${id}>Details</button>`);
        return buttons.join('');
    }

    render() {
        const grid = document.getElementById('tournament-grid');
        if (!grid) return;
        const shown = this.tournaments.filter(t => t.state !== 'cancelled');
        if (!shown.length) {
            grid.innerHTML = '<div class="tournament-empty">No tournaments are open. Create one and bots will fill the empty seats.</div>';
            return;
        }
        grid.innerHTML = shown.map(t => {
            const field = t.state === 'running'
                ? `${t.remaining} of ${t.entrants} left`
                : `${t.entrants}/${t.max_entrants} registered`;
            const pool = t.state === 'registering'
                ? `${this.money(t.buy_in * t.max_entrants)} when full`
                : this.money(t.prize_pool);
            return `
            <div class="tournament-card state-${this.esc(t.state)}${t.is_registered ? ' mine' : ''}">
                <div class="tournament-card-head">
                    <span class="tournament-name">${this.esc(t.name)}</span>
                    <span class="tournament-state">${this.esc(this.stateLabel(t))}</span>
                </div>
                <div class="tournament-game">${this.esc(t.variant_display)} &middot; ${this.esc(t.betting_structure)}</div>
                <dl class="tournament-facts">
                    <div><dt>Buy-in</dt><dd>${t.buy_in ? this.money(t.buy_in) : 'Free'}</dd></div>
                    <div><dt>Players</dt><dd>${this.esc(field)}</dd></div>
                    <div><dt>Prize pool</dt><dd>${this.esc(pool)}</dd></div>
                    <div><dt>Blinds</dt><dd>${this.esc(t.structure_display || t.structure)}, ${this.esc(t.level_minutes)} min</dd></div>
                </dl>
                <div class="tournament-actions">${this.actionsFor(t)}</div>
            </div>`;
        }).join('');
    }

    showDetails(tournament) {
        this.detailsId = tournament.id;
        this.renderDetails(tournament);
        this.lobby.showModal('tournament-details-modal');
    }

    renderDetails(t) {
        document.getElementById('tournament-details-title').textContent = t.name;
        const places = ['1st', '2nd', '3rd', '4th', '5th', '6th', '7th', '8th', '9th'];
        const payouts = (t.payouts || []).map((amount, i) =>
            `<li><span>${places[i] || `${i + 1}th`}</span><span>${this.money(amount)}</span></li>`).join('');
        const payoutNote = t.state === 'registering' && !t.payouts_final ? ' <small>(if the field fills)</small>' : '';

        const standings = (t.standings || []).map(e => {
            let status;
            if (e.status === 'busted' || (e.place && e.place > 1)) {
                status = `${places[e.place - 1] || e.place}${e.prize ? ` &middot; ${this.money(e.prize)}` : ''}`;
            } else if (e.place === 1) {
                status = `Winner${e.prize ? ` &middot; ${this.money(e.prize)}` : ''}`;
            } else if (t.state === 'running') {
                status = `${Number(e.chips).toLocaleString()} chips`;
            } else {
                status = 'Registered';
            }
            const tag = e.is_bot ? ' <span class="tournament-bot">bot</span>' : '';
            const you = e.entry_id === window.currentUserId ? ' class="you"' : '';
            return `<li${you}><span>${this.esc(e.name)}${tag}</span><span>${status}</span></li>`;
        }).join('');

        const levels = (t.levels || []).slice(0, 12).map(level => {
            const current = t.state === 'running' && level.number === (t.level_index || 0) + 1 ? ' class="current"' : '';
            return `<li${current}><span>Level ${level.number}</span><span>${this.esc(level.text)}</span></li>`;
        }).join('');

        const clock = t.state === 'running' && t.seconds_to_next_level !== null && t.seconds_to_next_level !== undefined
            ? `<p class="tournament-now">Now: <strong>${this.esc(t.level_text)}</strong> &middot; next level in ${this.formatClock(t.seconds_to_next_level)}</p>`
            : '';

        document.getElementById('tournament-details-body').innerHTML = `
            <p class="tournament-summary">${this.esc(t.variant_display)} &middot; ${this.esc(t.betting_structure)}
                &middot; ${t.max_entrants}-player sit &amp; go &middot; buy-in ${t.buy_in ? this.money(t.buy_in) : 'free'}
                &middot; ${Number(t.starting_stack).toLocaleString()} chips
                ${!['Limit', 'Mixed'].includes(t.betting_structure) ? `&middot; ${t.ante_style === 'big_blind' ? 'big blind ante' : 'traditional antes'}` : ''}</p>
            ${t.rotation ? `<p class="tournament-summary">A new game each level: ${t.rotation.map(g => this.esc(g)).join(' &rarr; ')}</p>` : ''}
            ${clock}
            <div class="tournament-columns">
                <div>
                    <h4>Players (${t.entrants}/${t.max_entrants})</h4>
                    <ul class="tournament-rows">${standings || '<li><span>Nobody yet</span><span></span></li>'}</ul>
                </div>
                <div>
                    <h4>Payouts${payoutNote}</h4>
                    <ul class="tournament-rows">${payouts || '<li><span>No prize pool</span><span></span></li>'}</ul>
                    <h4>Blind levels (${this.esc(t.level_minutes)} min each)</h4>
                    <ul class="tournament-rows tournament-levels">${levels}</ul>
                </div>
            </div>`;
        document.getElementById('tournament-details-actions').innerHTML =
            this.actionsFor(t).replace(/<button[^>]*data-tournament-action="details"[^>]*>.*?<\/button>/, '') +
            '<button type="button" class="btn btn-secondary" onclick="closeModal(\'tournament-details-modal\')">Close</button>';
    }

    formatClock(seconds) {
        const s = Math.max(0, Math.round(seconds));
        return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
    }
}

document.addEventListener('DOMContentLoaded', () => {
    // lobby.js creates window.lobby in its own DOMContentLoaded handler, registered first.
    const start = () => {
        if (!window.lobby) return setTimeout(start, 50);
        window.lobbyTournaments = new LobbyTournaments(window.lobby);
    };
    start();
});
