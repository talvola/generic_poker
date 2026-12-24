"""Sit-and-go tournaments through the online layer (no browser, no timers).

The tournament manager normally deals hands and enforces the action clock on
background timers. Here ``auto_schedule`` is off and the bot loop is stubbed,
so each test deals hands and plays every seat itself — deterministic and fast.
"""

import random
import uuid

import pytest
from flask import Flask, g
from flask_socketio import SocketIO
from sqlalchemy.pool import StaticPool

from generic_poker.game.game_state import GameState
from generic_poker.tournament import TournamentError
from online_poker.auth import init_login_manager
from online_poker.database import db
from online_poker.models.table import PokerTable
from online_poker.models.table_access import TableAccess
from online_poker.models.tournament import Tournament, TournamentEntry
from online_poker.models.transaction import Transaction
from online_poker.models.user import User
from online_poker.routes.admin_routes import _end_tournament_at
from online_poker.routes.auth_routes import auth_bp
from online_poker.routes.game_routes import game_bp
from online_poker.routes.lobby_routes import lobby_bp
from online_poker.routes.table_routes import table_bp
from online_poker.routes.tournament_routes import tournament_bp
from online_poker.services.bot_action_service import BotActionService
from online_poker.services.game_orchestrator import GameOrchestrator, game_orchestrator
from online_poker.services.player_action_manager import player_action_manager
from online_poker.services.simple_bot import SimpleBot, bot_manager
from online_poker.services.table_access_manager import TableAccessManager
from online_poker.services.table_manager import TableManager
from online_poker.services.tournament_manager import tournament_manager
from online_poker.services.user_manager import UserManager
from online_poker.services.websocket_manager import get_websocket_manager, init_websocket_manager


@pytest.fixture
def app(monkeypatch):
    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        SECRET_KEY="test-secret-key",
        SQLALCHEMY_DATABASE_URI="sqlite://",
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SQLALCHEMY_ENGINE_OPTIONS={"connect_args": {"check_same_thread": False}, "poolclass": StaticPool},
        RATELIMIT_ENABLED=False,
        RATELIMIT_TABLE_CREATE="1000/hour",
        BOT_TYPE="simple",
    )
    db.init_app(app)
    init_login_manager(app)
    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(lobby_bp)
    app.register_blueprint(tournament_bp)
    app.register_blueprint(table_bp, url_prefix="/table")
    app.register_blueprint(game_bp, url_prefix="/game")
    init_websocket_manager(SocketIO(app, logger=False, engineio_logger=False))

    @app.before_request
    def _forget_cached_user():
        # Flask-Login caches current_user on g, and the fixture's app context
        # outlives a request — without this every client is the last one seen.
        g.pop("_login_user", None)

    # No background work: the tests deal hands and act for every seat.
    monkeypatch.setattr(tournament_manager, "auto_schedule", False)
    monkeypatch.setattr(BotActionService, "trigger_bot_actions_if_needed", staticmethod(lambda table_id: None))

    with app.app_context():
        db.create_all()
        yield app
        for attr in ("directors", "table_tournaments", "tournament_tables", "time_banks", "turns"):
            getattr(tournament_manager, attr).clear()
        game_orchestrator.sessions.clear()
        bot_manager.bots.clear()
        db.session.remove()
        db.drop_all()


def make_user(name: str, bankroll: int = 1000) -> User:
    username = f"{name}_{uuid.uuid4().hex[:6]}"
    user = UserManager.create_user(username, f"{username}@test.com", "password123")
    user.bankroll = bankroll
    db.session.commit()
    return user


def new_sng(creator: User, **overrides) -> Tournament:
    data = {
        "name": "Test SNG",
        "variant": "hold_em",
        "betting_structure": "no-limit",
        "seats": 6,
        "buy_in": 100,
        "structure": "hyper",
    }
    data.update(overrides)
    return tournament_manager.create(creator, data)


def play_hand(table_id: str, rng: random.Random, humans_time_out: bool = True) -> None:
    """Deal one hand and play it out. Bots act like the bot loop does; humans
    run out of time (the action clock checks or folds for them)."""
    assert tournament_manager.deal_next_hand(table_id), "tournament refused to deal"
    session = game_orchestrator.get_session(table_id)
    director = tournament_manager.director_for_table(table_id)
    for _ in range(500):
        game = session.game
        if not director.hand_in_progress(1):
            return  # all-in from the blinds: the deal itself finished the hand
        if game.state == GameState.COMPLETE:
            break
        player = game.current_player
        assert player is not None, f"nobody to act in state {game.state}"
        if bot_manager.is_bot(player.id):
            decision = bot_manager.get_bot(player.id).choose_action_full(
                game.get_valid_actions(player.id), game, player.id
            )
            ok, message, result = session.process_player_action(
                player.id, decision.action, decision.amount or 0, cards=decision.cards
            )
            assert ok, message
            if result.advance_step and game.state != GameState.COMPLETE:
                game._next_step()
                GameOrchestrator.advance_through_non_player_steps(game)
        else:
            assert humans_time_out
            tournament_manager.on_state_broadcast(table_id)
            turn = tournament_manager.turns[table_id]
            assert turn.player_id == player.id
            assert tournament_manager.expire_turn(table_id, turn.key)
    else:
        raise AssertionError("hand did not finish")
    if director.hand_in_progress(1) and session.game.get_hand_results():
        # The bot loop's completion path; a human's action completes via PlayerActionManager.
        player_action_manager._handle_hand_completion(table_id, session)


SECONDS_PER_HAND = 20


def play_out(tournament: Tournament, seed: int = 1, max_hands: int = 400) -> None:
    random.seed(seed)
    rng = random.Random(seed)
    table_id = tournament_manager.tournament_tables[tournament.id]
    director = tournament_manager.directors[tournament.id]
    for hand in range(max_hands):
        if tournament.state != Tournament.STATE_RUNNING:
            return
        # No timers run here, so move the tournament clock by hand: without
        # rising blinds a split-pot game can need more hands than the cap.
        director.clock.set_elapsed(max(director.clock.elapsed(), hand * SECONDS_PER_HAND))
        play_hand(table_id, rng)
    raise AssertionError("tournament did not finish")


