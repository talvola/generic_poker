"""Runs tournaments on top of the ordinary table / game-session machinery.

Each tournament table is a normal ``PokerTable`` + ``GameSession`` so the
engine, the table page and the bots all work unchanged. What differs is who
decides when a hand starts: the tournament does, through its
``TournamentDirector`` (pure logic, in ``generic_poker.tournament``). This
module is the glue around that director — the database, bankrolls, sockets,
the next-hand timer and the per-turn action clock.

Money boundary: tournament chips are never bankroll. Only three things touch
``User.bankroll`` — the buy-in on registration, a refund, and a prize. A
tournament player's ``TableAccess.current_stack`` is always 0, so none of the
cash-out paths can ever turn chips into dollars.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from flask import current_app

from generic_poker.config.loader import BettingStructure
from generic_poker.game.game import Game
from generic_poker.game.game_state import GameState, PlayerAction
from generic_poker.tournament import (
    BlindStructure,
    ChipConservationError,
    EntryStatus,
    TournamentConfig,
    TournamentDirector,
    TournamentError,
    TournamentState,
    game_kwargs,
    rotation_index,
)

from ..database import db
from ..models.table import PokerTable
from ..models.table_access import TableAccess
from ..models.tournament import Tournament, TournamentEntry
from ..models.transaction import Transaction
from ..models.user import User

logger = logging.getLogger(__name__)

# Engine betting structure  <->  the string cash tables store
_STRUCTURE_TO_TABLE = {"Limit": "limit", "No Limit": "no-limit", "Pot Limit": "pot-limit"}
_STRUCTURE_ALIASES = {
    "limit": "Limit",
    "no-limit": "No Limit",
    "no limit": "No Limit",
    "pot-limit": "Pot Limit",
    "pot limit": "Pot Limit",
}

TABLE_NO = 1  # single-table tournaments for now (multi-table: GitHub #47)
# Tournament.betting_structure for a mixed game (HORSE, 8-Game, ...): each game
# of the rotation brings its own structure, and the game changes with the level.
MIXED_STRUCTURE = "Mixed"
MAX_NAME_LENGTH = 60
MAX_BUY_IN = 1_000_000


@dataclass
class _Turn:
    """The turn a table's action clock is currently armed for."""

    key: tuple
    player_id: str
    started: float
    base_seconds: float
    bank_seconds: float

    @property
    def deadline(self) -> float:
        return self.started + self.base_seconds + self.bank_seconds


