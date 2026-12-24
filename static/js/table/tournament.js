// Tournament layer for the table page: level/clock HUD in the header, the
// per-turn action clock, the sitting-out notice, and the place/prize modals.
// A cash table never gets a `table_info.tournament` block, so this stays inert.
class PokerTournament {
    constructor(store, socket, timer) {
        this.store = store;
        this.socket = socket;
        this.timer = timer;
        this.info = null;
        this.levelDeadline = null;   // ms timestamp of the next level
        this.turnId = null;          // turn the seat clock is running for
        this.bankTimeout = null;
        this.resultShown = false;
        this.lastLevel = null;

        setInterval(() => this.tick(), 1000);

        socket.on('tournament_eliminated', (data) => this.showEliminated(data));
        socket.on('tournament_finished', (data) => this.showFinished(data));
        socket.on('tournament_sitting_out', () => {
            PokerModals.showNotification('You ran out of time and are sitting out', 'warning');
        });
        socket.on('tournament_cancelled', (data) => {
            PokerModals.showNotification(data.message || 'Tournament cancelled', 'warning', 8000);
            setTimeout(() => { window.location.href = '/'; }, 5000);
        });

        // The notice is re-rendered on every state update: delegate its buttons.
        document.addEventListener('click', (e) => {
            if (e.target.closest('#tournament-back-btn')) {
                this.socket.emit('tournament_sit_out', { table_id: this.store.tableId, sitting_out: false });
            } else if (e.target.closest('#tournament-results-btn')) {
                this.showFinished(null);
            }
        });
    }

    get active() {
        return !!this.info;
    }

    get running() {
        return this.info && this.info.state === 'running';
    }

    isSittingOut(userId) {
        if (!this.info || !this.info.standings) return false;
        return this.info.standings.some(e => e.entry_id === userId && e.status === 'playing' && e.sitting_out);
    }

    // Called with table_info.tournament (or undefined) on every game state update.
    update(info, gameState) {
        this.info = info || null;
        if (!this.info) return;
        document.body.classList.add('tournament-table');

        if (this.info.state === 'running' && this.info.seconds_to_next_level != null) {
            this.levelDeadline = this.info.clock_running ? Date.now() + this.info.seconds_to_next_level * 1000 : null;
        } else {
            this.levelDeadline = null;
        }

        const level = this.info.level ? this.info.level.number : null;
        if (this.lastLevel !== null && level !== null && level > this.lastLevel) {
            PokerModals.showNotification(`Level ${level}: ${this.info.level_text}`, 'info', 6000);
        }
        if (level !== null) this.lastLevel = level;

        this.renderHud();
        this.renderNotice(gameState);
        this.syncTurnClock(gameState);
        this.updateLeaveCopy();
    }

    // ------------------------------------------------------------------- HUD

    renderHud() {
        const details = document.querySelector('.table-details');
        if (!details) return;
        let hud = document.getElementById('tournament-hud');
        if (!hud) {
            hud = document.createElement('div');
            hud.id = 'tournament-hud';
            hud.className = 'tournament-hud';
            details.appendChild(hud);
        }
        const t = this.info;
        const stakes = details.querySelector('.stakes');
        if (stakes && t.level_text) stakes.textContent = t.level_text;
        if (t.state === 'ended') {
            hud.innerHTML = '<span class="tournament-pill">Tournament over</span>';
            return;
        }

        const pills = [];
        if (t.state === 'running') {
            pills.push(`<span class="tournament-pill level" title="Next: ${PokerModals.escapeHtml(t.next_level_text || '')}">`
                + `Level ${t.level.number} <span id="tournament-clock">${this.clockText()}</span></span>`);
        } else if (t.state === 'finished') {
            pills.push('<span class="tournament-pill level">Finished</span>');
        }
        pills.push(`<span class="tournament-pill" title="Players remaining">${t.remaining}/${t.entrants} left</span>`);
        if (t.prize_pool) {
            const payouts = (t.payouts || []).map((p, i) => `${i + 1}: $${p}`).join('   ');
            pills.push(`<span class="tournament-pill" title="${PokerModals.escapeHtml(payouts)}">Prizes $${Number(t.prize_pool).toLocaleString()}</span>`);
        }
        if (t.you && t.you.status === 'playing' && t.state === 'running') {
            pills.push(`<span class="tournament-pill you" title="Average stack ${Number(t.average_stack).toLocaleString()}">`
                + `You: ${this.ordinal(t.you.rank)} of ${t.remaining}</span>`);
            pills.push(`<span class="tournament-pill" title="Extra thinking time, used when your clock runs out">Time bank ${t.you.time_bank}s</span>`);
        }
        hud.innerHTML = pills.join('');
    }

