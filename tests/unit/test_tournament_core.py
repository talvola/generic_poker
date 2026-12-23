"""Tournament core: blind structures, the clock, payouts and the director."""

import random

import pytest

from generic_poker.config.loader import BettingStructure, GameRules
from generic_poker.tournament import (
    BlindStructure,
    ChipConservationError,
    Level,
    TournamentClock,
    TournamentConfig,
    TournamentDirector,
    TournamentError,
    TournamentState,
    compute_payouts,
    game_kwargs,
    payout_percentages,
)
from generic_poker.tournament.payouts import split_tied_prizes


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def rules(name: str) -> GameRules:
    return GameRules.from_file(f"data/game_configs/{name}.json")


def make_director(entrants=3, seats=3, buy_in=100, clock=None, **config):
    structure = BlindStructure.load("turbo")
    director = TournamentDirector(
        TournamentConfig("Test", buy_in, structure, seats_per_table=seats, max_entrants=entrants, **config),
        time_fn=clock or FakeClock(),
    )
    return director


def fill_and_start(director, count):
    for i in range(count):
        director.register(f"p{i}", f"Player {i}", is_bot=i > 0)
    director.start(random.Random(1))
    return director


# ---------------------------------------------------------------- structures


def test_every_structure_on_disk_loads_and_escalates():
    structures = BlindStructure.available()
    assert {s.name for s in structures} >= {"turbo", "regular", "deep", "hyper"}
    for structure in structures:
        blinds = [lv.big_blind for lv in structure.levels]
        assert blinds == sorted(blinds) and len(set(blinds)) == len(blinds), structure.name
        assert structure.starting_stack >= 25 * structure.levels[0].big_blind


def test_levels_keep_doubling_past_the_end_of_the_structure():
    structure = BlindStructure.load("turbo")
    last = structure.levels[-1]
    beyond = structure.level(len(structure.levels) + 1)
    assert beyond.big_blind == last.big_blind * 4
    assert beyond.number == len(structure.levels) + 2


def test_unknown_or_unsafe_structure_names_are_rejected():
    with pytest.raises(ValueError):
        BlindStructure.load("no_such_structure")
    with pytest.raises(ValueError):
        BlindStructure.load("../game_configs/hold_em")


def test_level_seconds_can_be_overridden():
    fast = BlindStructure.load("regular").with_level_seconds(30)
    assert {lv.duration_seconds for lv in fast.levels} == {30}
    assert fast.levels[3].big_blind == BlindStructure.load("regular").levels[3].big_blind


def test_clock_pauses_and_reports_level_position():
    clock = FakeClock()
    structure = BlindStructure.load("turbo")  # 300s levels
    tc = TournamentClock(time_fn=clock)
    tc.start()
    clock.now = 310
    assert tc.position(structure) == (1, 290)
    tc.pause()
    clock.now = 5000  # paused time does not count
    assert tc.position(structure) == (1, 290)
    tc.start()
    clock.now = 5300
    assert tc.position(structure)[0] == 2


LEVEL = Level(number=5, small_blind=75, big_blind=150, ante=150)


def test_stakes_for_a_no_limit_blinds_game_use_the_big_blind_ante():
    kwargs = game_kwargs(rules("hold_em"), BettingStructure.NO_LIMIT, LEVEL)
    assert (kwargs["small_blind"], kwargs["big_blind"], kwargs["ante"]) == (75, 150, 150)
    assert kwargs["ante_style"] == "big_blind"
    assert kwargs["auto_progress"] is False


def test_traditional_antes_are_a_fraction_of_the_big_blind_ante():
    kwargs = game_kwargs(rules("hold_em"), BettingStructure.NO_LIMIT, LEVEL, ante_style="traditional")
    assert kwargs["ante_style"] == "traditional"
    assert 0 < kwargs["ante"] <= 150 // 5


def test_stakes_for_limit_and_stud_games_are_derived_from_the_blinds():
    limit = game_kwargs(rules("hold_em"), BettingStructure.LIMIT, LEVEL)
    assert (limit["small_bet"], limit["big_bet"], limit["ante"]) == (300, 600, 0)
    stud = game_kwargs(rules("7_card_stud"), BettingStructure.LIMIT, LEVEL)
    assert (stud["small_bet"], stud["big_bet"]) == (300, 600)
    assert stud["ante"] == 75 and 0 < stud["bring_in"] < stud["small_bet"]


