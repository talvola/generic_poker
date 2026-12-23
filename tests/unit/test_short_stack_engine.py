"""Engine behaviour with short stacks, antes and several all-ins.

Regression tests for bugs the tournament simulator found (see
tests/integration/test_tournament_sim.py for the seeded end-to-end runs).
"""

import pytest

from generic_poker.config.loader import BettingStructure, GameRules
from generic_poker.game.game import Game, GameState, PlayerAction
from generic_poker.game.pot import Pot


def holdem(ante=0, ante_style="big_blind", structure=BettingStructure.NO_LIMIT, sb=75, bb=150):
    rules = GameRules.from_file("data/game_configs/hold_em.json")
    kwargs = dict(
        structure=structure, ante=ante, ante_style=ante_style, min_buyin=1, max_buyin=10**9, auto_progress=False
    )
    if structure == BettingStructure.LIMIT:
        kwargs.update(small_bet=bb, big_bet=bb * 2)
    else:
        kwargs.update(small_blind=sb, big_blind=bb)
    return Game(rules, **kwargs)


def advance(game):
    """Run dealing / empty betting steps until a player must act or the hand ends."""
    while game.state != GameState.COMPLETE and game.current_step < len(game.rules.gameplay):
        if game.state == GameState.DEALING or (game.state == GameState.BETTING and game.current_player is None):
            game._next_step()
        else:
            break


def act(game, player_id, action, amount=0):
    assert game.current_player.id == player_id, f"expected {player_id} to act, got {game.current_player.id}"
    result = game.player_action(player_id, action, amount)
    assert result.success, result.error
    if result.advance_step and game.state != GameState.COMPLETE:
        game._next_step()
        advance(game)
    return result


def total_chips(game):
    return sum(p.stack for p in game.table.players.values())


# ------------------------------------------------------------------ ante style


def test_unknown_ante_style_is_rejected():
    with pytest.raises(ValueError, match="ante style"):
        holdem(ante=10, ante_style="everyone")


def test_big_blind_ante_is_posted_by_the_big_blind_only():
    game = holdem(ante=150)
    for pid in ("a", "b", "c"):
        game.add_player(pid, pid, 3000)
    game.table.button_seat = 1  # a = button, b = small blind, c = big blind
    game.start_hand(shuffle_deck=True)
    advance(game)
    stacks = {pid: p.stack for pid, p in game.table.players.items()}
    assert stacks == {"a": 3000, "b": 2925, "c": 2700}
    assert game.betting.get_total_pot() == 375


def test_traditional_antes_are_posted_by_every_player():
    game = holdem(ante=20, ante_style="traditional")
    for pid in ("a", "b", "c"):
        game.add_player(pid, pid, 3000)
    game.table.button_seat = 1
    game.start_hand(shuffle_deck=True)
    advance(game)
    stacks = {pid: p.stack for pid, p in game.table.players.items()}
    assert stacks == {"a": 2980, "b": 2905, "c": 2830}
    assert game.betting.get_total_pot() == 285
    # The blinds, not the antes, set what there is to call.
    assert game.betting.get_required_bet("a") == 150


def test_traditional_ante_takes_a_short_stacks_last_chips_before_the_blind():
    game = holdem(ante=20, ante_style="traditional")
    game.add_player("a", "a", 3000)
    game.add_player("b", "b", 15)  # cannot even cover the ante
    game.add_player("c", "c", 3000)
    game.table.button_seat = 1
    game.start_hand(shuffle_deck=True)
    advance(game)
    assert game.table.players["b"].stack == 0
    while game.state != GameState.COMPLETE:  # everyone folds or checks it down
        advance(game)
        if game.state == GameState.COMPLETE:
            break
        player = game.current_player
        actions = {a[0] for a in game.get_valid_actions(player.id)}
        act(game, player.id, PlayerAction.CHECK if PlayerAction.CHECK in actions else PlayerAction.FOLD)
    assert total_chips(game) == 6015


def test_big_blind_all_in_for_the_blind_posts_no_ante():
    game = holdem(ante=150)
    game.add_player("a", "a", 3000)
    game.add_player("b", "b", 100)  # big blind, all-in for less than the blind
    game.table.button_seat = 1  # heads-up: a = button / small blind
    game.start_hand(shuffle_deck=True)  # used to raise "not active in current round"
    advance(game)
    assert game.table.players["b"].stack == 0