    clockText() {
        // The clock has passed this level; the blinds go up with the next deal.
        if (this.info && this.info.state === 'running' && this.info.seconds_to_next_level === 0) return 'up next hand';
        if (!this.levelDeadline) return '';
        const s = Math.max(0, Math.round((this.levelDeadline - Date.now()) / 1000));
        return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
    }

    tick() {
        if (!this.info) return;
        const clock = document.getElementById('tournament-clock');
        if (clock) clock.textContent = this.clockText();
    }

    ordinal(n) {
        const tens = n % 100;
        if (tens >= 11 && tens <= 13) return `${n}th`;
        return `${n}${{ 1: 'st', 2: 'nd', 3: 'rd' }[n % 10] || 'th'}`;
    }

    // ---------------------------------------------------------------- notice

    renderNotice(gameState) {
        const container = document.querySelector('.poker-table-container');
        if (!container) return;
        let notice = document.getElementById('tournament-notice');
        if (!notice) {
            notice = document.createElement('div');
            notice.id = 'tournament-notice';
            notice.className = 'tournament-notice';
            container.appendChild(notice);
        }
        const t = this.info;
        const phase = gameState ? gameState.game_phase : null;
        const betweenHands = !phase || phase === 'waiting' || phase === 'complete';
        let html = '';
        if (t.state === 'finished' || t.state === 'ended') {
            html = '<span>The tournament is over.</span>'
                + (t.state === 'finished' ? '<button class="btn btn-primary btn-sm" id="tournament-results-btn">Results</button>' : '')
                + '<a class="btn btn-secondary btn-sm" href="/">Back to lobby</a>';
        } else if (t.you && t.you.status === 'busted') {
            html = `<span>You finished ${this.ordinal(t.you.place)}${t.you.prize ? ` and won $${t.you.prize}` : ''}. You can keep watching.</span>`
                + '<a class="btn btn-secondary btn-sm" href="/">Back to lobby</a>';
        } else if (t.you && t.you.sitting_out) {
            html = '<span>You are sitting out. Your hands are folded and your blinds are still posted.</span>'
                + '<button class="btn btn-primary btn-sm" id="tournament-back-btn">I\'m back</button>';
        } else if (t.state === 'running' && !t.you) {
            html = '<span>You are watching this tournament.</span>'
                + '<a class="btn btn-secondary btn-sm" href="/">Back to lobby</a>';
        } else if (t.state === 'running' && betweenHands) {
            html = `<span>${t.hands_played ? 'Next hand coming up' : 'Tournament starting. Good luck!'}</span>`;
        }
        if (notice.dataset.html !== html) {
            notice.dataset.html = html;
            notice.innerHTML = html;
        }
        notice.classList.toggle('hidden', !html);
    }

    // ------------------------------------------------------------ turn clock

    syncTurnClock(gameState) {
        const turn = this.info.turn;
        if (!turn || !gameState || !gameState.current_player) {
            this.clearTurnClock();
            return;
        }
        if (this.turnId === turn.id && this.timer.currentPlayerId === turn.player_id) {
            this.timer._updateTimerBar();  // seats were re-rendered; redraw the bar
            return;
        }
        this.clearTurnClock();
        this.turnId = turn.id;
        if (turn.seconds_left > 0) {
            this.timer.start(turn.seconds_left, turn.player_id);
            if (turn.bank_left > 0) {
                this.bankTimeout = setTimeout(() => {
                    if (this.turnId === turn.id) this.timer.start(turn.bank_left, turn.player_id);
                }, turn.seconds_left * 1000);
            }
        } else if (turn.bank_left > 0) {
            this.timer.start(turn.bank_left, turn.player_id);
        }
    }