def test_engine_accepts_any_stack_size_in_a_tournament_game():
    from generic_poker.game.game import Game

    game = Game(**game_kwargs(rules("hold_em"), BettingStructure.NO_LIMIT, LEVEL))
    game.add_player("short", "Short", 1)
    game.add_player("huge", "Huge", 5_000_000)
    assert len(game.table.players) == 2


# -------------------------------------------------------------------- payouts


@pytest.mark.parametrize("entrants,expected", [(2, [100]), (6, [65, 35]), (9, [50, 30, 20]), (10, [50, 30, 20])])
def test_sit_and_go_payout_tables(entrants, expected):
    assert payout_percentages(entrants) == expected


@pytest.mark.parametrize("entrants", [2, 5, 6, 9, 18, 27, 45, 180, 1000])
def test_payouts_always_sum_to_the_pool_and_never_increase(entrants):
    pool = 137 * entrants + 3  # awkward on purpose
    prizes = compute_payouts(pool, entrants)
    assert sum(prizes) == pool
    assert prizes == sorted(prizes, reverse=True)
    assert len(prizes) < entrants


def test_tied_places_split_the_prizes_they_span():
    prizes = [500, 300, 201]
    assert split_tied_prizes(prizes, 2, 2) == [251, 250]  # 2nd + 3rd money, odd chip to the first
    assert split_tied_prizes(prizes, 3, 2) == [101, 100]  # 3rd money shared with an unpaid 4th
    assert split_tied_prizes(prizes, 4, 2) == [0, 0]


# ------------------------------------------------------------------- director


def test_registration_rules():
    director = make_director(entrants=3)
    director.register("a", "A")
    with pytest.raises(TournamentError, match="Already registered"):
        director.register("a", "A")
    director.register("b", "B", is_bot=True)
    director.unregister("b")
    director.register("b", "B", is_bot=True)
    director.register("c", "C", is_bot=True)
    assert director.is_full
    with pytest.raises(TournamentError, match="full"):
        director.register("d", "D")


def test_bots_count_toward_the_prize_pool():
    director = fill_and_start(make_director(entrants=3, buy_in=100), 3)
    assert director.prize_pool == 300  # one human, two house-funded bots
    assert director.payouts == [300]


def test_start_draws_seats_and_a_button_and_deals_starting_stacks():
    director = fill_and_start(make_director(entrants=6, seats=6), 6)
    assert director.state == TournamentState.RUNNING
    seats = [e.seat for e in director.players_at(1)]
    assert sorted(seats) == [1, 2, 3, 4, 5, 6]
    assert director.button_seats[1] in seats
    assert {e.chips for e in director.entries.values()} == {1500}
    with pytest.raises(TournamentError):
        director.register("late", "Late")
    with pytest.raises(TournamentError):
        director.unregister("p0")


def test_a_short_field_can_be_started_and_cancellation_refunds_everyone():
    director = make_director(entrants=6, seats=6)
    director.register("a", "A")
    assert not director.can_start
    director.register("b", "B")
    assert director.can_start
    refunds = director.cancel()
    assert {e.entry_id for e in refunds} == {"a", "b"}
    assert director.state == TournamentState.CANCELLED
    with pytest.raises(TournamentError):
        director.start()


def test_multi_table_configs_are_refused_for_now():
    with pytest.raises(ValueError, match="Multi-table"):
        TournamentConfig("Big", 100, BlindStructure.load("turbo"), seats_per_table=9, max_entrants=18)


def test_a_new_level_only_takes_effect_between_hands():
    clock = FakeClock()
    director = fill_and_start(make_director(entrants=3, clock=clock), 3)
    first = director.next_directive(1)
    assert (first.action, first.level_index, first.level_changed) == ("deal", 0, True)
    assert director.next_directive(1).action == "hold"  # hand in progress

    clock.now = 301  # the clock passes level 2 mid-hand...
    assert director.table_level(1).number == 1  # ...but the table is still playing level 1
    director.on_hand_complete(1, {"p0": 1500, "p1": 1500, "p2": 1500})

    second = director.next_directive(1)
    assert (second.level_index, second.level_changed) == (1, True)
    director.on_hand_complete(1, {"p0": 1500, "p1": 1500, "p2": 1500})
    third = director.next_directive(1)
    assert (third.level_index, third.level_changed) == (1, False)