class TestRegistration:
    def test_create_registers_creator_and_debits_buy_in(self, app):
        alice = make_user("alice")
        t = new_sng(alice)
        assert t.state == Tournament.STATE_REGISTERING
        assert alice.bankroll == 900
        assert [e.user_id for e in t.entries] == [alice.id]
        buyins = Transaction.query.filter_by(transaction_type=Transaction.TYPE_TOURNAMENT_BUYIN).all()
        assert [(b.user_id, b.amount, b.tournament_id) for b in buyins] == [(alice.id, -100, t.id)]

    def test_cannot_afford(self, app):
        poor = make_user("poor", bankroll=50)
        with pytest.raises(TournamentError, match="need"):
            new_sng(poor)
        db.session.rollback()
        assert poor.bankroll == 50
        assert Tournament.query.count() == 0

    def test_no_double_registration(self, app):
        alice = make_user("alice")
        t = new_sng(alice)
        with pytest.raises(TournamentError):
            tournament_manager.register(t, alice)
        assert alice.bankroll == 900

    def test_unregister_refunds(self, app):
        alice, bob = make_user("alice"), make_user("bob")
        t = new_sng(alice)
        tournament_manager.register(t, bob)
        assert bob.bankroll == 900
        tournament_manager.unregister(t, bob)
        assert bob.bankroll == 1000
        assert [e.user_id for e in t.entries] == [alice.id]

    def test_cancel_refunds_everyone(self, app):
        alice, bob = make_user("alice"), make_user("bob")
        t = new_sng(alice)
        tournament_manager.register(t, bob)
        with pytest.raises(TournamentError, match="creator"):
            tournament_manager.cancel(t, bob)
        tournament_manager.cancel(t, alice)
        assert t.state == Tournament.STATE_CANCELLED
        assert (alice.bankroll, bob.bankroll) == (1000, 1000)

    def test_only_creator_starts(self, app):
        alice, bob = make_user("alice"), make_user("bob")
        t = new_sng(alice)
        tournament_manager.register(t, bob)
        with pytest.raises(TournamentError, match="creator"):
            tournament_manager.start_requested(t, bob, fill_bots=True)
        assert t.state == Tournament.STATE_REGISTERING

    def test_needs_two_players_without_bots(self, app):
        alice = make_user("alice")
        t = new_sng(alice)
        with pytest.raises(TournamentError, match="at least"):
            tournament_manager.start_requested(t, alice, fill_bots=False)

    def test_starts_by_itself_when_full(self, app):
        alice, bob = make_user("alice"), make_user("bob")
        t = new_sng(alice, seats=2)
        tournament_manager.register(t, bob)
        assert t.state == Tournament.STATE_RUNNING
        assert tournament_manager.tournament_tables[t.id]

    @pytest.mark.parametrize(
        "bad",
        [
            {"name": ""},
            {"variant": "no_such_game"},
            {"betting_structure": "spread"},
            {"seats": 1},
            {"seats": 40},
            {"buy_in": -5},
            {"structure": "../../etc/passwd"},
            {"ante_style": "weird"},
            {"level_seconds": 5},
        ],
    )
    def test_bad_settings_rejected(self, app, bad):
        alice = make_user("alice")
        with pytest.raises(TournamentError):
            new_sng(alice, **bad)
        db.session.rollback()
        assert alice.bankroll == 1000


class TestStart:
    def test_bots_fill_and_fund_the_prize_pool(self, app):
        alice = make_user("alice")
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)

        assert t.state == Tournament.STATE_RUNNING
        assert len(t.entries) == 6 and sum(e.is_bot for e in t.entries) == 5
        director = tournament_manager.directors[t.id]
        assert director.prize_pool == 600  # bots are house-funded entries
        assert sum(director.payouts) == 600

        table = db.session.get(PokerTable, tournament_manager.tournament_tables[t.id])
        assert table.tournament_id == t.id
        session = game_orchestrator.get_session(table.id)
        stacks = {p.stack for p in session.game.table.players.values()}
        assert stacks == {t.starting_stack} and len(session.game.table.players) == 6
        # Seats in the game match the draw
        for entry in t.entries:
            assert session.game.table.layout.get_player_seat(entry.player_id) == entry.seat

    def test_table_is_not_a_cash_table(self, app):
        alice, carol = make_user("alice"), make_user("carol")
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]

        assert all(row["id"] != table_id for row in TableManager.get_public_tables())
        ok, message, _ = TableAccessManager.join_table(carol.id, table_id, 100)
        assert not ok and "tournament" in message.lower()
        assert carol.bankroll == 1000
        ok, message, _ = TableAccessManager.rebuy(alice.id, table_id, 100)
        assert not ok
        # No bot can be added through the cash-table path either
        assert db.session.get(PokerTable, table_id).allow_bots is False

    def test_chips_never_become_bankroll(self, app):
        alice = make_user("alice")
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]
        play_hand(table_id, random.Random(3))

        access = TableAccess.query.filter_by(table_id=table_id, user_id=alice.id).one()
        assert access.current_stack == 0
        TableAccessManager.update_player_stack(alice.id, table_id, 5000)
        assert access.current_stack == 0
        # Even the raw cash-out path pays nothing
        TableAccessManager.leave_table(alice.id, table_id)
        assert alice.bankroll == 900


