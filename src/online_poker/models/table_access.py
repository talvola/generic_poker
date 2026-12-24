"""Table access control model for managing player permissions."""

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..database import db


class TableAccess(db.Model):
    """Model for tracking table access permissions and player sessions."""

    __tablename__ = "table_access"

    # Primary key
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))

    # Foreign keys
    table_id: Mapped[str] = mapped_column(String(36), ForeignKey("poker_tables.id"), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), nullable=False)

    # Access information
    access_granted_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    invite_code_used: Mapped[str | None] = mapped_column(String(20))
    is_spectator: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Session tracking
    last_activity: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    # Player state at table
    seat_number: Mapped[int | None] = mapped_column()  # None for spectators
    buy_in_amount: Mapped[int | None] = mapped_column()  # Chips bought in with
    current_stack: Mapped[int | None] = mapped_column()  # Current chip count
    is_ready: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)  # Ready to start hand

    # Relationships
    table: Mapped["PokerTable"] = relationship("PokerTable", back_populates="access_records")
    user: Mapped["User"] = relationship("User", back_populates="table_access")

    def __init__(
        self,
        table_id: str,
        user_id: str,
        invite_code_used: str | None = None,
        is_spectator: bool = False,
        seat_number: int | None = None,
        buy_in_amount: int | None = None,
    ):
        """Initialize table access record."""
        self.table_id = table_id
        self.user_id = user_id
        self.invite_code_used = invite_code_used
        self.is_spectator = is_spectator
        self.seat_number = seat_number
        self.buy_in_amount = buy_in_amount
        self.current_stack = buy_in_amount

    def update_activity(self) -> None:
        """Update last activity timestamp."""
        self.last_activity = datetime.utcnow()

    def is_inactive(self, timeout_minutes: int = 30) -> bool:
        """Check if access record has been inactive for specified minutes."""
        timeout = timedelta(minutes=timeout_minutes)
        return datetime.utcnow() - self.last_activity > timeout

    def leave_table(self) -> None:
        """Mark player as having left the table."""
        self.is_active = False
        self.seat_number = None
        self.is_ready = False
        # Callers cash the stack out before this; zero it so nothing pays it twice.
        self.current_stack = 0

    def set_ready(self, ready: bool = True) -> None:
        """Set player's ready status."""
        self.is_ready = ready
        self.update_activity()

    def update_stack(self, new_stack: int) -> None:
        """Update player's current chip stack."""
        self.current_stack = new_stack
        self.update_activity()

    def to_dict(self) -> dict[str, Any]:
        """Convert access record to dictionary representation."""
        return {
            "id": self.id,
            "table_id": self.table_id,
            "user_id": self.user_id,
            "access_granted_at": self.access_granted_at.isoformat(),
            "is_spectator": self.is_spectator,
            "last_activity": self.last_activity.isoformat(),
            "is_active": self.is_active,
            "seat_number": self.seat_number,
            "buy_in_amount": self.buy_in_amount,
            "current_stack": self.current_stack,
            "is_ready": self.is_ready,
        }

    def __repr__(self) -> str:
        return f"<TableAccess {self.user_id} at table {self.table_id}>"
