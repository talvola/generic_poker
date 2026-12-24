#!/usr/bin/env python
"""Offline tournament simulator: bots play a whole tournament in seconds.

Drives the tournament director and the core engine directly (no web server,
no DB) on a fake clock, and checks the books after every hand:

  * chips in play == starting stack x entries
  * every entry finishes with exactly one place
  * prizes sum exactly to the prize pool

Usage:
    python tools/tournament_sim.py                                  # 9-handed NL hold'em turbo
    python tools/tournament_sim.py --variant omaha_8 --structure "Pot Limit" --entrants 6
    python tools/tournament_sim.py --variant 7_card_stud --structure Limit --entrants 7
    python tools/tournament_sim.py --ante-style traditional --seed 7 --runs 20
"""

import argparse
import logging
import os
import random
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from generic_poker.config.loader import BettingStructure, GameActionType, GameRules
from generic_poker.config.mixed_game_loader import MixedGameConfig
from generic_poker.game.game import Game
from generic_poker.game.game_state import GameState, PlayerAction
from generic_poker.tournament import (
    BlindStructure,
    TournamentConfig,
    TournamentDirector,
    game_kwargs,
    rotation_index,
)
from online_poker.services.simple_bot import BotDecision, SimpleBot

CONFIG_DIR = os.path.join(os.path.dirname(__file__), "..", "data", "game_configs")
MIX_DIR = os.path.join(os.path.dirname(__file__), "..", "data", "mixed_game_configs")
MAX_ACTIONS_PER_HAND = 1000


class FakeClock:
    """Tournament time advances a fixed amount per hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class SimulationError(Exception):
    pass


class CautiousBot(SimpleBot):
    """Checks and calls mostly, raises the minimum now and then.

    SimpleBot shoves often enough that a no-limit tournament ends in a dozen
    hands; this one keeps players alive long enough to climb the blind levels,
    which is what the simulator is here to exercise."""

    BETTING = {
        PlayerAction.FOLD,
        PlayerAction.CHECK,
        PlayerAction.CALL,
        PlayerAction.BET,
        PlayerAction.RAISE,
        PlayerAction.BRING_IN,
        PlayerAction.COMPLETE,
    }

    def __init__(self, player_id: str, username: str, rng: random.Random):
        super().__init__(player_id, username)
        self.rng = rng

    def choose_action_full(self, valid_actions, game=None, player_id=None) -> BotDecision:
        actions = {a[0]: a for a in valid_actions}
        if not actions or not set(actions) <= self.BETTING:
            return super().choose_action_full(valid_actions, game, player_id)
        roll = self.rng.random()
        aggressive = next(
            (actions[a] for a in (PlayerAction.BET, PlayerAction.RAISE, PlayerAction.COMPLETE) if a in actions), None
        )
        if aggressive and roll < 0.12:
            return BotDecision(aggressive[0], aggressive[1])  # minimum bet / raise
        if PlayerAction.CHECK in actions:
            return BotDecision(PlayerAction.CHECK, 0)
        if PlayerAction.BRING_IN in actions:
            return BotDecision(PlayerAction.BRING_IN, actions[PlayerAction.BRING_IN][1])
        if PlayerAction.CALL in actions and roll < 0.70:
            return BotDecision(PlayerAction.CALL, actions[PlayerAction.CALL][1])
        if PlayerAction.FOLD in actions:
            return BotDecision(PlayerAction.FOLD, 0)
        first = valid_actions[0]
        return BotDecision(first[0], first[1])


def advance_non_player_steps(game: Game) -> None:
    while game.state != GameState.COMPLETE:
        if game.current_step >= len(game.rules.gameplay):
            break
        if game.state == GameState.DEALING:
            step = game.rules.gameplay[game.current_step]
            if step.action_type == GameActionType.CHOOSE and game.current_player is not None:
                break
            game._next_step()
        elif game.state == GameState.BETTING and game.current_player is None:
            game._next_step()
        else:
            break


def play_hand(game: Game, bots: dict) -> None:
    game.start_hand(shuffle_deck=True)
    advance_non_player_steps(game)
    for _ in range(MAX_ACTIONS_PER_HAND):
        if game.state == GameState.COMPLETE:
            return
        player = game.current_player
        if player is None:
            advance_non_player_steps(game)
            if game.current_player is None and game.state != GameState.COMPLETE:
                raise SimulationError("hand stalled with nobody to act")
            continue
        valid_actions = game.get_valid_actions(player.id)
        if not valid_actions:
            raise SimulationError(f"{player.name} has no valid actions")
        decision = bots[player.id].choose_action_full(valid_actions, game, player.id)
        result = game.player_action(
            player.id,
            decision.action,
            decision.amount or 0,
            cards=decision.cards,
            declaration_data=decision.declaration_data,
        )
        if not result.success:
            raise SimulationError(f"action rejected for {player.name}: {result.error}")
        # Never call _next_step() once the hand is COMPLETE — it re-awards the pot.
        if result.advance_step and game.state != GameState.COMPLETE:
            game._next_step()
            advance_non_player_steps(game)
    raise SimulationError("hand exceeded the action limit")


def build_game(rules, betting_structure, level, ante_style, director, table_no, button_seat):
    """A fresh Game at ``level`` with the table's surviving players re-seated."""
    game = Game(**game_kwargs(rules, betting_structure, level, ante_style))
    for entry in director.players_at(table_no):
        game.add_player(entry.entry_id, entry.name, entry.chips, preferred_seat=entry.seat)
    game.table.button_seat = button_seat
    return game