class TestPlay:
    def test_full_sit_and_go(self, app):
        alice, bob = make_user("alice"), make_user("bob")
        t = new_sng(alice)
        tournament_manager.register(t, bob)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        director = tournament_manager.directors[t.id]
        table_id = tournament_manager.tournament_tables[t.id]

        play_out(t, seed=11)

        assert t.state == Tournament.STATE_FINISHED and t.finished_at
        entries = TournamentEntry.query.filter_by(tournament_id=t.id).all()
        # Players who bust on the same hand from equal stacks tie for a place.
        places = sorted(e.place for e in entries)
        assert len(places) == 6 and places.count(1) == 1 and all(1 <= p <= 6 for p in places)
        assert sum(e.prize for e in entries) == 600
        winner = next(e for e in entries if e.place == 1)
        assert winner.chips == 6 * t.starting_stack
        assert all(e.chips == 0 for e in entries if e.place != 1)

        # Humans end with bankroll = start - buy-in + own prize, and a ledger row for each prize
        for user in (alice, bob):
            entry = next(e for e in entries if e.user_id == user.id)
            assert user.bankroll == 900 + entry.prize
            prizes = Transaction.query.filter_by(
                user_id=user.id, transaction_type=Transaction.TYPE_TOURNAMENT_PRIZE
            ).all()
            assert sum(p.amount for p in prizes) == entry.prize
        # Tournament chips never leaked into a seat record
        assert all((a.current_stack or 0) == 0 for a in TableAccess.query.filter_by(table_id=table_id))
        assert director.hands_played == t.hands_played > 0

    def test_absent_human_is_blinded_off_not_removed(self, app):
        alice = make_user("alice")
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]
        director = tournament_manager.directors[t.id]
        session = game_orchestrator.get_session(table_id)

        ok, message = get_websocket_manager().perform_leave(alice.id, alice.username, table_id)
        assert ok and "sitting out" in message.lower()
        assert director.entries[alice.id].sitting_out
        assert alice.id in session.game.table.players  # still seated, still has chips
        assert alice.bankroll == 900

        start = director.entries[alice.id].chips
        rng = random.Random(5)
        for _ in range(12):
            if t.state != Tournament.STATE_RUNNING or alice.id not in session.game.table.players:
                break
            play_hand(table_id, rng)
        assert director.entries[alice.id].chips < start  # the blinds took chips

    def test_eliminated_human_becomes_spectator(self, app):
        alice = make_user("alice")
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]
        play_out(t, seed=2)
        entry = TournamentEntry.query.filter_by(tournament_id=t.id, user_id=alice.id).one()
        access = TableAccess.query.filter_by(table_id=table_id, user_id=alice.id).one()
        if entry.place != 1:
            assert access.is_spectator and access.is_active and access.seat_number is None

    def test_new_level_rebuilds_the_game_between_hands(self, app):
        alice = make_user("alice")
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]
        director = tournament_manager.directors[t.id]
        session = game_orchestrator.get_session(table_id)

        play_hand(table_id, random.Random(1))
        level_one = director.config.structure.level(0)
        assert session.game.big_blind == level_one.big_blind

        before = {pid: p.stack for pid, p in session.game.table.players.items()}
        seats = {pid: session.game.table.layout.get_player_seat(pid) for pid in before}
        director.clock.set_elapsed(level_one.duration_seconds + 1)
        assert tournament_manager.deal_next_hand(table_id)

        level_two = director.config.structure.level(1)
        game = session.game
        assert game.big_blind == level_two.big_blind and level_two.big_blind > level_one.big_blind
        assert {pid: game.table.layout.get_player_seat(pid) for pid in before} == seats
        # Every chip carried across: stacks + what is already in the pot
        assert sum(p.stack for p in game.table.players.values()) + game.betting.get_total_pot() == sum(before.values())

    def test_time_bank_is_spent_by_a_timeout(self, app):
        alice = make_user("alice")
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]
        director = tournament_manager.directors[t.id]
        assert tournament_manager.time_banks[(t.id, alice.id)] > 0

        rng = random.Random(8)
        for _ in range(8):
            play_hand(table_id, rng)
            if director.entries[alice.id].sitting_out or t.state != Tournament.STATE_RUNNING:
                break
        assert director.entries[alice.id].sitting_out
        assert tournament_manager.time_banks[(t.id, alice.id)] == 0

        # Coming back deals them in again
        assert tournament_manager.set_sitting_out(table_id, alice.id, False)
        assert not director.entries[alice.id].sitting_out

    def test_returning_mid_turn_gets_a_full_clock(self, app):
        alice = make_user("alice")
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]
        session = game_orchestrator.get_session(table_id)
        tournament_manager.set_sitting_out(table_id, alice.id, True)

        # Play until it is the absent human's turn, armed on the short clock.
        for _ in range(40):
            if not tournament_manager.directors[t.id].hand_in_progress(1):
                assert tournament_manager.deal_next_hand(table_id)
            game = session.game
            player = game.current_player
            if game.state == GameState.COMPLETE or player is None:
                player_action_manager._handle_hand_completion(table_id, session)
                continue
            if player.id == alice.id:
                break
            decision = bot_manager.get_bot(player.id).choose_action_full(
                game.get_valid_actions(player.id), game, player.id
            )
            ok, _, result = session.process_player_action(
                player.id, decision.action, decision.amount or 0, cards=decision.cards
            )
            assert ok
            if result.advance_step and game.state != GameState.COMPLETE:
                game._next_step()
                GameOrchestrator.advance_through_non_player_steps(game)
        assert session.game.current_player.id == alice.id

        tournament_manager.on_state_broadcast(table_id)
        short = tournament_manager.turns[table_id]
        assert short.base_seconds < tournament_manager.action_seconds

        tournament_manager.set_sitting_out(table_id, alice.id, False)
        fresh = tournament_manager.turns[table_id]
        assert fresh is not short and fresh.key == short.key
        assert fresh.base_seconds == tournament_manager.action_seconds
        # Acting on that clock keeps them in
        view = tournament_manager.table_view(table_id, alice.id)
        assert view["turn"]["player_id"] == alice.id and view["you"]["sitting_out"] is False

    def test_table_shows_the_level_it_is_playing(self, app):
        alice = make_user("alice")
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]
        director = tournament_manager.directors[t.id]
        assert tournament_manager.deal_next_hand(table_id)

        # The clock moves into level 2 in the middle of the hand.
        director.clock.set_elapsed(director.config.structure.level(0).duration_seconds + 5)
        view = tournament_manager.table_view(table_id, alice.id)
        assert view["level"]["number"] == 1 and view["level_text"] == "blinds 10/20"
        assert view["seconds_to_next_level"] == 0

    def test_hand_decided_by_the_blinds_alone_still_completes(self, app):
        """A stack smaller than the blind is all-in before anyone acts, so the
        hand reaches showdown inside the deal. It must still count."""
        alice, bob = make_user("alice"), make_user("bob")
        t = new_sng(alice, seats=2)
        tournament_manager.register(t, bob)  # full: starts by itself
        table_id = tournament_manager.tournament_tables[t.id]
        director = tournament_manager.directors[t.id]
        session = game_orchestrator.get_session(table_id)

        # Leave bob with less than a small blind.
        total = 2 * t.starting_stack
        for user, chips in ((alice, total - 3), (bob, 3)):
            session.game.table.players[user.id].stack = chips
            director.entries[user.id].chips = chips

        assert tournament_manager.deal_next_hand(table_id)
        assert session.game.state in (GameState.COMPLETE, GameState.WAITING)  # nobody had a decision
        assert director.hands_played == 1 and not director.hand_in_progress(1)
        assert director.total_chips() == total
        if t.state == Tournament.STATE_FINISHED:  # the short stack lost
            assert sorted(e.place for e in t.entries) == [1, 2]
            assert alice.bankroll + bob.bankroll == 2000
        else:  # it doubled up (or chopped the pot) and plays on
            assert director.entries[bob.id].chips in (6, 3)

    def test_restart_refunds_a_running_tournament(self, app):
        alice, bob = make_user("alice"), make_user("bob")
        t = new_sng(alice)
        tournament_manager.register(t, bob)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        # Simulate the process dying: all in-memory state is gone.
        for attr in ("directors", "table_tournaments", "tournament_tables", "turns"):
            getattr(tournament_manager, attr).clear()
        game_orchestrator.sessions.clear()

        assert tournament_manager.recover_interrupted() == 1
        assert t.state == Tournament.STATE_CANCELLED
        assert (alice.bankroll, bob.bankroll) == (1000, 1000)

    @pytest.mark.parametrize(
        "variant,structure",
        [("hold_em", "limit"), ("omaha_8", "pot-limit"), ("7_card_stud", "limit"), ("razz", "limit")],
    )
    def test_other_games(self, app, variant, structure):
        alice = make_user("alice")
        t = new_sng(alice, variant=variant, betting_structure=structure, seats=5)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        play_out(t, seed=4, max_hands=600)
        assert t.state == Tournament.STATE_FINISHED
        assert sum(e.prize for e in t.entries) == 500