def test_elimination_places_prizes_and_the_winner():
    director = fill_and_start(make_director(entrants=3, buy_in=100, payout_percentages=[60, 40]), 3)
    director.next_directive(1)
    report = director.on_hand_complete(1, {"p0": 3000, "p1": 1500, "p2": 0})
    assert [(e.entry_id, e.place, e.prize) for e in report.eliminations] == [("p2", 3, 0)]
    assert not report.finished

    director.next_directive(1)
    report = director.on_hand_complete(1, {"p0": 0, "p1": 4500})
    assert [(e.entry_id, e.place, e.prize) for e in report.eliminations] == [("p0", 2, 120)]
    assert report.finished and report.winner_id == "p1" and report.winner_prize == 180
    assert director.state == TournamentState.FINISHED
    assert director.next_directive(1).action == "finished"
    director.check_invariants()
    assert [e.entry_id for e in director.standings()] == ["p1", "p0", "p2"]


def test_players_busting_on_the_same_hand_rank_by_starting_stack():
    director = fill_and_start(make_director(entrants=4, seats=4, buy_in=100, payout_percentages=[50, 30, 20]), 4)
    director.next_directive(1)
    director.on_hand_complete(1, {"p0": 2500, "p1": 500, "p2": 1000, "p3": 2000})
    director.next_directive(1)
    report = director.on_hand_complete(1, {"p0": 4000, "p1": 0, "p2": 0, "p3": 2000})
    by_id = {e.entry_id: e for e in report.eliminations}
    assert by_id["p1"].place == 4 and by_id["p1"].prize == 0  # started the hand with fewer chips
    assert by_id["p2"].place == 3 and by_id["p2"].prize == 80
    assert not by_id["p2"].tied


def test_equal_stacks_busting_together_tie_and_split_the_money():
    director = fill_and_start(make_director(entrants=3, buy_in=100, payout_percentages=[50, 30, 20]), 3)
    director.next_directive(1)
    report = director.on_hand_complete(1, {"p0": 4500, "p1": 0, "p2": 0})
    assert {e.place for e in report.eliminations} == {2}
    assert sorted(e.prize for e in report.eliminations) == [75, 75]  # 2nd (90) + 3rd (60), shared
    assert all(e.tied for e in report.eliminations)
    assert report.finished and report.winner_prize == 150
    director.check_invariants()


def test_chips_appearing_or_vanishing_is_an_error():
    director = fill_and_start(make_director(entrants=3), 3)
    director.next_directive(1)
    with pytest.raises(ChipConservationError):
        director.on_hand_complete(1, {"p0": 1500, "p1": 1500, "p2": 1400})
    with pytest.raises(TournamentError):
        director.on_hand_complete(1, {"p0": 3000, "p1": 1500})  # a player is missing


def test_a_voided_hand_can_be_dealt_again():
    director = fill_and_start(make_director(entrants=3), 3)
    assert director.next_directive(1).action == "deal"
    director.abort_hand(1)
    assert director.next_directive(1).action == "deal"


def test_a_paused_tournament_holds_its_tables():
    director = fill_and_start(make_director(entrants=3), 3)
    director.clock.pause()
    held = director.next_directive(1)
    assert held.action == "hold" and "paused" in held.reason
    director.clock.start()
    assert director.next_directive(1).action == "deal"


def test_status_snapshot_before_and_during_play():
    clock = FakeClock()
    director = make_director(entrants=3, buy_in=100, clock=clock)
    director.register("p0", "Hero")
    waiting = director.status_dict()
    assert waiting["state"] == "registering" and waiting["entrants"] == 1
    assert sum(waiting["payouts"]) == 300 and waiting["payouts_final"] is False  # projected for a full field

    director.register("p1", "B", is_bot=True)
    director.register("p2", "C", is_bot=True)
    director.start(random.Random(3))
    clock.now = 100
    status = director.status_dict()
    assert status["remaining"] == 3 and status["average_stack"] == 1500
    assert status["seconds_to_next_level"] == 200
    assert status["level"]["big_blind"] == 20 and status["next_level"]["big_blind"] == 30
    assert status["payouts_final"] is True