def run_tournament(
    variant: str = "hold_em",
    betting_structure: str = "No Limit",
    entrants: int = 9,
    seats: int | None = None,
    structure_name: str = "turbo",
    ante_style: str = "big_blind",
    buy_in: int = 100,
    seed: int | None = None,
    seconds_per_hand: float = 45.0,
    max_hands: int = 20000,
    bot_type: str = "cautious",
    verbose: bool = False,
) -> TournamentDirector:
    """Play one tournament to the end and return the finished director.

    Raises on any broken invariant, so it doubles as a regression check."""
    rng = random.Random(seed)
    if seed is not None:
        random.seed(seed)  # SimpleBot draws from the module-level generator
    # A mixed game (horse, 8_game_mix, ...) plays one game of its rotation per level.
    mix_file = os.path.join(MIX_DIR, f"{variant}.json")
    if os.path.exists(mix_file):
        mix = MixedGameConfig.from_file(mix_file)
        legs = [
            (
                GameRules.from_file(os.path.join(CONFIG_DIR, f"{leg.variant}.json")),
                BettingStructure(leg.betting_structure),
            )
            for leg in mix.rotation
        ]
        game_name = mix.display_name
        max_seats = min([mix.max_players] + [leg_rules.max_players for leg_rules, _ in legs])
    else:
        rules = GameRules.from_file(os.path.join(CONFIG_DIR, f"{variant}.json"))
        legs = [(rules, BettingStructure(betting_structure))]
        game_name = rules.game
        max_seats = rules.max_players
    seats = seats or min(entrants, max_seats)
    if seats > max_seats:
        raise SimulationError(f"{game_name} seats at most {max_seats}")

    clock = FakeClock()
    config = TournamentConfig(
        name=f"Sim {game_name}",
        buy_in=buy_in,
        structure=BlindStructure.load(structure_name),
        seats_per_table=seats,
        max_entrants=entrants,
        ante_style=ante_style,
    )
    director = TournamentDirector(config, time_fn=clock)
    bots = {}
    for i in range(entrants):
        entry = director.register(f"bot_{i}", f"Bot-{i}", is_bot=True)
        if bot_type == "simple":
            bots[entry.entry_id] = SimpleBot(entry.entry_id, entry.name)
        else:
            bots[entry.entry_id] = CautiousBot(entry.entry_id, entry.name, rng)
    director.start(rng)
    director.check_invariants()

    table_no = 1
    game = None
    button_seat = director.button_seats[table_no]
    while True:
        directive = director.next_directive(table_no)
        if directive.action == "finished":
            break
        if directive.action != "deal":
            raise SimulationError(f"table held: {directive.reason}")
        if game is None or directive.level_changed:
            rules, structure = legs[rotation_index(directive.level, len(legs))]
            game = build_game(rules, structure, directive.level, ante_style, director, table_no, button_seat)
            if verbose:
                lv = directive.level
                print(
                    f"  level {lv.number}: {rules.game} ({structure.value}) {lv.small_blind}/{lv.big_blind} ante {lv.ante}"
                )
        game.table.set_deck_seed(rng.randrange(2**31))
        if director.hands_played > 0:
            game.table.move_button()
        play_hand(game, bots)
        button_seat = game.table.button_seat

        report = director.on_hand_complete(table_no, {pid: p.stack for pid, p in game.table.players.items()})
        director.check_invariants()
        for out in report.eliminations:
            game.remove_player(out.entry_id)
            if verbose:
                tie = " (tie)" if out.tied else ""
                print(
                    f"  hand {director.hands_played}: {director.entries[out.entry_id].name} out in "
                    f"place {out.place}{tie}, prize {out.prize}"
                )
        clock.now += seconds_per_hand
        if director.hands_played > max_hands:
            raise SimulationError(f"no winner after {max_hands} hands")

    director.check_invariants()
    places = sorted(e.place for e in director.entries.values())
    if places[0] != 1 or places[-1] > entrants:
        raise SimulationError(f"bad finishing places: {places}")
    return director


def main() -> None:
    parser = argparse.ArgumentParser(description="Play bot tournaments offline and check the books.")
    parser.add_argument("--variant", default="hold_em", help="Game config name (default: hold_em)")
    parser.add_argument("--structure", default="No Limit", help='Betting structure: "No Limit", "Pot Limit", "Limit"')
    parser.add_argument("--entrants", type=int, default=9)
    parser.add_argument("--seats", type=int, default=None, help="Seats at the table (default: entrants)")
    parser.add_argument("--blinds", default="turbo", help="Blind structure name (data/tournament_structures)")
    parser.add_argument("--ante-style", default="big_blind", choices=["big_blind", "traditional"])
    parser.add_argument("--buy-in", type=int, default=100)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--bots", default="cautious", choices=["cautious", "simple"])
    parser.add_argument("--runs", type=int, default=1, help="Tournaments to play (seed increments per run)")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(level=logging.CRITICAL)
    started = time.monotonic()
    hands = 0
    for run in range(args.runs):
        seed = None if args.seed is None else args.seed + run
        director = run_tournament(
            variant=args.variant,
            betting_structure=args.structure,
            entrants=args.entrants,
            seats=args.seats,
            structure_name=args.blinds,
            ante_style=args.ante_style,
            buy_in=args.buy_in,
            seed=seed,
            bot_type=args.bots,
            verbose=args.verbose,
        )
        hands += director.hands_played
        if args.runs == 1 or args.verbose:
            print(
                f"{director.config.name}: {director.entrant_count} entrants, {director.hands_played} hands, "
                f"finished at level {director.level_index + 1}, prize pool {director.prize_pool}"
            )
            for entry in director.standings():
                print(f"  {entry.place:>2}  {entry.name:<10} {entry.prize:>6}")
    elapsed = time.monotonic() - started
    print(f"OK: {args.runs} tournament(s), {hands} hands, {elapsed:.1f}s — all invariants held")


if __name__ == "__main__":
    main()