class TestHttp:
    def _login(self, app, user):
        client = app.test_client()
        response = client.post("/auth/api/login", json={"username": user.username, "password": "password123"})
        assert response.status_code == 200
        return client

    def test_http_flow(self, app):
        alice, bob = make_user("alice"), make_user("bob")
        a, b = self._login(app, alice), self._login(app, bob)

        assert app.test_client().post("/api/tournaments", json={}).status_code == 401
        assert a.get("/api/tournaments/structures").get_json()["structures"]

        created = a.post(
            "/api/tournaments",
            json={"name": "HTTP SNG", "variant": "hold_em", "betting_structure": "no-limit", "seats": 6, "buy_in": 50},
        )
        assert created.status_code == 201, created.get_json()
        tid = created.get_json()["tournament"]["id"]
        assert created.get_json()["tournament"]["is_registered"] is True

        joined = b.post(f"/api/tournaments/{tid}/register").get_json()
        assert joined["success"] and joined["bankroll"] == 950 and joined["tournament"]["entrants"] == 2
        assert b.post(f"/api/tournaments/{tid}/register").status_code == 400
        assert b.post(f"/api/tournaments/{tid}/start", json={}).status_code == 400  # not the creator

        listing = b.get("/api/tournaments").get_json()["tournaments"]
        assert [t["id"] for t in listing] == [tid] and listing[0]["is_registered"]

        started = a.post(f"/api/tournaments/{tid}/start", json={"fill_bots": True}).get_json()
        assert started["success"], started
        view = started["tournament"]
        assert view["state"] == "running" and view["table_id"] and view["prize_pool"] == 300
        assert view["level_text"].startswith("blinds")

        # The tournament table is not in the cash lobby
        tables = a.get("/api/tables").get_json()["tables"]
        assert view["table_id"] not in [row["id"] for row in tables]
        assert b.post(f"/api/tournaments/{tid}/unregister").status_code == 400
        assert a.get("/api/tournaments/nope").status_code == 404

    def test_game_state_carries_tournament_block(self, app):
        from online_poker.services.game_state_manager import GameStateManager

        alice = make_user("alice")
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]
        assert tournament_manager.deal_next_hand(table_id)

        state = GameStateManager.generate_game_state_view(table_id, alice.id).to_dict()
        block = state["table_info"]["tournament"]
        assert block["id"] == t.id and block["remaining"] == 6 and block["prize_pool"] == 600
        assert block["you"]["status"] == "playing" and block["you"]["chips"] == t.starting_stack
        assert len(state["players"]) == 6
        assert SimpleBot.is_bot_player(next(p for p in state["players"] if p["user_id"] != alice.id)["user_id"])


