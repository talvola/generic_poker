"""Whole tournaments played by bots, with the books checked after every hand.

Tournament stacks persist from hand to hand, so short stacks, antes posted for
less, and several players all-in for different amounts come up constantly —
situations a cash-style test (fresh stacks every hand) never reaches. Each seed
listed by name below once broke chip conservation or crashed the engine.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "tools"))

from tournament_sim import run_tournament  # noqa: E402

from generic_poker.tournament import TournamentState  # noqa: E402


def play(seeds, **kwargs):
    for seed in seeds:
        director = run_tournament(seed=seed, **kwargs)  # raises on any broken invariant
        assert director.state == TournamentState.FINISHED
        assert sum(e.prize for e in director.entries.values()) == director.prize_pool
        assert sorted(e.place for e in director.entries.values())[0] == 1


def test_no_limit_holdem_with_big_blind_ante():
    # seed 109: big-blind ante counted as the poster's wager stranded 120 chips
    # in a side pot nobody could win. seed 101: big blind all-in for the blind
    # with nothing left for the ante.
    play([*range(100, 112)], variant="hold_em", betting_structure="No Limit")


def test_no_limit_holdem_with_traditional_antes():
    play(range(100, 108), variant="hold_em", betting_structure="No Limit", ante_style="traditional")


def test_limit_holdem_side_pots():
    # seed 25: a 20-chip all-in after a 40-chip all-in built the side pots wrong
    # and lost 10 chips.
    play(range(20, 28), variant="hold_em", betting_structure="Limit")


def test_pot_limit_omaha_hi_lo():
    # seed 6: a side pot whose only eligible player had no qualifying low kept
    # its low half. seed 5: the last player with chips was offered a bet whose
    # minimum exceeded its maximum.
    play(range(5, 11), variant="omaha_8", betting_structure="Pot Limit", entrants=6)


def test_seven_card_stud():
    # seed 9/10: low card all-in for the ante was still asked to bring in.
    # seed 11: a bring-in for more than the stack drove the stack negative.
    # seed 16: big-bet raise rejected after the open pair folded.
    # seed 41: bring-in player could not complete with a stack under the small bet.
    play([*range(9, 18), 41], variant="7_card_stud", betting_structure="Limit", entrants=7)


def test_razz():
    play(range(9, 18), variant="razz", betting_structure="Limit", entrants=7)


def test_stud_hi_lo():
    play(range(9, 13), variant="7_card_stud_8", betting_structure="Limit", entrants=7)


def test_limit_badugi():
    play(range(3, 7), variant="badugi", betting_structure="Limit", entrants=6)


def test_draw_games():
    play(range(1, 4), variant="5_card_draw", betting_structure="No Limit", entrants=6)
    play(range(1, 4), variant="27_triple_draw", betting_structure="Limit", entrants=6)


def test_heads_up_and_aggressive_bots():
    play(range(3, 9), variant="hold_em", betting_structure="No Limit", entrants=2)
    play(range(3, 9), variant="hold_em", betting_structure="Pot Limit", bot_type="simple")


@pytest.mark.parametrize("structure", ["turbo", "regular", "deep", "hyper"])
def test_every_blind_structure_plays_to_a_winner(structure):
    play([7], variant="hold_em", betting_structure="No Limit", structure_name=structure)
