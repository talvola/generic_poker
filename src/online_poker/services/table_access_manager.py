"""Service for managing table access and player sessions."""

from typing import Any

from flask import current_app

from generic_poker.game.game_state import GameState

from ..database import db
from ..models.table_access import TableAccess
from ..models.transaction import Transaction
from ..services.table_manager import TableManager
from ..services.user_manager import UserManager


class TableAccessError(Exception):
    """Exception raised for table access errors."""

    pass


class TableAccessManager:
    """Service class for managing table access and player sessions."""

    @staticmethod
    def get_bot_seats(table_id: str) -> dict[int, dict[str, Any]]:
        """Map seat_number -> {player_id, username, stack} for bots in the live game session.

        Bots live only in memory (no TableAccess rows), so any DB-based view of
        seat availability must be merged with this or a human can be sold a seat
        a bot is already sitting in (GitHub #3).
        """
        try:
            from ..services.game_orchestrator import game_orchestrator
            from ..services.simple_bot import SimpleBot

            session = game_orchestrator.get_session(table_id)
            if not session or not session.game:
                return {}
            layout = session.game.table.layout
            seats: dict[int, dict[str, Any]] = {}
            for pid, player in session.game.table.players.items():
                if not SimpleBot.is_bot_player(pid):
                    continue
                seat = layout.get_player_seat(pid)
                if seat:
                    seats[seat] = {"player_id": pid, "username": player.name, "stack": player.stack}
            return seats
        except Exception as e:
            current_app.logger.debug(f"Could not read bot seats for table {table_id}: {e}")
            return {}

    @staticmethod
    def evict_bot_from_seat(table_id: str, seat_number: int) -> str | None:
        """Make a bot give up its seat so a human can take it.

        Bots are disposable: if a hand is in progress the bot is folded and
        removed when the hand ends (via the session's pending-leave path);
        otherwise it is removed immediately.

        Returns the evicted bot's player id, or None if no bot held the seat.
        """
        info = TableAccessManager.get_bot_seats(table_id).get(seat_number)
        if not info:
            return None
        bot_id = info["player_id"]
        try:
            from generic_poker.game.game_state import GameState

            from ..services.game_orchestrator import game_orchestrator
            from ..services.simple_bot import bot_manager

            session = game_orchestrator.get_session(table_id)
            if not session:
                return None
            # The engine flips to DEALING as soon as enough players are seated, before
            # any hand starts, so only these states mean cards are actually in play.
            hand_in_progress = session.game and session.game.state in (
                GameState.BETTING,
                GameState.DRAWING,
                GameState.SHOWDOWN,
            )
            if hand_in_progress:
                hand_completed, msg = session.mark_player_leaving(bot_id)
            else:
                hand_completed = False
                _, msg = session.remove_player(bot_id, "Seat taken by a human")
            if hand_completed and session.game and session.game.state == GameState.COMPLETE:
                try:
                    if session.game.get_hand_results():
                        from ..services.player_action_manager import player_action_manager

                        player_action_manager._handle_hand_completion(table_id, session)
                except Exception as hc_err:
                    current_app.logger.error(f"Hand completion after bot eviction failed: {hc_err}")
            if bot_id not in session.connected_players:
                bot_manager.remove_bot(bot_id)
            current_app.logger.info(f"Evicted bot {bot_id} from seat {seat_number} at table {table_id}: {msg}")
            return bot_id
        except Exception as e:
            current_app.logger.error(f"Failed to evict bot {bot_id} from seat {seat_number}: {e}")
            return None

    @staticmethod
    def join_table(
        user_id: str,
        table_id: str,
        buy_in_amount: int,
        invite_code: str | None = None,
        password: str | None = None,
        as_spectator: bool = False,
        seat_number: int | None = None,
    ) -> tuple[bool, str, TableAccess | None]:
        """Join a table as player or spectator.

        Args:
            user_id: ID of user joining
            table_id: ID of table to join
            buy_in_amount: Amount to buy in with (ignored for spectators)
            invite_code: Invite code for private tables
            password: Password for password-protected tables
            as_spectator: Whether to join as spectator
            seat_number: Specific seat to occupy (auto-assigned if None)

        Returns:
            Tuple of (success, error_message, access_record)
        """
        try:
            # Get table and user
            table = TableManager.get_table_by_id(table_id)
            if not table:
                return False, "Table not found", None

            # Tournament seats are handed out by the tournament, never bought.
            if table.tournament_id:
                return False, "This is a tournament table. Register for the tournament to play.", None

            # Somebody who left mid-hand is still in the engine, folded, until the
            # hand ends. A new seat bought now would be overwritten and cashed out
            # by that old seat's post-hand cleanup.
            from .game_orchestrator import game_orchestrator

            live_session = game_orchestrator.get_session(table_id)
            if live_session and user_id in live_session.pending_leaves:
                return False, "Your last hand at this table is still finishing. Try again in a moment.", None

            # The same goes for any engine seat with no DB seat behind it (a leave
            # that never reached the game): its chips were already cashed out, so
            # it must be gone before a new seat is bought.
            if not as_spectator and live_session and live_session.game and user_id in live_session.game.table.players:
                holds_seat = (
                    db.session.query(TableAccess)
                    .filter(
                        TableAccess.table_id == table_id,
                        TableAccess.user_id == user_id,
                        TableAccess.is_active == True,
                        TableAccess.is_spectator == False,
                    )
                    .first()
                )
                if not holds_seat:
                    if live_session.game.state not in (GameState.WAITING, GameState.COMPLETE):
                        return False, "Your last hand at this table is still finishing. Try again in a moment.", None
                    live_session.mark_player_present(user_id)
                    live_session.remove_player(user_id, "Stale seat")

            user_manager = UserManager()
            user = user_manager.get_user_by_id(user_id)
            if not user:
                return False, "User not found", None

            # Check if user already has access to this table
            existing_access = (
                db.session.query(TableAccess)
                .filter(TableAccess.table_id == table_id, TableAccess.user_id == user_id, TableAccess.is_active == True)
                .first()
            )

            if existing_access:
                return False, "Already at this table", None

            # Check table access permissions
            can_access, access_error = TableManager.can_access_table(table, user_id, invite_code, password)
            if not can_access:
                return False, access_error, None

            # For spectators, just create access record
            if as_spectator:
                # Check if table allows spectators (public tables only for now)
                if table.is_private:
                    return False, "Private tables don't allow spectators", None

                access_record = TableAccess(
                    table_id=table_id, user_id=user_id, invite_code_used=invite_code, is_spectator=True
                )

                db.session.add(access_record)
                db.session.commit()

                current_app.logger.info(f"User {user_id} joined table {table_id} as spectator")
                return True, "Joined as spectator", access_record

            # For players, check buy-in and table capacity
            if buy_in_amount < table.get_minimum_buyin():
                return False, f"Minimum buy-in is ${table.get_minimum_buyin()}", None

            if buy_in_amount > table.get_maximum_buyin():
                return False, f"Maximum buy-in is ${table.get_maximum_buyin()}", None

            # Check if user has sufficient bankroll
            if user.bankroll < buy_in_amount:
                return False, "Insufficient bankroll", None

            # Check table capacity
            active_players = (
                db.session.query(TableAccess)
                .filter(
                    TableAccess.table_id == table_id, TableAccess.is_active == True, TableAccess.is_spectator == False
                )
                .count()
            )

            if active_players >= table.max_players:
                return False, "Table is full", None

            # Find available seat
            occupied_seats = set()
            for access in (
                db.session.query(TableAccess)
                .filter(
                    TableAccess.table_id == table_id,
                    TableAccess.is_active == True,
                    TableAccess.is_spectator == False,
                    TableAccess.seat_number.isnot(None),
                )
                .all()
            ):
                occupied_seats.add(access.seat_number)

            # Seats held by in-memory bots (they yield to humans, see below)
            bot_seats = TableAccessManager.get_bot_seats(table_id)

            # Use requested seat if specified and available
            if seat_number is not None:
                # Validate seat number is in valid range
                if seat_number < 1 or seat_number > table.max_players:
                    return False, f"Invalid seat number. Must be between 1 and {table.max_players}", None
                # Check if requested seat is available
                if seat_number in occupied_seats:
                    return False, f"Seat {seat_number} is already occupied", None
                # Use the requested seat
                final_seat = seat_number
            else:
                # Auto-assign: prefer a seat nobody (human or bot) is in, and only
                # displace a bot when every free seat is bot-held.
                final_seat = None
                for seat in range(1, table.max_players + 1):
                    if seat not in occupied_seats and seat not in bot_seats:
                        final_seat = seat
                        break
                if final_seat is None:
                    for seat in range(1, table.max_players + 1):
                        if seat not in occupied_seats:
                            final_seat = seat
                            break

                if final_seat is None:
                    return False, "No available seats", None

            seat_number = final_seat

            # Deduct buy-in from user bankroll
            if not user.update_bankroll(-buy_in_amount):
                return False, "Failed to deduct buy-in", None

            # Create access record
            access_record = TableAccess(
                table_id=table_id,
                user_id=user_id,
                invite_code_used=invite_code,
                is_spectator=False,
                seat_number=seat_number,
                buy_in_amount=buy_in_amount,
            )

            db.session.add(access_record)

            # Record the buy-in for the audit trail
            db.session.add(
                Transaction(
                    user_id=user_id,
                    amount=-buy_in_amount,
                    transaction_type=Transaction.TYPE_BUYIN,
                    description=f"Buy-in at table '{table.name}'",
                    table_id=table_id,
                )
            )

            # Update table activity
            table.update_activity()

            db.session.commit()

            # The seat is now the human's in the DB; make the bot (if any) give it up
            # in the live game so the two never share a seat.
            if seat_number in bot_seats:
                TableAccessManager.evict_bot_from_seat(table_id, seat_number)

            current_app.logger.info(f"User {user_id} joined table {table_id} with ${buy_in_amount} buy-in")
            return True, "Successfully joined table", access_record

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to join table: {e}")
            return False, "Failed to join table", None

    @staticmethod
    def rebuy(user_id: str, table_id: str, amount: int) -> tuple[bool, str, int]:
        """Add chips from the bankroll to a seated player's stack between hands.

        Used after busting (GitHub #10). The resulting stack may not exceed the
        table maximum, and the top-up is refused while the player has cards in a
        live hand. Returns (success, message, new_stack).
        """
        try:
            table = TableManager.get_table_by_id(table_id)
            if not table:
                return False, "Table not found", 0
            if table.tournament_id:
                return False, "You cannot add chips in a tournament", 0
            access = TableAccessManager.get_user_access(user_id, table_id)
            if not access or access.is_spectator or access.seat_number is None:
                return False, "You are not seated at this table", 0
            user = UserManager().get_user_by_id(user_id)
            if not user:
                return False, "User not found", 0
            if not isinstance(amount, int) or amount <= 0:
                return False, "Rebuy amount must be a positive number", 0
            new_stack = access.current_stack + amount
            if new_stack > table.get_maximum_buyin():
                return False, f"Stack cannot exceed the table maximum of ${table.get_maximum_buyin()}", 0
            if new_stack < table.get_minimum_buyin():
                return False, f"Stack must be at least the table minimum of ${table.get_minimum_buyin()}", 0
            if user.bankroll < amount:
                return False, f"Insufficient bankroll. You have ${user.bankroll}", 0

            from generic_poker.game.game_state import GameState

            from ..services.game_orchestrator import game_orchestrator

            session = game_orchestrator.get_session(table_id)
            engine_player = session.game.table.players.get(user_id) if session and session.game else None
            if engine_player is not None:
                in_live_hand = session.game.state in (GameState.BETTING, GameState.DRAWING, GameState.SHOWDOWN)
                if in_live_hand and engine_player.is_active and engine_player.stack > 0:
                    return False, "Wait until the hand is over to add chips", 0

            if not user.update_bankroll(-amount):
                return False, "Failed to deduct rebuy", 0
            access.current_stack = new_stack
            db.session.add(
                Transaction(
                    user_id=user_id,
                    amount=-amount,
                    transaction_type=Transaction.TYPE_BUYIN,
                    description=f"Rebuy at table '{table.name}'",
                    table_id=table_id,
                )
            )
            db.session.commit()

            if engine_player is not None:
                engine_player.stack += amount
                # A player who busted out is dealt back in next hand
                engine_player.is_active = True

            current_app.logger.info(f"User {user_id} rebought ${amount} at table {table_id} (stack {new_stack})")
            return True, "Chips added", new_stack
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to rebuy: {e}")
            return False, "Failed to add chips", 0

    @staticmethod
    def leave_table(user_id: str, table_id: str) -> tuple[bool, str]:
        """Leave a table and cash out chips.

        Args:
            user_id: ID of user leaving
            table_id: ID of table to leave

        Returns:
            Tuple of (success, error_message)
        """
        try:
            # Get active access record
            access_record = (
                db.session.query(TableAccess)
                .filter(TableAccess.table_id == table_id, TableAccess.user_id == user_id, TableAccess.is_active == True)
                .first()
            )

            if not access_record:
                return False, "Not at this table"

            # A seat in a running tournament is never given up: leaving means
            # sitting out (blinded off, seat and chips kept). This is the shared
            # service every leave route ends in, so none of them can bypass it.
            from .tournament_manager import tournament_manager

            if tournament_manager.is_running_at(table_id):
                tournament_manager.set_sitting_out(table_id, user_id, True)
                return True, "You are sitting out; your seat stays in the tournament"

            # Get user for bankroll update
            user_manager = UserManager()
            user = user_manager.get_user_by_id(user_id)
            if not user:
                return False, "User not found"

            table = TableManager.get_table_by_id(table_id)

            # The DB stack is only synced when a hand ends. Mid-hand the engine
            # holds the truth (stack net of what is already in the pot), so cash
            # out that, never the pre-hand figure.
            if not access_record.is_spectator and not (table and table.tournament_id):
                from .game_orchestrator import game_orchestrator

                live_session = game_orchestrator.get_session(table_id)
                seated = live_session.game.table.players.get(user_id) if live_session and live_session.game else None
                if seated is not None:
                    access_record.current_stack = seated.stack

            # Cash out chips if player (not spectator)
            if not access_record.is_spectator and access_record.current_stack:
                user.update_bankroll(access_record.current_stack)
                table_name = table.name if table else table_id
                db.session.add(
                    Transaction(
                        user_id=user_id,
                        amount=access_record.current_stack,
                        transaction_type=Transaction.TYPE_CASHOUT,
                        description=f"Cash out from table '{table_name}'",
                        table_id=table_id,
                    )
                )
                current_app.logger.info(f"User {user_id} cashed out ${access_record.current_stack}")

            # Mark as inactive
            access_record.leave_table()

            # Update table activity
            if table:
                table.update_activity()

            db.session.commit()

            current_app.logger.info(f"User {user_id} left table {table_id}")
            return True, "Successfully left table"

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to leave table: {e}")
            return False, "Failed to leave table"

    @staticmethod
    def get_table_players(table_id: str) -> list[dict[str, Any]]:
        """Get list of active players at a table.

        Args:
            table_id: ID of table to get players for

        Returns:
            List of player information dictionaries
        """
        try:
            access_records = (
                db.session.query(TableAccess)
                .filter(TableAccess.table_id == table_id, TableAccess.is_active == True)
                .order_by(TableAccess.seat_number.asc())
                .all()
            )

            players = []
            for access in access_records:
                user_manager = UserManager()
                user = user_manager.get_user_by_id(access.user_id)
                if user:
                    player_info = {
                        "user_id": access.user_id,
                        "username": user.username,
                        "seat_number": access.seat_number,
                        "is_spectator": access.is_spectator,
                        "buy_in_amount": access.buy_in_amount,
                        "current_stack": access.current_stack,
                        "joined_at": access.access_granted_at.isoformat(),
                        "last_activity": access.last_activity.isoformat(),
                    }
                    players.append(player_info)

            return players

        except Exception as e:
            current_app.logger.error(f"Failed to get table players: {e}")
            return []

    @staticmethod
    def update_player_stack(user_id: str, table_id: str, new_stack: int) -> bool:
        """Update a player's chip stack.

        Args:
            user_id: ID of user to update
            table_id: ID of table
            new_stack: New chip stack amount

        Returns:
            True if successful, False otherwise
        """
        try:
            access_record = (
                db.session.query(TableAccess)
                .filter(
                    TableAccess.table_id == table_id,
                    TableAccess.user_id == user_id,
                    TableAccess.is_active == True,
                    TableAccess.is_spectator == False,
                )
                .first()
            )

            if not access_record:
                return False

            # Tournament chips are not money: the seat record's stack stays 0 so
            # that no cash-out path (leave, kick, cleanup) can ever pay them out.
            if access_record.table and access_record.table.tournament_id:
                return True

            access_record.update_stack(new_stack)
            db.session.commit()
            return True

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to update player stack: {e}")
            return False

    @staticmethod
    def set_player_ready(user_id: str, table_id: str, ready: bool = True) -> tuple[bool, str]:
        """Set a player's ready status.

        Args:
            user_id: ID of user to update
            table_id: ID of table
            ready: Ready status to set

        Returns:
            Tuple of (success, message)
        """
        try:
            access_record = (
                db.session.query(TableAccess)
                .filter(
                    TableAccess.table_id == table_id,
                    TableAccess.user_id == user_id,
                    TableAccess.is_active == True,
                    TableAccess.is_spectator == False,
                )
                .first()
            )

            if not access_record:
                return False, "Not at this table"

            access_record.set_ready(ready)
            db.session.commit()

            current_app.logger.info(f"User {user_id} set ready={ready} at table {table_id}")
            return True, "Ready status updated"

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to set player ready: {e}")
            return False, "Failed to update ready status"

    @staticmethod
    def get_user_access(user_id: str, table_id: str) -> TableAccess | None:
        """Get a user's table access record.

        Args:
            user_id: ID of user
            table_id: ID of table

        Returns:
            TableAccess record if found, None otherwise
        """
        try:
            return (
                db.session.query(TableAccess)
                .filter(
                    TableAccess.table_id == table_id,
                    TableAccess.user_id == user_id,
                    TableAccess.is_active == True,
                    TableAccess.is_spectator == False,
                )
                .first()
            )
        except Exception as e:
            current_app.logger.error(f"Failed to get user access: {e}")
            return None

    @staticmethod
    def get_ready_status(table_id: str) -> dict[str, Any]:
        """Get ready status of all players at a table.

        Includes both human players (from TableAccess) and bot players
        (from GameSession). Bots are always counted as ready.

        Args:
            table_id: ID of table

        Returns:
            Dictionary with player ready statuses and whether all are ready
        """
        try:
            access_records = (
                db.session.query(TableAccess)
                .filter(
                    TableAccess.table_id == table_id, TableAccess.is_active == True, TableAccess.is_spectator == False
                )
                .all()
            )

            players = []
            all_ready = True  # Will be set to False if any player isn't ready

            # Add human players from DB
            human_ids = set()
            for access in access_records:
                user_manager = UserManager()
                user = user_manager.get_user_by_id(access.user_id)
                player_info = {
                    "user_id": access.user_id,
                    "username": user.username if user else "Unknown",
                    "seat_number": access.seat_number,
                    "is_ready": access.is_ready,
                }
                players.append(player_info)
                human_ids.add(access.user_id)

                if not access.is_ready:
                    all_ready = False

            # Add bot players from game session (bots are always ready)
            try:
                from ..services.game_orchestrator import game_orchestrator
                from ..services.simple_bot import SimpleBot

                session = game_orchestrator.get_session(table_id)
                if session and session.game:
                    for pid, player in session.game.table.players.items():
                        if SimpleBot.is_bot_player(pid) and pid not in human_ids:
                            seat_num = session.game.table.layout.get_player_seat(pid)
                            players.append(
                                {
                                    "user_id": pid,
                                    "username": player.name,
                                    "seat_number": seat_num,
                                    "is_ready": True,
                                }
                            )
            except Exception as bot_err:
                current_app.logger.debug(f"Could not check bot players: {bot_err}")

            # Need at least 2 total players
            if len(players) < 2:
                all_ready = False

            return {
                "players": players,
                "player_count": len(players),
                "all_ready": all_ready,
                "ready_count": sum(1 for p in players if p["is_ready"]),
                "min_players": 2,
            }

        except Exception as e:
            current_app.logger.error(f"Failed to get ready status: {e}")
            return {"players": [], "player_count": 0, "all_ready": False, "ready_count": 0, "min_players": 2}

    @staticmethod
    def reset_all_ready(table_id: str) -> bool:
        """Reset all players' ready status at a table (e.g., after hand starts).

        Args:
            table_id: ID of table

        Returns:
            True if successful
        """
        try:
            access_records = (
                db.session.query(TableAccess)
                .filter(
                    TableAccess.table_id == table_id, TableAccess.is_active == True, TableAccess.is_spectator == False
                )
                .all()
            )

            for access in access_records:
                access.is_ready = False

            db.session.commit()
            return True

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to reset ready status: {e}")
            return False

    @staticmethod
    def _cleanup_table_access(table_id: str) -> int:
        """Clean up all access records for a specific table.

        Args:
            table_id: ID of table to clean up

        Returns:
            Number of access records cleaned up
        """
        try:
            # Get all access records for this table
            access_records = db.session.query(TableAccess).filter(TableAccess.table_id == table_id).all()

            cleaned_count = 0
            for record in access_records:
                # Cash out seated players. A row that already left was paid when it
                # left, so paying it again here would duplicate the chips.
                if record.is_active and not record.is_spectator and record.current_stack:
                    user_manager = UserManager()
                    user = user_manager.get_user_by_id(record.user_id)
                    if user:
                        user.update_bankroll(record.current_stack)
                        db.session.add(
                            Transaction(
                                user_id=record.user_id,
                                amount=record.current_stack,
                                transaction_type=Transaction.TYPE_CASHOUT,
                                description="Cash out from closed table",
                            )
                        )
                        current_app.logger.info(f"Cashed out ${record.current_stack} for user {record.user_id}")

                # Delete the access record completely to avoid foreign key issues
                db.session.delete(record)
                cleaned_count += 1

            if cleaned_count > 0:
                db.session.flush()  # Flush to ensure access records are deleted before table
                current_app.logger.info(f"Cleaned up {cleaned_count} access records for table {table_id}")

            return cleaned_count

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to cleanup table access for {table_id}: {e}")
            # Callers delete the table's rows next; never let that happen to
            # seats that were not cashed out.
            raise

    @staticmethod
    def cleanup_inactive_access(timeout_minutes: int = 30) -> int:
        """Clean up inactive table access records.

        Args:
            timeout_minutes: Minutes of inactivity before cleanup

        Returns:
            Number of records cleaned up
        """
        try:
            inactive_records = db.session.query(TableAccess).filter(TableAccess.is_active == True).all()

            from .tournament_manager import tournament_manager

            cleaned_count = 0
            for record in inactive_records:
                # Tournament seats are kept for the whole tournament, idle or not.
                if tournament_manager.is_running_at(record.table_id):
                    continue
                if record.is_inactive(timeout_minutes):
                    # Cash out player if they have chips
                    if not record.is_spectator and record.current_stack:
                        user_manager = UserManager()
                        user = user_manager.get_user_by_id(record.user_id)
                        if user:
                            user.update_bankroll(record.current_stack)

                    record.leave_table()
                    cleaned_count += 1
                    current_app.logger.info(f"Cleaned up inactive access for user {record.user_id}")

            if cleaned_count > 0:
                db.session.commit()

            return cleaned_count

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to cleanup inactive access: {e}")
            return 0