class TestCashTablesUnaffected:
    """The cash paths the tournament work touched still behave as before."""

    def _cash_table(self, alice, bob, *more):
        from generic_poker.game.betting import BettingStructure
        from online_poker.models.table_config import TableConfig

        table = TableManager().create_table(
            alice.id,
            TableConfig(
                name="Cash",
                variant="hold_em",
                betting_structure=BettingStructure.NO_LIMIT,
                stakes={"small_blind": 1, "big_blind": 2},
                max_players=2 if not more else 6,
                is_private=False,
                allow_bots=False,
            ),
        )
        ok, message, session = game_orchestrator.create_session(table.id)
        assert ok, message
        for seat, user in enumerate((alice, bob, *more), start=1):
            ok, message, _ = TableAccessManager.join_table(user.id, table.id, 100, seat_number=seat)
            assert ok, message
            session.add_player(user.id, user.username, 100, seat_number=seat)
        return table, session

    def test_cash_table_listed_and_stacks_sync(self, app):
        alice, bob = make_user("alice"), make_user("bob")
        table, _ = self._cash_table(alice, bob)
        assert table.tournament_id is None
        assert table.id in [row["id"] for row in TableManager.get_public_tables()]
        assert TableAccessManager.update_player_stack(alice.id, table.id, 250)
        assert TableAccess.query.filter_by(table_id=table.id, user_id=alice.id).one().current_stack == 250
        assert tournament_manager.table_view(table.id, alice.id) is None

    def test_hand_decided_by_the_blinds_is_completed(self, app):
        """Both players all-in from the blinds: the hand ends inside the deal and
        used to skip the completion hook (no showdown, no stack sync)."""
        alice, bob = make_user("alice"), make_user("bob")
        table, session = self._cash_table(alice, bob)
        session.game.table.players[alice.id].stack = 1
        session.game.table.players[bob.id].stack = 1

        get_websocket_manager()._begin_hand(table.id, session)

        assert session.game.state == GameState.COMPLETE
        assert session.hands_played == 1
        stacks = {
            a.user_id: a.current_stack for a in TableAccess.query.filter_by(table_id=table.id, is_spectator=False)
        }
        assert sorted(stacks.values()) in ([0, 2], [1, 1])
        assert stacks == {p.id: p.stack for p in session.game.table.players.values()}

    def test_a_dropped_socket_does_not_freeze_a_two_player_hand(self, app):
        """One brief disconnect pauses a two-player game. The pause used to
        reject the returning player's own action, so the hand never resumed."""
        from generic_poker.game.game_state import PlayerAction

        alice, bob = make_user("alice"), make_user("bob")
        table, session = self._cash_table(alice, bob)
        get_websocket_manager()._begin_hand(table.id, session)
        actor = session.game.current_player.id
        other = bob.id if actor == alice.id else alice.id

        session.handle_player_disconnect(actor)
        assert session.is_paused

        action, amount, _ = next(a for a in session.game.get_valid_actions(actor) if a[0] == PlayerAction.CALL)
        ok, message, _ = session.process_player_action(actor, action, amount or 0)
        assert ok, message
        assert not session.is_paused and actor in session.connected_players

        # The other player drops and comes back to the table room without acting.
        session.handle_player_disconnect(other)
        assert session.is_paused
        assert session.mark_player_present(other)
        assert not session.is_paused and not session.disconnected_players

        # Somebody who is not in the hand cannot lift a pause.
        session.handle_player_disconnect(other)
        assert not session.mark_player_present("stranger") and session.is_paused

    def test_leaving_after_a_dropped_socket_takes_the_chips_out_of_play(self, app):
        """A player whose socket dropped and who then leaves is cashed out, so
        the engine must stop holding their chips and they cannot be revived."""
        alice, bob = make_user("alice"), make_user("bob")
        table, session = self._cash_table(alice, bob)
        get_websocket_manager()._begin_hand(table.id, session)
        before = db.session.get(User, alice.id).bankroll

        session.handle_player_disconnect(alice.id)
        ok, _ = get_websocket_manager().perform_leave(alice.id, "alice", table.id)
        assert ok
        paid = db.session.get(User, alice.id).bankroll - before
        assert paid > 0

        assert not session.mark_player_present(alice.id)
        assert alice.id not in session.connected_players
        access = TableAccess.query.filter_by(table_id=table.id, user_id=alice.id).first()
        assert not access.is_active and access.current_stack == 0

        # Closing the table later pays nobody a second time.
        TableAccessManager._cleanup_table_access(table.id)
        db.session.commit()
        assert db.session.get(User, alice.id).bankroll - before == paid

    def test_leaving_mid_hand_cashes_out_what_is_left_not_the_pre_hand_stack(self, app):
        """Chips already in the pot stay in the pot: the leaver is paid the
        engine stack, and cannot buy back in until the hand has finished."""
        from generic_poker.game.game_state import PlayerAction

        alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol")
        table, session = self._cash_table(alice, bob, carol)
        get_websocket_manager()._begin_hand(table.id, session)

        # The first player to act calls, then leaves with chips in the pot.
        leaver = next(u for u in (alice, bob, carol) if u.id == session.game.current_player.id)
        action, amount, _ = next(a for a in session.game.get_valid_actions(leaver.id) if a[0] == PlayerAction.CALL)
        ok, message, _ = session.process_player_action(leaver.id, action, amount or 0)
        assert ok, message
        in_pot = 100 - session.game.table.players[leaver.id].stack
        assert in_pot > 0 and session.game.state != GameState.COMPLETE
        before = db.session.get(User, leaver.id).bankroll

        ok, message = get_websocket_manager().perform_leave(leaver.id, leaver.username, table.id)
        assert ok, message
        assert db.session.get(User, leaver.id).bankroll - before == 100 - in_pot

        # Still folded in the engine until the hand ends: no new seat yet.
        assert leaver.id in session.pending_leaves
        ok, message, _ = TableAccessManager.join_table(leaver.id, table.id, 100, seat_number=1)
        assert not ok and "still finishing" in message

        # A dropped socket meanwhile must not keep them in the engine afterwards.
        session.handle_player_disconnect(leaver.id)
        assert session.process_pending_leaves() == [leaver.id]
        assert leaver.id not in session.game.table.players

    def test_a_cashed_out_seat_left_in_the_game_cannot_be_bought_over(self, app):
        """If a cash-out ever misses the live game, the leftover engine seat
        blocks a new buy-in mid-hand and is cleared between hands."""
        alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol")
        table, session = self._cash_table(alice, bob, carol)
        get_websocket_manager()._begin_hand(table.id, session)

        # A DB-only leave: cashed out, still seated in the engine.
        ok, message = TableAccessManager.leave_table(carol.id, table.id)
        assert ok, message
        assert carol.id in session.game.table.players

        ok, message, _ = TableAccessManager.join_table(carol.id, table.id, 100, seat_number=3)
        assert not ok and "still finishing" in message

        session.game.state = GameState.COMPLETE
        ok, message, _ = TableAccessManager.join_table(carol.id, table.id, 100, seat_number=3)
        assert ok, message
        assert carol.id not in session.game.table.players  # old seat gone before the new one is added