# ---------------------------------------------------------------- dead money


def test_big_blind_ante_is_dead_money_when_a_short_stack_wins_by_a_fold():
    """Heads-up, 75/150 with a 150 big-blind ante. The small blind is all-in
    on the turn for less than the big blind has put in *including* the ante;
    the ante must not be treated as a wager the short stack failed to cover."""
    game = holdem(ante=150)
    game.add_player("short", "short", 480)
    game.add_player("big", "big", 3290)
    game.table.button_seat = 1  # short = button / small blind, big = big blind
    game.start_hand(shuffle_deck=True)
    advance(game)

    act(game, "short", PlayerAction.CALL, 150)
    act(game, "big", PlayerAction.CHECK)
    act(game, "big", PlayerAction.CHECK)  # flop
    act(game, "short", PlayerAction.BET, 150)
    act(game, "big", PlayerAction.CALL, 150)
    act(game, "big", PlayerAction.BET, 150)  # turn
    act(game, "short", PlayerAction.RAISE, 180)  # all-in for 30 more
    act(game, "big", PlayerAction.FOLD)

    assert game.state == GameState.COMPLETE
    assert game.table.players["short"].stack == 1080  # every chip in the pot
    assert game.table.players["big"].stack == 2690
    assert total_chips(game) == 480 + 3290


# ------------------------------------------------------------------ pot layers


def test_settle_layers_out_of_order_all_ins():
    """A 40 all-in, then a smaller 20 all-in, then bigger bets and two folds."""
    pot = Pot()
    bets = [
        ("sb", 50, False, 2560),
        ("bb", 100, False, 5850),
        ("p40", 40, True, 40),
        ("f1", 100, False, 680),
        ("p200", 100, False, 770),
        ("p20", 20, True, 20),
        ("f2", 100, False, 3580),
        ("sb", 100, False, 2510),
        ("bb", 200, False, 5750),
        ("p200", 200, False, 670),
        ("sb", 200, False, 2460),
    ]
    for pid, total, all_in, stack in bets:
        pot.add_bet(pid, total, all_in, stack)
    live = {"sb", "bb", "p40", "p200", "p20"}  # f1 and f2 folded with 100 in each
    pot.settle(live)

    current = pot.round_pots[-1]
    assert current.main_pot.amount == 140 and current.main_pot.eligible_players == live
    assert [(p.amount, p.eligible_players) for p in current.side_pots] == [
        (120, {"sb", "bb", "p40", "p200"}),
        (600, {"sb", "bb", "p200"}),
    ]
    assert pot.total == 860  # every chip accounted for


def test_settle_gives_everything_to_the_last_player_standing():
    pot = Pot()
    pot.add_dead_ante("a", 150, False)
    pot.add_bet("a", 600, False, 3000)
    pot.add_bet("b", 480, True, 480)
    pot.settle({"b"})  # a folded
    current = pot.round_pots[-1]
    assert current.main_pot.amount == 1230 and current.main_pot.eligible_players == {"b"}
    assert current.side_pots == []


def test_settle_is_a_no_op_when_the_pots_are_already_right():
    pot = Pot()
    pot.add_bet("a", 100, False, 1000)
    pot.add_bet("b", 100, False, 1000)
    pot.settle({"a", "b"})
    current = pot.round_pots[-1]
    assert current.main_pot.amount == 200 and current.side_pots == []


# ------------------------------------------------------- nobody to bet against


def test_the_last_player_with_chips_is_not_asked_to_bet_against_all_in_opponents():
    """Heads-up pot-limit: the big blind is all-in for 50, the small blind has
    posted 400. Nobody is left to bet against, so the hand runs out by itself
    (it used to offer a bet whose minimum exceeded its maximum)."""
    rules = GameRules.from_file("data/game_configs/omaha_8.json")
    game = Game(
        rules,
        structure=BettingStructure.POT_LIMIT,
        small_blind=400,
        big_blind=800,
        ante=0,
        min_buyin=1,
        max_buyin=10**9,
        auto_progress=False,
    )
    game.add_player("big", "big", 8950)
    game.add_player("short", "short", 50)
    game.table.button_seat = 1  # big = button / small blind, short = big blind
    game.start_hand(shuffle_deck=True)
    advance(game)
    assert game.state == GameState.COMPLETE
    assert total_chips(game) == 9000
    assert game.table.players["big"].stack >= 8900  # got the uncalled 350 back