class TournamentManager:
    """Owns every live tournament in this process."""

    def __init__(self) -> None:
        self.directors: dict[str, TournamentDirector] = {}  # tournament_id -> director
        self.table_tournaments: dict[str, str] = {}  # table_id -> tournament_id
        self.tournament_tables: dict[str, str] = {}  # tournament_id -> table_id
        self.time_banks: dict[tuple[str, str], float] = {}  # (tournament_id, player_id) -> seconds
        self.turns: dict[str, _Turn] = {}  # table_id -> armed turn
        # Tests drive hands and timeouts by hand instead of on timers.
        self.auto_schedule = True

    # ------------------------------------------------------------------ settings

    @staticmethod
    def _setting(name: str, default: float) -> float:
        try:
            return float(current_app.config.get(name, default))
        except RuntimeError:
            return default

    @property
    def hand_delay(self) -> float:
        return self._setting("TOURNAMENT_HAND_DELAY_SECONDS", 6)

    @property
    def start_delay(self) -> float:
        return self._setting("TOURNAMENT_START_DELAY_SECONDS", 8)

    @property
    def action_seconds(self) -> float:
        return self._setting("TOURNAMENT_ACTION_SECONDS", 25)

    @property
    def time_bank_seconds(self) -> float:
        return self._setting("TOURNAMENT_TIME_BANK_SECONDS", 30)

    # ------------------------------------------------------------------- lookups

    def is_tournament_table(self, table_id: str) -> bool:
        """True for any table that belongs to a tournament (live or not)."""
        if table_id in self.table_tournaments:
            return True
        table = db.session.get(PokerTable, table_id)
        return bool(table and table.tournament_id)

    def director_for_table(self, table_id: str) -> TournamentDirector | None:
        tournament_id = self.table_tournaments.get(table_id)
        return self.directors.get(tournament_id) if tournament_id else None

    def is_running_at(self, table_id: str) -> bool:
        director = self.director_for_table(table_id)
        return bool(director and director.state == TournamentState.RUNNING)

    def forget_table(self, table_id: str) -> None:
        """Drop the in-memory state of a finished tournament whose table is going away."""
        tournament_id = self.table_tournaments.pop(table_id, None)
        self.turns.pop(table_id, None)
        if tournament_id:
            self.tournament_tables.pop(tournament_id, None)
            self.directors.pop(tournament_id, None)
            for key in [k for k in self.time_banks if k[0] == tournament_id]:
                del self.time_banks[key]

    def get_director(self, tournament: Tournament) -> TournamentDirector | None:
        """The live director, rebuilding it from the DB for a tournament that is
        still registering (registration survives a restart; play does not yet)."""
        director = self.directors.get(tournament.id)
        if director or tournament.state != Tournament.STATE_REGISTERING:
            return director
        director = TournamentDirector(self._build_config(tournament))
        for entry in sorted(tournament.entries, key=lambda e: e.registered_at):
            director.register(entry.player_id, entry.name, is_bot=entry.is_bot)
        self.directors[tournament.id] = director
        return director

    @staticmethod
    def _build_config(tournament: Tournament) -> TournamentConfig:
        structure = BlindStructure.load(tournament.structure)
        if tournament.level_seconds:
            structure = structure.with_level_seconds(tournament.level_seconds)
        return TournamentConfig(
            name=tournament.name,
            buy_in=tournament.buy_in,
            fee=tournament.fee,
            structure=structure,
            seats_per_table=tournament.seats_per_table,
            max_entrants=tournament.max_entrants,
            ante_style=tournament.ante_style,
            starting_stack=tournament.starting_stack,
        )

    # ------------------------------------------------------------------ creation

    def create(self, creator: User, data: dict[str, Any]) -> Tournament:
        """Validate ``data`` and create a sit-and-go. Raises TournamentError."""
        from .table_manager import TableManager

        name = str(data.get("name") or "").strip()
        if not name:
            raise TournamentError("Give the tournament a name")
        if len(name) > MAX_NAME_LENGTH:
            raise TournamentError(f"Name is too long (max {MAX_NAME_LENGTH} characters)")

        variant = str(data.get("variant") or "").strip()
        if not variant or ".." in variant or "/" in variant or "\\" in variant:
            raise TournamentError("Unknown game variant")  # a config name, never a path
        mix = TableManager.get_mixed_game_config(variant) if TableManager.is_mixed_game(variant) else None
        if mix:
            game_name, min_seats, max_seats = self._check_mix(mix)
            stored_structure = MIXED_STRUCTURE
        else:
            rules = TableManager.get_variant_rules(variant)
            if not rules:
                raise TournamentError("Unknown game variant")
            if TableManager.find_unsupported_action(rules) is not None:
                raise TournamentError(f"{rules.game} cannot be played online yet")

            raw_structure = str(data.get("betting_structure") or "").strip()
            structure_value = _STRUCTURE_ALIASES.get(raw_structure.lower(), raw_structure)
            try:
                betting_structure = BettingStructure(structure_value)
            except ValueError:
                raise TournamentError("Unknown betting structure") from None
            if betting_structure not in rules.betting_structures:
                raise TournamentError(f"{rules.game} cannot be played {betting_structure.value}")
            game_name, min_seats, max_seats = rules.game, max(2, rules.min_players), rules.max_players
            stored_structure = betting_structure.value

        seats = self._int(data.get("seats"), "seats")
        if not min_seats <= seats <= max_seats:
            raise TournamentError(f"{game_name} seats {min_seats} to {max_seats} players")

        buy_in = self._int(data.get("buy_in"), "buy-in")
        if not 0 <= buy_in <= MAX_BUY_IN:
            raise TournamentError(f"Buy-in must be between 0 and {MAX_BUY_IN}")

        try:
            blind_structure = BlindStructure.load(str(data.get("structure") or "turbo"))
        except ValueError:
            raise TournamentError("Unknown blind structure") from None

        level_seconds = data.get("level_seconds")
        if level_seconds in (None, ""):
            level_seconds = None
        else:
            level_seconds = self._int(level_seconds, "level length")
            if not 30 <= level_seconds <= 3600:
                raise TournamentError("Levels must last between 30 seconds and an hour")

        ante_style = str(data.get("ante_style") or "big_blind")
        if ante_style not in ("big_blind", "traditional"):
            raise TournamentError("Unknown ante style")

        tournament = Tournament(
            name=name,
            format=Tournament.FORMAT_SIT_AND_GO,
            state=Tournament.STATE_REGISTERING,
            variant=variant,
            betting_structure=stored_structure,
            seats_per_table=seats,
            max_entrants=seats,
            buy_in=buy_in,
            fee=0,
            starting_stack=blind_structure.starting_stack,
            structure=blind_structure.name,
            level_seconds=level_seconds,
            ante_style=ante_style,
            allow_bots=bool(data.get("allow_bots", True)),
            creator_id=creator.id,
        )
        db.session.add(tournament)
        db.session.flush()
        self.directors[tournament.id] = TournamentDirector(self._build_config(tournament))

        if data.get("register_creator", True):
            # Not being able to afford your own tournament fails the creation.
            self._register(tournament, creator)
        db.session.commit()
        self._announce(tournament)
        logger.info(f"Tournament {tournament.name!r} ({tournament.id}) created by {creator.username}")
        return tournament

    @staticmethod
    def _check_mix(mix) -> tuple[str, int, int]:
        """A mixed game is playable as a tournament when every game in it is.
        Returns (display name, fewest seats, most seats)."""
        from .table_manager import TableManager

        if mix.dealers_choice or not mix.rotation:
            raise TournamentError(f"{mix.display_name} cannot be played as a tournament")
        min_seats, max_seats = max(2, mix.min_players), mix.max_players
        for leg in mix.rotation:
            rules = TableManager.get_variant_rules(leg.variant)
            if not rules or TableManager.find_unsupported_action(rules) is not None:
                raise TournamentError(f"{mix.display_name} includes a game that cannot be played online yet")
            try:
                structure = BettingStructure(leg.betting_structure)
            except ValueError:
                raise TournamentError(f"{mix.display_name} has an unknown betting structure") from None
            if structure not in rules.betting_structures:
                raise TournamentError(f"{rules.game} cannot be played {structure.value}")
            min_seats, max_seats = max(min_seats, rules.min_players), min(max_seats, rules.max_players)
        if min_seats > max_seats:
            raise TournamentError(f"{mix.display_name} cannot be played as a tournament")
        return mix.display_name, min_seats, max_seats

    @staticmethod
    def mix_for(tournament: Tournament):
        """The rotation a mixed-game tournament plays; None for a single game."""
        from .table_manager import TableManager

        if tournament.betting_structure != MIXED_STRUCTURE:
            return None
        return TableManager.get_mixed_game_config(tournament.variant)

    @staticmethod
    def game_for_level(tournament: Tournament, level) -> tuple[Any, BettingStructure, int | None]:
        """What a level plays: (rules, betting structure, rotation index).

        A single-game tournament plays its game at every level (index None). A
        mixed game moves to the next game of its rotation with each level."""
        from .table_manager import TableManager

        mix = TournamentManager.mix_for(tournament)
        if not mix:
            rules = TableManager.get_variant_rules(tournament.variant)
            return rules, BettingStructure(tournament.betting_structure), None
        index = rotation_index(level, len(mix.rotation))
        leg = mix.rotation[index]
        return TableManager.get_variant_rules(leg.variant), BettingStructure(leg.betting_structure), index

    @staticmethod
    def _show_game_on_table(session, tournament: Tournament, rules, betting_structure: BettingStructure, index: int):
        """Point a mixed tournament's table at the game it now plays, so the
        state views, rules card and hand history all name the right game."""
        variant = TournamentManager.mix_for(tournament).rotation[index].variant
        stored = db.session.get(PokerTable, session.table.id)
        for table in (session.table, stored):
            if table is not None:
                table.variant = variant
                table.betting_structure = _STRUCTURE_TO_TABLE[betting_structure.value]
        session.game_rules = rules
        db.session.commit()

    @staticmethod
    def _int(value: Any, label: str) -> int:
        try:
            if isinstance(value, bool):
                raise ValueError
            number = float(value)
            if number != int(number):
                raise ValueError
            return int(number)
        except (TypeError, ValueError):
            raise TournamentError(f"Invalid {label}") from None

    # -------------------------------------------------------------- registration

    def register(self, tournament: Tournament, user: User) -> None:
        """Register ``user``, debiting the buy-in. Starts the event if now full."""
        self._register(tournament, user)
        db.session.commit()
        self._announce(tournament)
        director = self.get_director(tournament)
        if director and director.is_full:
            self.start(tournament)

    def _register(self, tournament: Tournament, user: User) -> None:
        director = self.get_director(tournament)
        if not director:
            raise TournamentError("Registration is closed")
        cost = tournament.buy_in + tournament.fee
        if user.bankroll < cost:
            raise TournamentError(f"You need ${cost} to enter (bankroll ${user.bankroll})")
        director.register(user.id, user.username)  # raises if closed / full / duplicate
        if cost and not user.update_bankroll(-cost):
            director.unregister(user.id)
            raise TournamentError("Could not debit the buy-in")
        db.session.add(
            TournamentEntry(tournament_id=tournament.id, player_id=user.id, user_id=user.id, name=user.username)
        )
        if cost:
            db.session.add(self._transaction(user.id, -cost, Transaction.TYPE_TOURNAMENT_BUYIN, tournament, "Buy-in"))

    def unregister(self, tournament: Tournament, user: User) -> None:
        director = self.get_director(tournament)
        if not director:
            raise TournamentError("The tournament has already started")
        director.unregister(user.id)
        entry = self._entry(tournament, user.id)
        if entry:
            db.session.delete(entry)
        self._refund(tournament, user.id, "Unregistered")
        db.session.commit()
        self._announce(tournament)

    def cancel(self, tournament: Tournament, user: User) -> None:
        """Creator cancels before the start; every human is refunded."""
        if tournament.creator_id != user.id and not getattr(user, "is_admin", False):
            raise TournamentError("Only the creator can cancel a tournament")
        director = self.get_director(tournament)
        if not director:
            raise TournamentError("Only a tournament that has not started can be cancelled")
        director.cancel()
        for entry in tournament.entries:
            if entry.user_id:
                self._refund(tournament, entry.user_id, "Tournament cancelled")
        tournament.state = Tournament.STATE_CANCELLED
        tournament.finished_at = datetime.utcnow()
        db.session.commit()
        self.directors.pop(tournament.id, None)
        self._announce(tournament)

    def _refund(self, tournament: Tournament, user_id: str, reason: str) -> None:
        cost = tournament.buy_in + tournament.fee
        user = db.session.get(User, user_id)
        if not cost or not user:
            return
        user.update_bankroll(cost)
        db.session.add(self._transaction(user_id, cost, Transaction.TYPE_TOURNAMENT_REFUND, tournament, reason))

    @staticmethod
    def _transaction(user_id: str, amount: int, kind: str, tournament: Tournament, what: str) -> Transaction:
        transaction = Transaction(user_id, amount, kind, f"{what}: tournament '{tournament.name}'")
        transaction.tournament_id = tournament.id
        return transaction

    @staticmethod
    def _entry(tournament: Tournament, player_id: str) -> TournamentEntry | None:
        return next((e for e in tournament.entries if e.player_id == player_id), None)

    # --------------------------------------------------------------------- start

    def start_requested(self, tournament: Tournament, user: User, fill_bots: bool) -> None:
        """Creator starts the event now, optionally filling empty seats with bots."""
        if tournament.creator_id != user.id and not getattr(user, "is_admin", False):
            raise TournamentError("Only the creator can start the tournament")
        director = self.get_director(tournament)
        if not director:
            raise TournamentError("The tournament has already started")
        if fill_bots:
            if not tournament.allow_bots:
                raise TournamentError("This tournament does not allow bots")
            self._add_bots(tournament, director)
        if not director.can_start:
            raise TournamentError(f"Need at least {director.config.min_entrants} players to start")
        self.start(tournament)

    def _add_bots(self, tournament: Tournament, director: TournamentDirector) -> None:
        """Fill the empty seats with bots. Each bot is a house-funded entry: its
        buy-in counts toward the prize pool exactly like a player's."""
        from .simple_bot import BOT_NAMES

        taken = {e.name for e in director.entries.values()}
        # "Alice Bot" next to a player called alice reads as that player's bot.
        humans = {e.name.strip().lower() for e in director.entries.values() if not e.is_bot}
        names = [n for n in BOT_NAMES if n.split()[0].lower() not in humans] or list(BOT_NAMES)
        index = 0
        while not director.is_full:
            bot_id = f"bot_{tournament.id[:8]}_{index}"
            name = names[index % len(names)]
            if name in taken:
                name = f"{name} {index + 1}"
            index += 1
            if bot_id in director.entries:
                continue
            director.register(bot_id, name, is_bot=True)
            taken.add(name)
            db.session.add(
                TournamentEntry(tournament_id=tournament.id, player_id=bot_id, user_id=None, name=name, is_bot=True)
            )
        db.session.flush()

    def start(self, tournament: Tournament) -> str:
        """Seat everyone at a new table and schedule the first hand. Returns the table id."""
        from .game_orchestrator import game_orchestrator
        from .simple_bot import bot_manager

        director = self.get_director(tournament)
        if not director:
            raise TournamentError("The tournament has already started")
        director.start()

        level = director.current_level
        rules, betting_structure, leg = self.game_for_level(tournament, level)
        mix = self.mix_for(tournament)
        if betting_structure == BettingStructure.LIMIT:
            stakes = {"small_bet": level.limit_small_bet, "big_bet": level.limit_big_bet, "ante": 0}
        else:
            stakes = {"small_blind": level.small_blind, "big_blind": level.big_blind}

        table = PokerTable(
            name=tournament.name,
            # A mixed tournament's table names the game being played right now.
            variant=mix.rotation[leg].variant if mix else tournament.variant,
            betting_structure=_STRUCTURE_TO_TABLE[betting_structure.value],
            stakes=stakes,
            max_players=tournament.seats_per_table,
            creator_id=tournament.creator_id,
            allow_bots=False,  # tournament bots are entries, not seat-fillers
            tournament_id=tournament.id,
        )
        db.session.add(table)
        db.session.flush()

        self.table_tournaments[table.id] = tournament.id
        self.tournament_tables[tournament.id] = table.id

        ok, message, session = game_orchestrator.create_session(table.id)
        if not ok or not session:
            raise TournamentError(f"Could not open the tournament table: {message}")
        session.game = Game(**game_kwargs(rules, betting_structure, level, tournament.ante_style))
        session.game_rules = rules

        bot_type = current_app.config.get("BOT_TYPE", "simple")
        for seated in director.players_at(TABLE_NO):
            entry = self._entry(tournament, seated.entry_id)
            if entry:
                entry.status = TournamentEntry.STATUS_PLAYING
                entry.chips = seated.chips
                entry.seat = seated.seat
            if seated.is_bot:
                bot_manager.create_bot(seated.entry_id, seated.name, bot_type=bot_type)
            else:
                # Seat record only: the stack stays 0 so no cash path can pay it out.
                db.session.add(
                    TableAccess(table_id=table.id, user_id=seated.entry_id, seat_number=seated.seat, buy_in_amount=0)
                )
            session.add_player(seated.entry_id, seated.name, seated.chips, seat_number=seated.seat)
            self.time_banks[(tournament.id, seated.entry_id)] = self.time_bank_seconds
        session.game.table.button_seat = director.button_seats[TABLE_NO]

        tournament.state = Tournament.STATE_RUNNING
        tournament.started_at = datetime.utcnow()
        db.session.commit()
        logger.info(
            f"Tournament {tournament.name!r} started on table {table.id} with {director.entrant_count} entrants"
        )

        self._announce(tournament)
        ws = self._ws()
        if ws:
            for seated in director.players_at(TABLE_NO):
                if not seated.is_bot:
                    ws.send_to_user(
                        seated.entry_id,
                        "tournament_started",
                        {"tournament_id": tournament.id, "table_id": table.id, "name": tournament.name},
                    )
        self._schedule_next_hand(table.id, self.start_delay)
        return table.id

    # ---------------------------------------------------------------- hand cycle

    def _schedule_next_hand(self, table_id: str, delay: float) -> None:
        if not self.auto_schedule:
            return
        ws = self._ws()
        if not ws:
            return
        app = current_app._get_current_object()

        def task() -> None:
            ws.socketio.sleep(delay)
            with app.app_context():
                try:
                    self.deal_next_hand(table_id)
                except Exception:
                    logger.exception(f"Tournament table {table_id}: failed to deal the next hand")

        ws.socketio.start_background_task(task)

    def deal_next_hand(self, table_id: str) -> bool:
        """Ask the director whether this table may deal, and deal. The only way
        a hand starts at a tournament table."""
        from .game_orchestrator import game_orchestrator

        director = self.director_for_table(table_id)
        if not director:
            return False
        tournament = db.session.get(Tournament, self.table_tournaments[table_id])
        session = game_orchestrator.get_session(table_id)
        if not session or not session.game:
            # The table is gone but the buy-ins are still held: never leave
            # that hanging, give the money back.
            if director.state == TournamentState.RUNNING:
                self.abort(tournament, "its table closing")
            return False
        directive = director.next_directive(TABLE_NO)
        if directive.action != "deal":
            logger.info(f"Tournament table {table_id} not dealing: {directive.reason}")
            return False

        ws = self._ws()
        level = directive.level
        if directive.level_changed and director.hands_played > 0:
            rules, betting_structure, leg = self.game_for_level(tournament, level)
            session.replace_game(Game(**game_kwargs(rules, betting_structure, level, tournament.ante_style)))
            if leg is not None:
                self._show_game_on_table(session, tournament, rules, betting_structure, leg)
            if ws:
                ws.broadcast_game_action_chat(
                    table_id, f"*** LEVEL {level.number}: {self.describe_level(tournament, level)} ***", "phase_change"
                )
        if director.hands_played > 0:
            session.game.table.move_button()

        session.action_seq += 1  # a new hand is a new turn for whoever acts first
        try:
            if ws:
                ws._begin_hand(table_id, session)
            else:
                self._begin_hand_without_sockets(session)
        except Exception:
            logger.exception(f"Tournament table {table_id}: hand failed to start")
        # Still "in hand" with a game that never left WAITING: the deal failed.
        # (A hand decided by the blinds alone has already completed by now.)
        if director.hand_in_progress(TABLE_NO) and session.game.state == GameState.WAITING:
            director.abort_hand(TABLE_NO)
            return False
        return True

    @staticmethod
    def _begin_hand_without_sockets(session) -> None:
        from .game_orchestrator import GameOrchestrator
        from .player_action_manager import player_action_manager

        session.game.start_hand(shuffle_deck=True)
        session.reset_action_tracking()
        GameOrchestrator.advance_through_non_player_steps(session.game)
        if session.game.state == GameState.COMPLETE:  # all-in from the blinds
            player_action_manager._handle_hand_completion(session.table.id, session)

    @staticmethod
    def describe_level(tournament: Tournament, level) -> str:
        """Human-readable stakes for a level in this tournament's game."""
        rules, betting_structure, leg = TournamentManager.game_for_level(tournament, level)
        game = f"{rules.game}, " if leg is not None and rules else ""
        if betting_structure == BettingStructure.LIMIT:
            return f"{game}limits {level.limit_small_bet}/{level.limit_big_bet}"
        text = f"{game}blinds {level.small_blind}/{level.big_blind}"
        ante = level.blinds_ante(tournament.ante_style)
        if ante:
            text += f", {'BB ante' if tournament.ante_style == 'big_blind' else 'ante'} {ante}"
        return text

    def on_hand_complete(self, table_id: str, session) -> None:
        """Called from the single hand-completion choke point for tournament
        tables: eliminations, prizes, persistence, and the next hand."""
        director = self.director_for_table(table_id)
        if not director:
            return
        tournament = db.session.get(Tournament, self.table_tournaments[table_id])
        try:
            self._settle_hand(tournament, table_id, session, director)
        except Exception:
            # Whatever went wrong, entrants must not be left with their
            # buy-ins locked in a tournament that will never deal again.
            logger.exception(f"Tournament {tournament.id}: could not settle a hand")
            db.session.rollback()
            if tournament.state == Tournament.STATE_RUNNING:
                self.abort(tournament, "an internal error")

    def _settle_hand(self, tournament: Tournament, table_id: str, session, director: TournamentDirector) -> None:
        self.turns.pop(table_id, None)
        ws = self._ws()

        stacks = {pid: player.stack for pid, player in session.game.table.players.items()}
        try:
            report = director.on_hand_complete(TABLE_NO, stacks)
        except ChipConservationError as error:
            logger.error(f"Tournament {tournament.id}: {error}")
            self.abort(tournament, "a chip-count error")
            return

        for out in report.eliminations:
            self._eliminate(tournament, table_id, session, out.entry_id, out.place, out.prize, ws)
        if report.finished and report.winner_id:
            self._pay(tournament, report.winner_id, 1, report.winner_prize)
            winner = director.entries[report.winner_id]
            if ws:
                ws.broadcast_game_action_chat(
                    table_id,
                    f"*** {winner.name} wins the tournament" + self._prize_text(winner.prize) + " ***",
                    "phase_change",
                )

        self._persist(tournament, director)
        if report.finished:
            tournament.state = Tournament.STATE_FINISHED
            tournament.finished_at = datetime.utcnow()
        db.session.commit()

        if ws:
            ws.broadcast_game_state_update(table_id)
        if report.finished:
            self._finish(tournament, table_id, director, ws)
        else:
            self._schedule_next_hand(table_id, self.hand_delay)

    @staticmethod
    def _prize_text(prize: int) -> str:
        return f" (${prize})" if prize else ""

    @staticmethod
    def _ordinal(n: int) -> str:
        suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        return f"{n}{suffix}"

    def _eliminate(self, tournament, table_id, session, player_id, place, prize, ws) -> None:
        from .simple_bot import bot_manager

        director = self.directors[tournament.id]
        entry = director.entries[player_id]
        removed, message = session.remove_player(player_id, "Eliminated", tournament_elimination=True)
        if not removed and player_id in session.game.table.players:
            raise TournamentError(f"could not remove eliminated player {player_id}: {message}")
        self._pay(tournament, player_id, place, prize)
        if entry.is_bot:
            bot_manager.remove_bot(player_id)
        else:
            # Stay at the table as a spectator.
            access = (
                db.session.query(TableAccess).filter_by(table_id=table_id, user_id=player_id, is_active=True).first()
            )
            if access:
                access.is_spectator = True
                access.seat_number = None
        if ws:
            ws.broadcast_game_action_chat(
                table_id,
                f"{entry.name} finishes in {self._ordinal(place)} place" + self._prize_text(prize),
                "phase_change",
            )
            if not entry.is_bot:
                ws.send_to_user(
                    player_id,
                    "tournament_eliminated",
                    {
                        "tournament_id": tournament.id,
                        "name": tournament.name,
                        "place": place,
                        "prize": prize,
                        "entrants": director.entrant_count,
                    },
                )

    def _pay(self, tournament: Tournament, player_id: str, place: int, prize: int) -> None:
        """Record a finishing place and credit the prize (bots' prizes go nowhere)."""
        entry = self._entry(tournament, player_id)
        if entry:
            entry.status = TournamentEntry.STATUS_BUSTED if place > 1 else TournamentEntry.STATUS_PLAYING
            entry.place = place
            entry.prize = prize
        if prize and entry and entry.user_id:
            user = db.session.get(User, entry.user_id)
            if user:
                user.update_bankroll(prize)
                db.session.add(
                    self._transaction(
                        user.id, prize, Transaction.TYPE_TOURNAMENT_PRIZE, tournament, f"{self._ordinal(place)} place"
                    )
                )

    def _persist(self, tournament: Tournament, director: TournamentDirector) -> None:
        """Save chips and the clock after every hand (restart recovery: GitHub #55)."""
        for entry in tournament.entries:
            live = director.entries.get(entry.player_id)
            if live:
                entry.chips = live.chips
                entry.seat = live.seat if live.status == EntryStatus.PLAYING else None
        tournament.clock_elapsed = director.clock.elapsed()
        tournament.hands_played = director.hands_played

    def _finish(self, tournament: Tournament, table_id: str, director: TournamentDirector, ws) -> None:
        from .simple_bot import bot_manager

        for entry in director.entries.values():
            if entry.is_bot:
                bot_manager.remove_bot(entry.entry_id)
        if ws:
            ws.broadcast_to_table(table_id, "tournament_finished", self.public_view(tournament))
        self._announce(tournament)
        logger.info(f"Tournament {tournament.name!r} finished after {director.hands_played} hands")

    def abort(self, tournament: Tournament, reason: str) -> None:
        """Stop a tournament that cannot continue and refund every human who
        has not already been paid a prize."""
        from .game_orchestrator import game_orchestrator
        from .simple_bot import bot_manager

        table_id = self.tournament_tables.pop(tournament.id, None)
        for entry in tournament.entries:
            if entry.user_id and not entry.prize:
                self._refund(tournament, entry.user_id, f"Tournament stopped ({reason})")
            if entry.is_bot:
                bot_manager.remove_bot(entry.player_id)
        tournament.state = Tournament.STATE_CANCELLED
        tournament.finished_at = datetime.utcnow()
        db.session.commit()
        self.directors.pop(tournament.id, None)
        if table_id:
            self.table_tournaments.pop(table_id, None)
            self.turns.pop(table_id, None)
            ws = self._ws()
            if ws:
                ws.broadcast_to_table(
                    table_id,
                    "tournament_cancelled",
                    {
                        "tournament_id": tournament.id,
                        "message": f"Tournament stopped because of {reason}. Buy-ins were refunded.",
                    },
                )
            game_orchestrator.remove_session(table_id)
        self._announce(tournament)
        logger.warning(f"Tournament {tournament.name!r} aborted: {reason}")

    def recover_interrupted(self) -> int:
        """At startup: a tournament left 'running' by a restart has lost its
        in-memory tables. Until real recovery exists (GitHub #55), refund it."""
        interrupted = Tournament.query.filter_by(state=Tournament.STATE_RUNNING).all()
        for tournament in interrupted:
            if tournament.id not in self.directors:
                self.abort(tournament, "a server restart")
        return len(interrupted)

    # -------------------------------------------------------------- action clock

    def on_state_broadcast(self, table_id: str) -> None:
        """Called on every state broadcast for a tournament table: arm the action
        clock for whoever is now to act (once per turn)."""
        from .game_orchestrator import game_orchestrator
        from .simple_bot import bot_manager

        director = self.director_for_table(table_id)
        session = game_orchestrator.get_session(table_id)
        if not director or not session or not session.game:
            return
        game = session.game
        player = game.current_player
        if not player or game.state == GameState.COMPLETE or director.state != TournamentState.RUNNING:
            self.turns.pop(table_id, None)
            return
        if bot_manager.is_bot(player.id):
            self.turns.pop(table_id, None)  # the bot loop acts for bots
            return

        key = (director.hands_played, session.action_seq, player.id)
        armed = self.turns.get(table_id)
        if armed and armed.key == key:
            return
        tournament_id = self.table_tournaments[table_id]
        entry = director.entries.get(player.id)
        sitting_out = bool(entry and entry.sitting_out)
        base = 1.0 if sitting_out else self.action_seconds
        bank = 0.0 if sitting_out else self.time_banks.get((tournament_id, player.id), 0.0)
        turn = _Turn(key=key, player_id=player.id, started=time.monotonic(), base_seconds=base, bank_seconds=bank)
        self.turns[table_id] = turn
        self._schedule_timeout(table_id, turn)

    def _schedule_timeout(self, table_id: str, turn: _Turn) -> None:
        if not self.auto_schedule:
            return
        ws = self._ws()
        if not ws:
            return
        app = current_app._get_current_object()

        def task() -> None:
            ws.socketio.sleep(turn.base_seconds + turn.bank_seconds)
            with app.app_context():
                try:
                    # Identity, not key: a turn re-armed for a returning player
                    # keeps its key, and the old timer must not fire on it.
                    if self.turns.get(table_id) is turn:
                        self.expire_turn(table_id, turn.key)
                except Exception:
                    logger.exception(f"Tournament table {table_id}: action timeout failed")

        ws.socketio.start_background_task(task)

    def note_player_action(self, table_id: str, player_id: str) -> None:
        """A player acted on their own clock: charge any time-bank use, and they
        are no longer sitting out. (A timed-out action never gets here with a
        turn armed — ``expire_turn`` clears it first.)"""
        turn = self.turns.get(table_id)
        tournament_id = self.table_tournaments.get(table_id)
        if not tournament_id or not turn or turn.player_id != player_id:
            return
        used = time.monotonic() - turn.started
        if used > turn.base_seconds and turn.bank_seconds:
            self.time_banks[(tournament_id, player_id)] = max(0.0, turn.bank_seconds - (used - turn.base_seconds))
        self.turns.pop(table_id, None)
        director = self.directors.get(tournament_id)
        if director:
            director.set_sitting_out(player_id, False)

    def expire_turn(self, table_id: str, key: tuple) -> bool:
        """The clock ran out on the turn identified by ``key``: act for the
        player (check if free, otherwise fold) and sit them out."""
        from .game_orchestrator import game_orchestrator
        from .player_action_manager import player_action_manager

        turn = self.turns.get(table_id)
        director = self.director_for_table(table_id)
        session = game_orchestrator.get_session(table_id)
        if not turn or turn.key != key or not director or not session or not session.game:
            return False
        game = session.game
        player = game.current_player
        if not player or player.id != turn.player_id or game.state == GameState.COMPLETE:
            return False

        tournament_id = self.table_tournaments[table_id]
        self.turns.pop(table_id, None)
        if turn.bank_seconds:
            self.time_banks[(tournament_id, player.id)] = 0.0
        entry = director.entries.get(player.id)
        was_sitting_out = bool(entry and entry.sitting_out)
        director.set_sitting_out(player.id, True)

        action, amount, cards, declaration = self._default_action(game, player.id)
        ok, message, _ = player_action_manager.process_player_action(
            table_id, player.id, action, amount, cards=cards, declaration_data=declaration
        )
        if not ok:
            logger.error(f"Tournament table {table_id}: timed-out action {action.value} rejected: {message}")
            return False
        ws = self._ws()
        if ws:
            if not was_sitting_out:
                ws.broadcast_game_action_chat(
                    table_id, f"{player.name} ran out of time and is sitting out", "player_action"
                )
                ws.send_to_user(player.id, "tournament_sitting_out", {"table_id": table_id})
            ws.broadcast_game_state_update(table_id)
        return True

    @staticmethod
    def _default_action(game, player_id: str):
        """What the clock does for an absent player: never puts chips in."""
        from .simple_bot import SimpleBot

        valid = game.get_valid_actions(player_id)
        by_type = {a[0]: a for a in valid}
        if PlayerAction.CHECK in by_type:
            return PlayerAction.CHECK, 0, None, None
        if PlayerAction.FOLD in by_type:
            return PlayerAction.FOLD, 0, None, None
        for stand_pat in (PlayerAction.DRAW, PlayerAction.DISCARD):
            if stand_pat in by_type and not by_type[stand_pat][1]:
                return stand_pat, 0, [], None  # keep every card when that is allowed
        # A forced action (bring-in, must-discard, declare, ...): any legal choice.
        decision = SimpleBot(player_id, "").choose_action_full(valid, game, player_id)
        return decision.action, decision.amount or 0, decision.cards, decision.declaration_data

    def set_sitting_out(self, table_id: str, player_id: str, sitting_out: bool, act_now: bool = True) -> bool:
        """A player steps away (their hands are folded) or comes back.

        ``act_now=False`` (a dropped connection) leaves the clock running on a
        turn already in progress instead of folding it on the spot."""
        director = self.director_for_table(table_id)
        if not director or player_id not in director.entries:
            return False
        if director.entries[player_id].status != EntryStatus.PLAYING:
            return False
        director.set_sitting_out(player_id, sitting_out)
        turn = self.turns.get(table_id)
        if not turn or turn.player_id != player_id:
            return True
        if sitting_out and act_now:
            self.expire_turn(table_id, turn.key)  # it is their turn right now
        elif not sitting_out and turn.base_seconds < self.action_seconds:
            # Back in the middle of a turn that was on the absent player's short
            # clock: give them a real one.
            tournament_id = self.table_tournaments[table_id]
            fresh = _Turn(
                key=turn.key,
                player_id=player_id,
                started=time.monotonic(),
                base_seconds=self.action_seconds,
                bank_seconds=self.time_banks.get((tournament_id, player_id), 0.0),
            )
            self.turns[table_id] = fresh
            self._schedule_timeout(table_id, fresh)
        return True

    # --------------------------------------------------------------------- views

    def public_view(self, tournament: Tournament) -> dict[str, Any]:
        """Everything a client needs to list or show this tournament."""
        from .table_manager import TableManager

        view = tournament.to_dict()
        mix = self.mix_for(tournament)
        if mix:
            view["variant_display"] = mix.display_name
            view["rotation"] = [
                getattr(TableManager.get_variant_rules(leg.variant), "game", leg.variant) for leg in mix.rotation
            ]
        else:
            rules = TableManager.get_variant_rules(tournament.variant)
            view["variant_display"] = rules.game if rules else tournament.variant
        view["table_id"] = self.tournament_tables.get(tournament.id)
        director = self.get_director(tournament)
        if director:
            view.update(director.status_dict())
            view["level_text"] = self.describe_level(tournament, director.config.structure.level(view["level_index"]))
            view["next_level_text"] = self.describe_level(
                tournament, director.config.structure.level(view["level_index"] + 1)
            )
        else:
            # Finished or cancelled and no longer in memory: the DB is the record.
            entries = sorted(tournament.entries, key=lambda e: (e.place is None, e.place or 0))
            view.update(
                {
                    "entrants": len(entries),
                    "remaining": 0,
                    "prize_pool": tournament.buy_in * len(entries),
                    "payouts": sorted((e.prize for e in entries if e.prize), reverse=True),
                    "payouts_final": True,
                    "standings": [
                        {
                            "entry_id": e.player_id,
                            "name": e.name,
                            "is_bot": e.is_bot,
                            "status": e.status,
                            "chips": e.chips,
                            "place": e.place,
                            "prize": e.prize,
                        }
                        for e in entries
                    ],
                }
            )
        try:
            structure = BlindStructure.load(tournament.structure)
            if tournament.level_seconds:
                structure = structure.with_level_seconds(tournament.level_seconds)
            view["structure_display"] = structure.display_name
            view["level_minutes"] = round(structure.levels[0].duration_seconds / 60, 1)
            view["levels"] = [
                {"number": lv.number, "text": self.describe_level(tournament, lv), "seconds": lv.duration_seconds}
                for lv in structure.levels
            ]
        except ValueError:
            view["levels"] = []
        return view

    def table_view(self, table_id: str, viewer_id: str | None) -> dict[str, Any] | None:
        """The tournament block added to a table's game state for one viewer."""
        director = self.director_for_table(table_id)
        tournament_id = self.table_tournaments.get(table_id)
        if not director or not tournament_id:
            table = db.session.get(PokerTable, table_id)
            if table and table.tournament_id:
                return {"id": table.tournament_id, "state": "ended"}
            return None
        tournament = db.session.get(Tournament, tournament_id)
        view = director.status_dict()
        view["id"] = tournament_id
        view["name"] = tournament.name
        view["buy_in"] = tournament.buy_in
        # Show the level this table is actually playing. The clock may already
        # be in the next one; that takes effect when the next hand is dealt.
        structure = director.config.structure
        playing = director.table_level_index(TABLE_NO)
        if view["level_index"] > playing:
            view["seconds_to_next_level"] = 0
        view["level_index"] = playing
        view["level"] = structure.level(playing).to_dict()
        view["next_level"] = structure.level(playing + 1).to_dict()
        view["level_text"] = self.describe_level(tournament, structure.level(playing))
        view["next_level_text"] = self.describe_level(tournament, structure.level(playing + 1))
        mix = self.mix_for(tournament)
        if mix:
            from .table_manager import TableManager

            names = [getattr(TableManager.get_variant_rules(leg.variant), "game", leg.variant) for leg in mix.rotation]
            index = rotation_index(structure.level(playing), len(mix.rotation))
            # Same shape as a cash mixed table's rotation info: the table page
            # draws its rotation tracker from it.
            view["mixed_game"] = {
                "name": mix.display_name,
                "current_variant": names[index],
                "current_variant_index": index,
                "rotation_variants": names,
                "rotation_letters": [leg.letter for leg in mix.rotation],
                "hands_until_rotation": None,  # the game changes with the level
                "orbit_size": 0,
                "dealers_choice": False,
            }
        entry = director.entries.get(viewer_id) if viewer_id else None
        if entry:
            ranked = [e.entry_id for e in director.standings()]
            view["you"] = {
                "status": entry.status.value,
                "chips": entry.chips,
                "rank": ranked.index(entry.entry_id) + 1,
                "place": entry.place,
                "prize": entry.prize,
                "sitting_out": entry.sitting_out,
                "time_bank": round(self.time_banks.get((tournament_id, entry.entry_id), 0)),
            }
        turn = self.turns.get(table_id)
        if turn:
            now = time.monotonic()
            view["turn"] = {
                "id": f"{turn.key[1]}:{int(turn.started)}",
                "player_id": turn.player_id,
                "seconds_left": max(0, round(turn.started + turn.base_seconds - now)),
                "bank_left": max(0, round(min(turn.bank_seconds, turn.deadline - now))),
            }
        return view

    def list_views(self, limit: int = 50) -> list[dict[str, Any]]:
        """Open and running tournaments first, then the most recently finished."""
        active = (
            Tournament.query.filter(Tournament.state.in_([Tournament.STATE_REGISTERING, Tournament.STATE_RUNNING]))
            .order_by(Tournament.created_at.desc())
            .limit(limit)
            .all()
        )
        recent = (
            Tournament.query.filter(Tournament.state == Tournament.STATE_FINISHED)
            .order_by(Tournament.finished_at.desc())
            .limit(10)
            .all()
        )
        return [self.public_view(t) for t in active + recent]

    # -------------------------------------------------------------------- sockets

    @staticmethod
    def _ws():
        from .websocket_manager import get_websocket_manager

        return get_websocket_manager()

    def _announce(self, tournament: Tournament) -> None:
        """Tell every lobby that a tournament changed."""
        ws = self._ws()
        if not ws:
            return
        try:
            ws.socketio.emit("tournament_updated", {"tournament": json.loads(json.dumps(self.public_view(tournament)))})
        except Exception:
            logger.exception("Failed to announce tournament update")


tournament_manager = TournamentManager()