def login(app, user: User):
    client = app.test_client()
    response = client.post("/auth/api/login", json={"username": user.username, "password": "password123"})
    assert response.status_code == 200
    return client


class TestTournamentTableIsProtected:
    """Every route that can remove a player, a seat or a session on a cash
    table must leave a running tournament intact (or end it with refunds)."""

    @pytest.fixture
    def running(self, app):
        alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol")
        t = new_sng(alice, seats=3)
        tournament_manager.register(t, bob)
        tournament_manager.register(t, carol)  # full: starts by itself
        table_id = tournament_manager.tournament_tables[t.id]
        assert tournament_manager.deal_next_hand(table_id)
        return t, table_id, alice, bob, carol

    def _assert_intact(self, t, table_id, users):
        session = game_orchestrator.get_session(table_id)
        assert session is not None and not session.is_paused
        director = tournament_manager.directors[t.id]
        assert t.state == Tournament.STATE_RUNNING
        assert set(session.game.table.players) == {u.id for u in users}
        in_play = sum(b.amount for b in session.game.betting.current_bets.values())
        stacks = sum(p.stack for p in session.game.table.players.values())
        assert stacks + in_play + session.game.betting.get_total_pot() >= director.total_chips() or stacks > 0
        for user in users:
            access = TableAccess.query.filter_by(table_id=table_id, user_id=user.id).one()
            assert access.is_active
            assert user.bankroll == 900  # buy-in still held, nothing paid out

    @pytest.mark.parametrize("path", ["/game/sessions/{id}/leave", "/table/{id}/leave", "/api/tables/{id}/leave"])
    def test_every_leave_route_only_sits_the_player_out(self, app, running, path):
        t, table_id, alice, bob, carol = running
        response = login(app, bob).post(path.format(id=table_id), json={})
        assert response.status_code == 200
        self._assert_intact(t, table_id, (alice, bob, carol))
        assert tournament_manager.directors[t.id].entries[bob.id].sitting_out

    def test_services_refuse_to_remove_a_tournament_player(self, app, running):
        t, table_id, alice, bob, carol = running
        session = game_orchestrator.get_session(table_id)
        assert session.remove_player(bob.id, "Player left") == (False, "Tournament seats cannot be given up")
        session.handle_player_disconnect(bob.id)
        session.handle_player_disconnect(carol.id)  # would pause a cash game
        self._assert_intact(t, table_id, (alice, bob, carol))

    def test_session_cannot_be_deleted_under_a_tournament(self, app, running):
        t, table_id, alice, bob, carol = running
        assert login(app, bob).delete(f"/game/sessions/{table_id}").status_code == 403  # not the creator
        assert login(app, alice).delete(f"/game/sessions/{table_id}").status_code == 409  # creator, but live
        assert game_orchestrator.remove_session(table_id) is False
        assert game_orchestrator.cleanup_inactive_sessions(timeout_minutes=0) == 0
        self._assert_intact(t, table_id, (alice, bob, carol))

    def test_cash_session_delete_needs_the_creator(self, app):
        alice, bob = make_user("alice"), make_user("bob")
        table, _ = TestCashTablesUnaffected()._cash_table(alice, bob)
        assert login(app, bob).delete(f"/game/sessions/{table.id}").status_code == 403
        assert game_orchestrator.get_session(table.id) is not None
        assert login(app, alice).delete(f"/game/sessions/{table.id}").status_code == 200

    def test_creator_has_no_host_powers(self, app, running):
        t, table_id, alice, bob, carol = running
        client = login(app, alice)
        for method, path, body in (
            ("post", "kick", {"player_id": bob.id}),
            ("post", "close", {}),
            ("post", "transfer-host", {"new_host_id": bob.id, "new_creator_id": bob.id}),
            ("put", "settings", {"name": "Mine now", "is_private": True}),
            ("put", "visibility", {"is_private": True}),
        ):
            response = getattr(client, method)(f"/table/{table_id}/{path}", json=body)
            assert response.status_code in (400, 403), (path, response.status_code)
        for call in (
            lambda: TableManager.kick_player(table_id, alice.id, bob.id),
            lambda: TableManager.close_table(table_id, alice.id),
            lambda: TableManager.transfer_host_privileges(table_id, alice.id, bob.id),
            lambda: TableManager.update_table_settings(table_id, alice.id, {"name": "Mine now"}),
            lambda: TableManager.update_table_visibility(table_id, alice.id, True),
        ):
            ok, message = call()
            assert not ok and "tournament" in message
        table = db.session.get(PokerTable, table_id)
        assert (table.name, table.creator_id, table.is_private) == ("Test SNG", alice.id, False)
        self._assert_intact(t, table_id, (alice, bob, carol))

    def test_lost_session_refunds_instead_of_hanging(self, app, running):
        t, table_id, alice, bob, carol = running
        game_orchestrator.sessions.pop(table_id)  # however it happened
        assert tournament_manager.deal_next_hand(table_id) is False
        assert t.state == Tournament.STATE_CANCELLED
        assert [u.bankroll for u in (alice, bob, carol)] == [1000, 1000, 1000]

    def test_failure_while_settling_a_hand_refunds(self, app, running, monkeypatch):
        t, table_id, alice, bob, carol = running
        director = tournament_manager.directors[t.id]

        def boom(*args, **kwargs):
            raise TournamentError("table 1 is not in a hand")

        monkeypatch.setattr(director, "on_hand_complete", boom)
        tournament_manager.on_hand_complete(table_id, game_orchestrator.get_session(table_id))
        assert t.state == Tournament.STATE_CANCELLED
        assert [u.bankroll for u in (alice, bob, carol)] == [1000, 1000, 1000]

    def test_admin_close_ends_the_tournament_with_refunds(self, app, running):
        t, table_id, alice, bob, carol = running
        _end_tournament_at(db.session.get(PokerTable, table_id))
        assert t.state == Tournament.STATE_CANCELLED
        assert game_orchestrator.get_session(table_id) is None
        assert [u.bankroll for u in (alice, bob, carol)] == [1000, 1000, 1000]


