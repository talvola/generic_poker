"""Blind structures: levels, the tournament clock, and level → engine stakes.

A structure is data (``data/tournament_structures/*.json``). Each level names
the no-limit blinds and big-blind ante; the limit and stud stakes for the same
level are derived by convention unless the level spells them out, so a single
structure works for any variant and any betting structure:

    limit games:  small bet = 2 x big blind, big bet = 4 x big blind
    stud games:   ante = bring-in = small bet / 4
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from generic_poker.config.loader import BettingStructure, GameRules

STRUCTURE_DIR = Path(__file__).resolve().parents[3] / "data" / "tournament_structures"

# Stacks are tournament chips, not buy-ins: the engine's buy-in range must not
# reject a short or a huge stack when a table is rebuilt between hands.
ENGINE_MIN_STACK = 1
ENGINE_MAX_STACK = 10**12


def _nice_round(value: float) -> int:
    """Round to a chip-friendly amount (5s, then 25s, then 100s)."""
    if value <= 0:
        return 0
    step = 5 if value < 100 else 25 if value < 1000 else 100
    if value < 5:
        return max(1, round(value))
    return max(step, int(round(value / step)) * step)


@dataclass(frozen=True)
class Level:
    """One blind level. Amounts are tournament chips."""

    number: int
    small_blind: int
    big_blind: int
    ante: int = 0  # big-blind ante: the amount ONE player posts for the table
    duration_seconds: int = 600
    # Optional explicit values; derived from the blinds when None.
    traditional_ante: int | None = None  # per-player ante in a blinds game
    small_bet: int | None = None
    big_bet: int | None = None
    stud_ante: int | None = None
    bring_in: int | None = None

    @property
    def limit_small_bet(self) -> int:
        return self.small_bet if self.small_bet is not None else self.big_blind * 2

    @property
    def limit_big_bet(self) -> int:
        return self.big_bet if self.big_bet is not None else self.limit_small_bet * 2

    def blinds_ante(self, ante_style: str) -> int:
        """Ante for a blinds game in the given style (see Game.ante_style)."""
        if ante_style == "traditional":
            if self.traditional_ante is not None:
                return self.traditional_ante
            return _nice_round(self.ante / 8) if self.ante else 0
        return self.ante

    def to_dict(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "small_blind": self.small_blind,
            "big_blind": self.big_blind,
            "ante": self.ante,
            "duration_seconds": self.duration_seconds,
            "small_bet": self.limit_small_bet,
            "big_bet": self.limit_big_bet,
        }


@dataclass
class BlindStructure:
    """An ordered list of levels plus the starting stack they were built for."""

    name: str
    display_name: str
    starting_stack: int
    levels: list[Level]
    description: str = ""

    def __post_init__(self) -> None:
        if not self.levels:
            raise ValueError("A blind structure needs at least one level")
        if self.starting_stack <= 0:
            raise ValueError("Starting stack must be positive")

    def level(self, index: int) -> Level:
        """Level at a 0-based index. Past the last defined level the blinds
        keep doubling, so a tournament can never stall on a final level."""
        if index < len(self.levels):
            return self.levels[max(0, index)]
        last = self.levels[-1]
        factor = 2 ** (index - len(self.levels) + 1)
        return Level(
            number=index + 1,
            small_blind=last.small_blind * factor,
            big_blind=last.big_blind * factor,
            ante=last.ante * factor,
            duration_seconds=last.duration_seconds,
        )

    def with_level_seconds(self, seconds: int) -> BlindStructure:
        """Copy of this structure with every level the given length."""
        levels = [Level(**{**lv.__dict__, "duration_seconds": seconds}) for lv in self.levels]
        return BlindStructure(self.name, self.display_name, self.starting_stack, levels, self.description)

    def to_dict(self, max_levels: int | None = None) -> dict[str, Any]:
        levels = self.levels if max_levels is None else self.levels[:max_levels]
        return {
            "name": self.name,
            "display_name": self.display_name,
            "description": self.description,
            "starting_stack": self.starting_stack,
            "levels": [lv.to_dict() for lv in levels],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], name: str | None = None) -> BlindStructure:
        default_seconds = int(data.get("levelSeconds", 600))
        levels = []
        for i, raw in enumerate(data["levels"]):
            limit = raw.get("limit") or [None, None]
            stud = raw.get("stud") or [None, None]
            level = Level(
                number=i + 1,
                small_blind=int(raw["blinds"][0]),
                big_blind=int(raw["blinds"][1]),
                ante=int(raw.get("ante", 0)),
                duration_seconds=int(raw.get("seconds", default_seconds)),
                traditional_ante=raw.get("traditionalAnte"),
                small_bet=limit[0],
                big_bet=limit[1],
                stud_ante=stud[0],
                bring_in=stud[1],
            )
            if level.small_blind <= 0 or level.big_blind < level.small_blind:
                raise ValueError(f"Level {level.number}: invalid blinds {raw['blinds']}")
            if level.duration_seconds <= 0:
                raise ValueError(f"Level {level.number}: duration must be positive")
            levels.append(level)
        stem = name or data.get("name") or "custom"
        return cls(
            name=stem,
            display_name=data.get("displayName", stem.replace("_", " ").title()),
            starting_stack=int(data["startingStack"]),
            levels=levels,
            description=data.get("description", ""),
        )

    @classmethod
    def load(cls, name: str) -> BlindStructure:
        """Load ``data/tournament_structures/<name>.json``."""
        if not name or not name.replace("_", "").isalnum():
            raise ValueError(f"Invalid structure name: {name!r}")
        path = STRUCTURE_DIR / f"{name}.json"
        if not path.is_file():
            raise ValueError(f"Unknown blind structure: {name!r}")
        with open(path) as f:
            return cls.from_dict(json.load(f), name=name)

    @classmethod
    def available(cls) -> list[BlindStructure]:
        """Every structure on disk (a new file appears with no code change)."""
        return [cls.load(p.stem) for p in sorted(STRUCTURE_DIR.glob("*.json"))]


def rotation_index(level: Level, games: int) -> int:
    """Which game of a mixed rotation (HORSE, 8-Game, ...) a level plays.

    A mixed tournament changes game with the level, the way live mixed events
    do: level 1 plays the first game, level 2 the second, and round again."""
    return (level.number - 1) % games if games > 0 else 0


def game_kwargs(
    rules: GameRules, betting_structure: BettingStructure, level: Level, ante_style: str = "big_blind"
) -> dict[str, Any]:
    """Engine ``Game`` keyword arguments for one variant at one blind level."""
    style = rules.forced_bets.style if rules.forced_bets else "blinds"
    kwargs: dict[str, Any] = {
        "rules": rules,
        "structure": betting_structure,
        "min_buyin": ENGINE_MIN_STACK,
        "max_buyin": ENGINE_MAX_STACK,
        "auto_progress": False,
        "ante_style": ante_style,
    }
    is_limit = betting_structure == BettingStructure.LIMIT
    # The minimum bet: the limit small bet, or the big blind in NL/PL.
    min_bet = level.limit_small_bet if is_limit else level.big_blind

    if is_limit:
        kwargs["small_bet"] = level.limit_small_bet
        kwargs["big_bet"] = level.limit_big_bet
    else:
        kwargs["small_blind"] = level.small_blind
        kwargs["big_blind"] = level.big_blind

    if style == "bring-in":
        default_stud_ante = max(1, min_bet // 4)
        kwargs["ante"] = level.stud_ante if level.stud_ante is not None else default_stud_ante
        kwargs["bring_in"] = level.bring_in if level.bring_in is not None else max(1, min_bet // 4)
    elif style in ("antes_only", "bomb"):
        # No blinds to drive the action: everyone antes one big blind.
        kwargs["ante"] = level.big_blind
    elif is_limit:
        kwargs["ante"] = 0  # limit flop/draw games play without an ante
    else:
        kwargs["ante"] = level.blinds_ante(ante_style)
    return kwargs


@dataclass
class TournamentClock:
    """Pausable tournament clock. Time comes from an injectable function so
    tests and the simulator can drive levels deterministically."""

    time_fn: Callable[[], float] = time.monotonic
    _elapsed: float = 0.0
    _running_since: float | None = field(default=None, repr=False)

    @property
    def running(self) -> bool:
        return self._running_since is not None

    def start(self) -> None:
        if self._running_since is None:
            self._running_since = self.time_fn()

    def pause(self) -> None:
        if self._running_since is not None:
            self._elapsed += self.time_fn() - self._running_since
            self._running_since = None

    def elapsed(self) -> float:
        """Seconds of tournament time played (excludes paused time)."""
        if self._running_since is None:
            return self._elapsed
        return self._elapsed + (self.time_fn() - self._running_since)

    def set_elapsed(self, seconds: float) -> None:
        """Restore a persisted clock position (stays paused/running as it was)."""
        self._elapsed = max(0.0, float(seconds))
        if self._running_since is not None:
            self._running_since = self.time_fn()

    def position(self, structure: BlindStructure) -> tuple[int, float]:
        """(0-based level index, seconds left in that level) for the elapsed time."""
        remaining = self.elapsed()
        index = 0
        while True:
            duration = structure.level(index).duration_seconds
            if remaining < duration:
                return index, duration - remaining
            remaining -= duration
            index += 1
