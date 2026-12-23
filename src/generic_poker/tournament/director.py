"""The tournament director: registration, seating, levels, eliminations, prizes.

The director owns everything that happens *between* hands. Whoever runs the
tables (the online platform, or the offline simulator) follows one loop per
table:

    directive = director.next_directive(table_no)     # may we deal? at what level?
    ... play one hand at that level ...
    report = director.on_hand_complete(table_no, {entry_id: chips_after_hand})

Tournament chips are not money. The director reports buy-ins and prizes; the
caller moves the money.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from generic_poker.tournament.payouts import compute_payouts, split_tied_prizes
from generic_poker.tournament.structure import BlindStructure, Level, TournamentClock


class TournamentError(Exception):
    """A request the tournament cannot honour (full, wrong state, ...)."""


class ChipConservationError(TournamentError):
    """Chips appeared or vanished during a hand — always an engine or wiring bug."""


class TournamentState(str, Enum):
    REGISTERING = "registering"
    RUNNING = "running"
    FINISHED = "finished"
    CANCELLED = "cancelled"


class EntryStatus(str, Enum):
    REGISTERED = "registered"
    PLAYING = "playing"
    BUSTED = "busted"


@dataclass
class Entry:
    """One entrant. Bots are entries like any other (house-funded buy-in)."""

    entry_id: str
    name: str
    is_bot: bool = False
    status: EntryStatus = EntryStatus.REGISTERED
    chips: int = 0
    table_no: int | None = None
    seat: int | None = None
    place: int | None = None
    prize: int = 0
    sitting_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "name": self.name,
            "is_bot": self.is_bot,
            "status": self.status.value,
            "chips": self.chips,
            "table_no": self.table_no,
            "seat": self.seat,
            "place": self.place,
            "prize": self.prize,
            "sitting_out": self.sitting_out,
        }


@dataclass
class TournamentConfig:
    name: str
    buy_in: int
    structure: BlindStructure
    seats_per_table: int
    max_entrants: int
    min_entrants: int = 2
    fee: int = 0
    ante_style: str = "big_blind"
    starting_stack: int | None = None  # None = the structure's own
    payout_percentages: list[float] | None = None  # None = standard table for the field size

    def __post_init__(self) -> None:
        if self.buy_in < 0 or self.fee < 0:
            raise ValueError("Buy-in and fee cannot be negative")
        if self.seats_per_table < 2:
            raise ValueError("A table needs at least 2 seats")
        if not 2 <= self.min_entrants <= self.max_entrants:
            raise ValueError("Need 2 <= min_entrants <= max_entrants")
        if self.max_entrants > self.seats_per_table:
            raise ValueError("Multi-table tournaments are not supported yet (GitHub #47)")
        if self.ante_style not in ("big_blind", "traditional"):
            raise ValueError(f"Unknown ante style: {self.ante_style!r}")

    @property
    def stack(self) -> int:
        return self.starting_stack or self.structure.starting_stack


@dataclass(frozen=True)
class Elimination:
    entry_id: str
    place: int  # best place of a tied group
    prize: int
    tied: bool = False


@dataclass
class HandReport:
    """What a completed hand changed."""

    table_no: int
    eliminations: list[Elimination] = field(default_factory=list)
    finished: bool = False
    winner_id: str | None = None
    winner_prize: int = 0


@dataclass(frozen=True)
class Directive:
    """The director's answer to "may this table deal another hand?"."""

    action: str  # "deal" | "hold" | "finished"
    level_index: int = 0
    level: Level | None = None
    level_changed: bool = False  # the table must be rebuilt at the new stakes
    reason: str = ""