    clearTurnClock() {
        if (this.bankTimeout) clearTimeout(this.bankTimeout);
        this.bankTimeout = null;
        this.turnId = null;
        this.timer.stop();
    }

    // ---------------------------------------------------------------- modals

    updateLeaveCopy() {
        const body = document.querySelector('#leave-table-modal .modal-body');
        if (!body || body.dataset.tournament) return;
        body.dataset.tournament = '1';
        body.innerHTML = '<p>Leave the tournament table?</p>'
            + '<p>Your seat and chips stay in the tournament. You will sit out, your hands will be folded and '
            + 'your blinds posted until you come back. Tournament chips cannot be cashed out.</p>';
    }

    ensureModal() {
        let modal = document.getElementById('tournament-result-modal');
        if (modal) return modal;
        modal = document.createElement('div');
        modal.id = 'tournament-result-modal';
        modal.className = 'modal';
        modal.innerHTML = `
            <div class="modal-content">
                <div class="modal-header">
                    <h3 id="tournament-result-title"></h3>
                    <button class="modal-close" onclick="closeModal('tournament-result-modal')">&times;</button>
                </div>
                <div class="modal-body" id="tournament-result-body"></div>
                <div class="modal-footer">
                    <button type="button" class="btn btn-secondary" onclick="closeModal('tournament-result-modal')">Keep watching</button>
                    <a class="btn btn-primary" href="/">Back to lobby</a>
                </div>
            </div>`;
        document.body.appendChild(modal);
        return modal;
    }

    showEliminated(data) {
        this.ensureModal();
        document.getElementById('tournament-result-title').textContent = `You finished ${this.ordinal(data.place)}`;
        const prize = data.prize
            ? `<p class="tournament-prize">You won <strong>$${Number(data.prize).toLocaleString()}</strong>. It has been added to your bankroll.</p>`
            : '<p>No prize this time.</p>';
        document.getElementById('tournament-result-body').innerHTML =
            `<p>${PokerModals.escapeHtml(data.name || 'Tournament')}: ${this.ordinal(data.place)} of ${data.entrants}.</p>${prize}`;
        PokerModals.showModal('tournament-result-modal');
        this.refreshBankroll();
    }

    showFinished(data) {
        // After a page reload there is no event to replay: the table's own
        // tournament block carries the same standings.
        const t = data || this.lastFinished || this.info;
        if (!t || !t.standings) return;
        this.lastFinished = t;
        this.ensureModal();
        const rows = (t.standings || []).slice().sort((a, b) => (a.place || 99) - (b.place || 99)).map(e => {
            const me = e.entry_id === this.store.currentUser?.id ? ' class="you"' : '';
            return `<li${me}><span>${this.ordinal(e.place || 1)}</span><span>${PokerModals.escapeHtml(e.name)}</span>`
                + `<span>${e.prize ? `$${Number(e.prize).toLocaleString()}` : ''}</span></li>`;
        }).join('');
        const winner = (t.standings || []).find(e => e.place === 1);
        document.getElementById('tournament-result-title').textContent =
            winner ? `${winner.name} wins ${t.name}` : `${t.name} is over`;
        const me = (t.standings || []).find(e => e.entry_id === this.store.currentUser?.id);
        const mine = me && me.place
            ? `<p class="tournament-prize">You finished ${this.ordinal(me.place)}`
                + `${me.prize ? ` and won <strong>$${Number(me.prize).toLocaleString()}</strong>` : ''}.</p>`
            : '';
        document.getElementById('tournament-result-body').innerHTML = `${mine}<ul class="tournament-results">${rows}</ul>`;
        PokerModals.showModal('tournament-result-modal');
        this.refreshBankroll();
    }

    async refreshBankroll() {
        try {
            const data = await (await fetch('/auth/me')).json();
            // /auth/me nests the user record: { user: { user: {...}, ... } }
            const user = data.user && data.user.user ? data.user.user : data.user;
            const bankroll = user ? user.bankroll : undefined;
            const el = document.querySelector('.user-info .bankroll');
            if (el && bankroll !== undefined) el.textContent = `$${bankroll}`;
        } catch (e) { /* stale header is harmless */ }
    }
}