class TestDisconnectAndCleanupCannotBreakATournament:
    @pytest.fixture
    def running(self, app):
        alice, bob = make_user("alice"), make_user("bob")
        t = new_sng(alice, seats=2)
        tournament_manager.register(t, bob)  # full: starts by itself
        return t, tournament_manager.tournament_tables[t.id], alice, bob

    def test_disconnecting_does_not_save_a_player_from_busting(self, app, running):
        """Marking yourself disconnected used to leave you in the engine when
        you busted; the tournament then errored out and refunded everyone."""
        t, table_id, alice, bob = running
        session = game_orchestrator.get_session(table_id)
        assert login(app, bob).post(f"/game/sessions/{table_id}/disconnect", json={}).status_code == 200
        assert bob.id in session.connected_players and not session.disconnected_players
        assert tournament_manager.directors[t.id].entries[bob.id].sitting_out

        # Even if the session's books did say "disconnected", busting removes the player.
        session.connected_players.discard(bob.id)
        session.disconnected_players[bob.id] = None
        play_out(t)
        assert t.state == Tournament.STATE_FINISHED
        assert sorted(e.place for e in t.entries) == [1, 2]
        assert alice.bankroll + bob.bankroll == 2000  # one prize pool, no refunds on top
        assert not Transaction.query.filter_by(transaction_type=Transaction.TYPE_TOURNAMENT_REFUND).count()

    def test_cleanup_sweeps_leave_the_tournament_alone(self, app, running):
        from online_poker.services.player_session_manager import PlayerSessionManager

        t, table_id, alice, bob = running
        assert PlayerSessionManager.cleanup_inactive_sessions(0) == 0
        assert TableAccessManager.cleanup_inactive_access(0) == 0
        assert TableManager.close_inactive_tables(0) == 0
        assert db.session.get(PokerTable, table_id) is not None
        assert game_orchestrator.get_session(table_id) is not None
        assert TableAccess.query.filter_by(table_id=table_id, is_active=True).count() == 2
        assert t.state == Tournament.STATE_RUNNING

    def test_game_cleanup_route_is_admin_only(self, app, running):
        t, table_id, alice, bob = running
        client = login(app, bob)
        assert client.post("/game/cleanup", json={"timeout_minutes": 0}).status_code == 403
        bob.is_admin = True
        db.session.commit()
        assert client.post("/game/cleanup", json={"timeout_minutes": 0}).status_code == 400
        assert client.post("/game/cleanup", json={"timeout_minutes": 30}).status_code == 200
        assert TableAccess.query.filter_by(table_id=table_id, is_active=True).count() == 2


class TestWatchingAndNames:
    def test_bots_do_not_borrow_an_entrants_name(self, app):
        alice = UserManager.create_user("alice", "alice@test.com", "password123")
        alice.bankroll = 1000
        db.session.commit()
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)

        names = [e.name for e in t.entries if e.is_bot]
        assert len(names) == 5 and len(set(names)) == 5
        assert "Alice Bot" not in names

    def test_anyone_may_watch_a_tournament_table(self, app, monkeypatch):
        from online_poker.routes import lobby_routes
        from online_poker.services.game_state_manager import GameStateManager

        monkeypatch.setattr(
            lobby_routes, "render_template", lambda name, **ctx: f"page:{ctx['table']['tournament_id']}"
        )
        alice, watcher = make_user("alice"), make_user("watcher")
        t = new_sng(alice)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]
        assert tournament_manager.deal_next_hand(table_id)

        page = login(app, watcher).get(f"/table/{table_id}")
        assert page.status_code == 200 and page.get_data(as_text=True) == f"page:{t.id}"

        # A watcher sees the tournament but nobody's hole cards, and cannot act.
        state = GameStateManager.generate_game_state_view(table_id, watcher.id, True).to_dict()
        assert "you" not in state["table_info"]["tournament"]
        assert not state["valid_actions"]
        assert len(state["players"]) == 6
        assert all(player["cards"] == [] and player["card_count"] == 2 for player in state["players"])
        assert watcher.bankroll == 1000

    def test_cash_tables_still_need_a_seat_to_open(self, app):
        alice, bob, watcher = make_user("alice"), make_user("bob"), make_user("watcher")
        table, _ = TestCashTablesUnaffected()._cash_table(alice, bob)
        page = login(app, watcher).get(f"/table/{table.id}")
        assert page.status_code == 302


