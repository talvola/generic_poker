"""Tournament models.

A tournament's chips are not bankroll: only the buy-in (on registration) and
the prize (on elimination) touch ``User.bankroll``. ``TournamentEntry.chips``
is the persisted record of a player's stack; the live value is held by the
in-memory tournament director while the event runs.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..database import db


class Tournament(db.Model):
    """One tournament (currently: a single-table sit-and-go)."""

    __tablename__ = "tournaments"

    STATE_REGISTERING = "registering"
    STATE_RUNNING = "running"
    STATE_FINISHED = "finished"
    STATE_CANCELLED = "cancelled"

    FORMAT_SIT_AND_GO = "sit_and_go"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    format: Mapped[str] = mapped_column(String(20), nullable=False, default=FORMAT_SIT_AND_GO)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default=STATE_REGISTERING, index=True)

    # The game
    variant: Mapped[str] = mapped_column(String(50), nullable=False)
    betting_structure: Mapped[str] = mapped_column(String(20), nullable=False)  # "Limit" / "No Limit" / "Pot Limit"
    seats_per_table: Mapped[int] = mapped_column(Integer, nullable=False)
    max_entrants: Mapped[int] = mapped_column(Integer, nullable=False)

    # Money (bankroll dollars) and chips (tournament chips)
    buy_in: Mapped[int] = mapped_column(Integer, nullable=False)
    fee: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    starting_stack: Mapped[int] = mapped_column(Integer, nullable=False)

    # Blind structure
    structure: Mapped[str] = mapped_column(String(50), nullable=False)
    level_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)  # null = the structure's own
    ante_style: Mapped[str] = mapped_column(String(20), nullable=False, default="big_blind")

    allow_bots: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # Clock position, saved after every hand so a restart can resume
    clock_elapsed: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    hands_played: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    creator_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)

    entries: Mapped[list["TournamentEntry"]] = relationship(
        "TournamentEntry", back_populates="tournament", cascade="all, delete-orphan"
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "format": self.format,
            "state": self.state,
            "variant": self.variant,
            "betting_structure": self.betting_structure,
            "seats_per_table": self.seats_per_table,
            "max_entrants": self.max_entrants,
            "buy_in": self.buy_in,
            "fee": self.fee,
            "starting_stack": self.starting_stack,
            "structure": self.structure,
            "level_seconds": self.level_seconds,
            "ante_style": self.ante_style,
            "allow_bots": self.allow_bots,
            "creator_id": self.creator_id,
            "created_at": self.created_at.isoformat() + "Z" if self.created_at else None,
            "started_at": self.started_at.isoformat() + "Z" if self.started_at else None,
            "finished_at": self.finished_at.isoformat() + "Z" if self.finished_at else None,
        }

    def __repr__(self) -> str:
        return f"<Tournament {self.name!r} {self.state}>"


class TournamentEntry(db.Model):
    """One entrant. Bots are entries too (house-funded); they have no user."""

    __tablename__ = "tournament_entries"

    STATUS_REGISTERED = "registered"
    STATUS_PLAYING = "playing"
    STATUS_BUSTED = "busted"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tournament_id: Mapped[str] = mapped_column(String(36), ForeignKey("tournaments.id"), nullable=False, index=True)

    # The id the engine knows the player by: the user id, or a bot id.
    player_id: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("users.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    is_bot: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default=STATUS_REGISTERED)
    chips: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    seat: Mapped[int | None] = mapped_column(Integer, nullable=True)
    place: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prize: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    registered_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)

    tournament: Mapped["Tournament"] = relationship("Tournament", back_populates="entries")

    def __repr__(self) -> str:
        return f"<TournamentEntry {self.name!r} {self.status} chips={self.chips}>"