class TournamentDirector:
    """Runs one tournament. Pure state machine — no I/O, injectable clock."""

    def __init__(self, config: TournamentConfig, time_fn: Callable[[], float] = time.monotonic):
        self.config = config
        self.state = TournamentState.REGISTERING
        self.entries: dict[str, Entry] = {}
        self.clock = TournamentClock(time_fn=time_fn)
        self.payouts: list[int] = []  # prize per place, set when play starts
        self.button_seats: dict[int, int] = {}  # initial button seat per table
        self.hands_played = 0
        self._table_levels: dict[int, int] = {}  # level index each table last dealt at
        self._tables_in_hand: set[int] = set()

    # ---------------------------------------------------------------- registration

    @property
    def entrant_count(self) -> int:
        return len(self.entries)

    @property
    def is_full(self) -> bool:
        return self.entrant_count >= self.config.max_entrants

    @property
    def prize_pool(self) -> int:
        """Every entry's buy-in, bots included; the fee is not part of the pool."""
        return self.config.buy_in * self.entrant_count

    def register(self, entry_id: str, name: str, is_bot: bool = False) -> Entry:
        if self.state != TournamentState.REGISTERING:
            raise TournamentError("Registration is closed")
        if entry_id in self.entries:
            raise TournamentError("Already registered")
        if self.is_full:
            raise TournamentError("Tournament is full")
        entry = Entry(entry_id=entry_id, name=name, is_bot=is_bot)
        self.entries[entry_id] = entry
        return entry

    def unregister(self, entry_id: str) -> Entry:
        if self.state != TournamentState.REGISTERING:
            raise TournamentError("Cannot unregister once the tournament has started")
        if entry_id not in self.entries:
            raise TournamentError("Not registered")
        return self.entries.pop(entry_id)

    def cancel(self) -> list[Entry]:
        """Cancel before play starts. Returns the entries owed a refund."""
        if self.state != TournamentState.REGISTERING:
            raise TournamentError("Only a tournament that has not started can be cancelled")
        self.state = TournamentState.CANCELLED
        return list(self.entries.values())

    # ---------------------------------------------------------------------- start

    @property
    def can_start(self) -> bool:
        return self.state == TournamentState.REGISTERING and self.entrant_count >= self.config.min_entrants

    def start(self, rng: random.Random | None = None) -> None:
        """Close registration, draw seats and the button, start the clock."""
        if not self.can_start:
            raise TournamentError("Tournament cannot start yet")
        rng = rng or random.Random()
        entrants = list(self.entries.values())
        seats = rng.sample(range(1, self.config.seats_per_table + 1), len(entrants))
        for entry, seat in zip(entrants, seats, strict=True):
            entry.status = EntryStatus.PLAYING
            entry.chips = self.config.stack
            entry.table_no = 1
            entry.seat = seat
        self.button_seats[1] = rng.choice(seats)
        self.payouts = compute_payouts(self.prize_pool, len(entrants), self.config.payout_percentages)
        self.state = TournamentState.RUNNING
        self.clock.start()

    # --------------------------------------------------------------------- levels

    @property
    def level_index(self) -> int:
        return self.clock.position(self.config.structure)[0]

    @property
    def current_level(self) -> Level:
        return self.config.structure.level(self.level_index)

    @property
    def seconds_to_next_level(self) -> float:
        return self.clock.position(self.config.structure)[1]

    def table_level_index(self, table_no: int) -> int:
        """Index of the level a table is playing (0 before its first hand)."""
        return self._table_levels.get(table_no, 0)

    def table_level(self, table_no: int) -> Level:
        """The level a table is playing (it lags the clock until its next hand)."""
        return self.config.structure.level(self._table_levels.get(table_no, 0))

    # ---------------------------------------------------------------- hand cycle

    def players_at(self, table_no: int) -> list[Entry]:
        """Entries still playing at a table, in seat order."""
        seated = [e for e in self.entries.values() if e.status == EntryStatus.PLAYING and e.table_no == table_no]
        return sorted(seated, key=lambda e: e.seat or 0)

    @property
    def remaining(self) -> list[Entry]:
        return [e for e in self.entries.values() if e.status == EntryStatus.PLAYING]

    def next_directive(self, table_no: int) -> Directive:
        """Decide whether ``table_no`` deals another hand, and at which level.

        A new level only ever takes effect here — between hands."""
        if self.state == TournamentState.FINISHED:
            return Directive("finished", reason="Tournament is over")
        if self.state != TournamentState.RUNNING:
            return Directive("hold", reason=f"Tournament is {self.state.value}")
        if table_no in self._tables_in_hand:
            return Directive("hold", reason="Hand in progress")
        if len(self.players_at(table_no)) < 2:
            return Directive("hold", reason="Waiting for players")
        if not self.clock.running:
            return Directive("hold", reason="Tournament is paused")

        index = self.level_index
        changed = self._table_levels.get(table_no) != index
        self._table_levels[table_no] = index
        self._tables_in_hand.add(table_no)
        return Directive("deal", level_index=index, level=self.config.structure.level(index), level_changed=changed)

    def hand_in_progress(self, table_no: int) -> bool:
        """True between a "deal" directive and that hand's completion."""
        return table_no in self._tables_in_hand

    def abort_hand(self, table_no: int) -> None:
        """A dealt hand was voided (crash, restart): chips stay as they were."""
        self._tables_in_hand.discard(table_no)

    def on_hand_complete(self, table_no: int, stacks: dict[str, int]) -> HandReport:
        """Record the stacks after a hand; eliminate anyone at zero.

        Players eliminated on the same hand finish in order of the chips they
        *started* the hand with. Equal starting stacks tie: they share the
        place and split the prize money for the places they span."""
        if self.state != TournamentState.RUNNING:
            raise TournamentError("Tournament is not running")
        seated = self.players_at(table_no)
        expected_ids = {e.entry_id for e in seated}
        if set(stacks) != expected_ids:
            raise TournamentError(
                f"Table {table_no} reported players {sorted(stacks)}; expected {sorted(expected_ids)}"
            )
        before = sum(e.chips for e in seated)
        after = sum(stacks.values())
        if before != after or any(chips < 0 for chips in stacks.values()):
            raise ChipConservationError(f"Table {table_no}: {before} chips before the hand, {after} after")

        self._tables_in_hand.discard(table_no)
        self.hands_played += 1
        report = HandReport(table_no=table_no)

        start_chips = {e.entry_id: e.chips for e in seated}
        for entry in seated:
            entry.chips = stacks[entry.entry_id]
        busted = [e for e in seated if e.chips == 0]
        if busted:
            report.eliminations = self._eliminate(busted, start_chips)

        survivors = self.remaining
        if len(survivors) == 1:
            winner = survivors[0]
            winner.place = 1
            winner.prize = self._prize_for(1)
            report.finished = True
            report.winner_id = winner.entry_id
            report.winner_prize = winner.prize
            self._finish()
        elif not survivors:
            # Cannot happen (someone always wins the last pot), but never leave
            # a tournament running with nobody in it.
            report.finished = True
            self._finish()
        return report

    def _prize_for(self, place: int) -> int:
        return self.payouts[place - 1] if 0 < place <= len(self.payouts) else 0

    def _eliminate(self, busted: list[Entry], start_chips: dict[str, int]) -> list[Elimination]:
        remaining_before = len(self.remaining)  # still includes the busted players
        # Smallest starting stack finishes lowest.
        ordered = sorted(busted, key=lambda e: start_chips[e.entry_id])
        eliminations: list[Elimination] = []
        worst_place = remaining_before
        i = 0
        while i < len(ordered):
            group = [e for e in ordered if start_chips[e.entry_id] == start_chips[ordered[i].entry_id]]
            best_place = worst_place - len(group) + 1
            prizes = split_tied_prizes(self.payouts, best_place, len(group))
            for entry, prize in zip(group, prizes, strict=True):
                entry.status = EntryStatus.BUSTED
                entry.place = best_place
                entry.prize = prize
                eliminations.append(Elimination(entry.entry_id, best_place, prize, tied=len(group) > 1))
            worst_place = best_place - 1
            i += len(group)
        return eliminations

    def _finish(self) -> None:
        self.state = TournamentState.FINISHED
        self.clock.pause()
        self._tables_in_hand.clear()

    # --------------------------------------------------------------------- views

    def set_sitting_out(self, entry_id: str, sitting_out: bool) -> None:
        entry = self.entries.get(entry_id)
        if entry:
            entry.sitting_out = sitting_out

    def standings(self) -> list[Entry]:
        """Players still in by chips, then the eliminated by finishing place."""
        playing = sorted(self.remaining, key=lambda e: -e.chips)
        out = sorted((e for e in self.entries.values() if e.status == EntryStatus.BUSTED), key=lambda e: e.place or 0)
        waiting = [e for e in self.entries.values() if e.status == EntryStatus.REGISTERED]
        return playing + out + waiting

    def total_chips(self) -> int:
        return sum(e.chips for e in self.entries.values())

    def check_invariants(self) -> None:
        """Raise if the tournament's books do not balance."""
        if self.state in (TournamentState.RUNNING, TournamentState.FINISHED):
            expected = self.config.stack * self.entrant_count
            if self.total_chips() != expected:
                raise ChipConservationError(f"{self.total_chips()} chips in play; expected {expected}")
        if self.state == TournamentState.FINISHED:
            paid = sum(e.prize for e in self.entries.values())
            if paid != self.prize_pool:
                raise TournamentError(f"Paid out {paid} of a {self.prize_pool} prize pool")
            if any(e.place is None for e in self.entries.values()):
                raise TournamentError("An entry finished without a place")

    def status_dict(self) -> dict[str, Any]:
        """Snapshot for clients: clock, level, pool, standings."""
        running = self.state == TournamentState.RUNNING
        index = self.level_index if running or self.state == TournamentState.FINISHED else 0
        structure = self.config.structure
        remaining = self.remaining
        return {
            "state": self.state.value,
            "entrants": self.entrant_count,
            "max_entrants": self.config.max_entrants,
            "remaining": len(remaining),
            "prize_pool": self.prize_pool,
            "payouts": list(self.payouts)
            or compute_payouts(
                self.config.buy_in * self.config.max_entrants, self.config.max_entrants, self.config.payout_percentages
            ),
            "payouts_final": bool(self.payouts),
            "average_stack": (self.total_chips() // len(remaining)) if remaining else 0,
            "starting_stack": self.config.stack,
            "level_index": index,
            "level": structure.level(index).to_dict(),
            "next_level": structure.level(index + 1).to_dict(),
            "seconds_to_next_level": round(self.seconds_to_next_level) if running else None,
            "clock_running": self.clock.running,
            "ante_style": self.config.ante_style,
            "hands_played": self.hands_played,
            "standings": [e.to_dict() for e in self.standings()],
        }