class TestCashAnteStyle:
    """#52: a cash blinds game chooses who posts the ante."""

    def _create(self, client, stakes):
        return client.post(
            "/api/tables",
            json={
                "name": "Ante game",
                "variant": "hold_em",
                "betting_structure": "no-limit",
                "max_players": 6,
                "stakes": stakes,
            },
        )

    @pytest.mark.parametrize(
        "style, expected", [(None, "big_blind"), ("big_blind", "big_blind"), ("traditional", "traditional")]
    )
    def test_style_reaches_the_engine(self, app, style, expected):
        alice = make_user("alice")
        stakes = {"small_blind": 1, "big_blind": 2, "ante": 1}
        if style:
            stakes["ante_style"] = style
        created = self._create(login(app, alice), stakes)
        assert created.status_code in (200, 201), created.get_json()
        table = db.session.get(PokerTable, created.get_json()["table_id"])
        game = table.create_game_instance(TableManager.get_table_variant_rules(table))
        assert game.ante_style == expected and game.ante == 1

    @pytest.mark.parametrize("stakes", [{"ante": 1, "ante_style": "everyone"}, {"ante": -1}, {"ante": "lots"}])
    def test_bad_ante_settings_rejected(self, app, stakes):
        alice = make_user("alice")
        created = self._create(login(app, alice), {"small_blind": 1, "big_blind": 2, **stakes})
        assert created.status_code == 400, created.get_json()

    def test_traditional_antes_are_posted_by_everyone(self, app):
        from generic_poker.game.betting import BettingStructure
        from online_poker.models.table_config import TableConfig

        alice, bob, carol = make_user("alice"), make_user("bob"), make_user("carol")
        table = TableManager().create_table(
            alice.id,
            TableConfig(
                name="Antes",
                variant="hold_em",
                betting_structure=BettingStructure.NO_LIMIT,
                stakes={"small_blind": 1, "big_blind": 2, "ante": 1, "ante_style": "traditional"},
                max_players=6,
                is_private=False,
                allow_bots=False,
            ),
        )
        ok, message, session = game_orchestrator.create_session(table.id)
        assert ok, message
        for seat, user in enumerate((alice, bob, carol), start=1):
            ok, message, _ = TableAccessManager.join_table(user.id, table.id, 100, seat_number=seat)
            assert ok, message
            session.add_player(user.id, user.username, 100, seat_number=seat)
        assert session.game.ante_style == "traditional"
        session.game.start_hand()
        stacks = sorted(p.stack for p in session.game.table.players.values())
        assert stacks == [97, 98, 99]  # ante 1 each, plus the blinds 1 and 2


class TestMixedGameTournaments:
    """A mixed game (HORSE, 8-Game, ...) plays one game of its rotation per level."""

    @pytest.mark.parametrize("mix, games", [("horse", 5), ("8_game_mix", 8)])
    def test_the_game_changes_with_the_level(self, app, mix, games):
        from online_poker.services.game_state_manager import GameStateManager

        alice = make_user("alice")
        t = new_sng(alice, variant=mix, betting_structure="", seats=6)
        assert t.betting_structure == "Mixed"
        view = tournament_manager.public_view(t)
        assert len(view["rotation"]) == games and view["variant_display"] != mix

        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]
        director = tournament_manager.directors[t.id]
        session = game_orchestrator.get_session(table_id)
        legs = tournament_manager.mix_for(t).rotation
        assert db.session.get(PokerTable, table_id).variant == legs[0].variant

        random.seed(11)
        rng = random.Random(11)
        played = []  # (level number, game) for every hand dealt
        for hand in range(600):
            if t.state != Tournament.STATE_RUNNING:
                break
            director.clock.set_elapsed(max(director.clock.elapsed(), hand * 60))
            play_hand(table_id, rng)
            level = director.config.structure.level(director.table_level_index(1))
            played.append((level.number, session.game.rules.game))
            if hand == 0:
                state = GameStateManager.generate_game_state_view(table_id, alice.id).to_dict()
                tracker = state["table_info"]["mixed_game"]
                assert tracker["current_variant_index"] == 0 and len(tracker["rotation_letters"]) == games
                assert state["table_info"]["tournament"]["level_text"].startswith(tracker["current_variant"])

        assert t.state == Tournament.STATE_FINISHED
        assert sum(e.prize for e in t.entries) == 600
        # Every hand played the game its level calls for, and the rotation moved.
        from online_poker.services.table_manager import TableManager

        for number, game in played:
            assert game == TableManager.get_variant_rules(legs[(number - 1) % games].variant).game
        assert len({game for _, game in played}) >= 3
        # The table row follows the rotation (state views and hand history read it).
        last_level = played[-1][0]
        assert db.session.get(PokerTable, table_id).variant == legs[(last_level - 1) % games].variant

    def test_mix_limits_the_seats(self, app):
        alice = make_user("alice")
        with pytest.raises(TournamentError, match="seats 2 to"):
            new_sng(alice, variant="horse", betting_structure="", seats=9)  # stud seats fewer

    @pytest.mark.parametrize("variant", ["../game_configs/hold_em", "no_such_mix", "a/b", ""])
    def test_unknown_games_rejected(self, app, variant):
        alice = make_user("alice")
        with pytest.raises(TournamentError, match="Unknown game variant"):
            new_sng(alice, variant=variant)

    def test_blind_badges_only_where_there_are_blinds(self, app):
        from online_poker.services.game_state_manager import GameStateManager

        alice = make_user("alice")
        t = new_sng(alice, variant="horse", betting_structure="", seats=6)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]

        assert tournament_manager.deal_next_hand(table_id)  # level 1: hold'em
        state = GameStateManager.generate_game_state_view(table_id, alice.id).to_dict()
        assert state["small_blind_position"] and state["big_blind_position"]

    def test_stud_level_shows_no_blind_badges(self, app):
        from online_poker.services.game_state_manager import GameStateManager

        alice = make_user("alice")
        t = new_sng(alice, variant="horse", betting_structure="", seats=6)
        tournament_manager.start_requested(t, alice, fill_bots=True)
        table_id = tournament_manager.tournament_tables[t.id]
        director = tournament_manager.directors[t.id]

        random.seed(5)
        play_hand(table_id, random.Random(5))
        level_seconds = director.config.structure.level(0).duration_seconds
        director.clock.set_elapsed(2 * level_seconds + 1)  # level 3: razz
        assert tournament_manager.deal_next_hand(table_id)
        state = GameStateManager.generate_game_state_view(table_id, alice.id).to_dict()
        assert state["table_info"]["mixed_game"]["current_variant"] == "Razz"
        assert state["small_blind_position"] == 0 and state["big_blind_position"] == 0
