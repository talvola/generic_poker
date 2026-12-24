"""WebSocket manager for real-time communication."""

import logging
import uuid
from datetime import datetime
from typing import Any

from flask import current_app
from flask_login import current_user
from flask_socketio import SocketIO, disconnect, emit, join_room, leave_room

from ..database import db
from ..services.game_state_manager import GameStateManager
from ..services.player_session_manager import PlayerSessionManager

logger = logging.getLogger(__name__)


class GameEvent:
    """Event types for real-time communication."""

    PLAYER_JOINED = "player_joined"
    PLAYER_LEFT = "player_left"
    GAME_STATE_UPDATE = "game_state_update"
    PLAYER_ACTION = "player_action"
    HAND_COMPLETE = "hand_complete"
    CHAT_MESSAGE = "chat_message"
    PLAYER_DISCONNECTED = "player_disconnected"
    PLAYER_RECONNECTED = "player_reconnected"
    TABLE_UPDATE = "table_update"
    ERROR = "error"
    NOTIFICATION = "notification"
    READY_STATUS_UPDATE = "ready_status_update"
    HAND_STARTING = "hand_starting"
    PLAYER_LEAVING = "player_leaving"


class WebSocketManager:
    """Manager for WebSocket connections and real-time communication."""

    def __init__(self, socketio: SocketIO):
        """Initialize the WebSocket manager.

        Args:
            socketio: Flask-SocketIO instance
        """
        self.socketio = socketio
        self.user_sessions: dict[str, str] = {}  # user_id -> session_id
        self.session_users: dict[str, str] = {}  # session_id -> user_id
        self.table_rooms: dict[str, set[str]] = {}  # table_id -> set of session_ids
        self.user_tables: dict[str, str] = {}  # user_id -> table_id
        # Stud street chat announcements (BACKLOG 8.4): announce each new
        # betting street's up-cards once. Keyed table_id -> (hands_played, step).
        self._last_stud_announce: dict[str, tuple] = {}

        # Register event handlers
        self._register_handlers()

        logger.info("WebSocket manager initialized")

    def _register_handlers(self):
        """Register WebSocket event handlers."""

        @self.socketio.on("connect")
        def handle_connect(auth=None):
            """Handle client connection."""
            try:
                from flask import request

                session_id = request.sid

                # Allow unauthenticated connections for lobby browsing
                if current_user.is_authenticated:
                    user_id = current_user.id

                    # Store session mapping
                    self.user_sessions[user_id] = session_id
                    self.session_users[session_id] = user_id

                    logger.info(f"User {current_user.username} ({user_id}) connected with session {session_id}")

                    # Send connection confirmation
                    emit(
                        "connected",
                        {
                            "user_id": user_id,
                            "username": current_user.username,
                            "timestamp": datetime.utcnow().isoformat() + "Z",
                        },
                    )
                else:
                    # Guest user (not authenticated)
                    logger.info(f"Guest user connected with session {session_id}")

                    emit(
                        "connected",
                        {"user_id": None, "username": "Guest", "timestamp": datetime.utcnow().isoformat() + "Z"},
                    )

                return True

            except Exception as e:
                logger.error(f"Connection error: {e}")
                disconnect()
                return False

        @self.socketio.on("disconnect")
        def handle_disconnect():
            """Handle client disconnection."""
            try:
                from flask import request

                session_id = request.sid
                user_id = self.session_users.get(session_id)

                if user_id:
                    # Handle table disconnection
                    table_id = self.user_tables.get(user_id)
                    if table_id:
                        self.handle_table_disconnect(user_id, table_id)

                    # Clean up session mappings
                    self.user_sessions.pop(user_id, None)
                    self.session_users.pop(session_id, None)
                    self.user_tables.pop(user_id, None)

                    logger.info(f"User {user_id} disconnected")

            except Exception as e:
                logger.error(f"Disconnect error: {e}")

        @self.socketio.on("connect_to_table_room")
        def handle_connect_to_table_room(data):
            """Handle connecting to a table's socket room (for players already seated)."""
            try:
                table_id = data.get("table_id")
                if not table_id:
                    emit("error", {"message": "Table ID required"})
                    return

                user_id = current_user.id
                success = self.join_table_room(user_id, table_id)

                if success:
                    from ..services.tournament_manager import tournament_manager

                    # Back at a tournament table: deal them in again.
                    tournament_manager.set_sitting_out(table_id, user_id, False)

                    # Back at a cash table after a dropped socket: stop the
                    # disconnect timers and lift the pause their absence caused.
                    from ..services.game_orchestrator import game_orchestrator

                    game_session = game_orchestrator.get_session(table_id)
                    if game_session and user_id in game_session.disconnected_players:
                        from ..services.table_access_manager import TableAccessManager

                        # Only somebody who still holds the seat in the DB comes back.
                        seat = TableAccessManager.get_user_access(user_id, table_id)
                        if seat and seat.is_active and not seat.is_spectator:
                            self.handle_table_reconnect(user_id, table_id)
                            if game_session.mark_player_present(user_id) or not game_session.is_paused:
                                self.broadcast_game_state_update(table_id)

                    # Send current game state
                    game_state = GameStateManager.generate_game_state_view(table_id, user_id)
                    if game_state:
                        emit("game_state_update", game_state.to_dict())

                    emit("table_joined", {"table_id": table_id, "timestamp": datetime.utcnow().isoformat() + "Z"})
                else:
                    emit("error", {"message": "Failed to join table room"})

            except Exception as e:
                logger.error(f"Join table error: {e}")
                emit("error", {"message": "Failed to join table"})

        @self.socketio.on("tournament_sit_out")
        def handle_tournament_sit_out(data):
            """A tournament player steps away from, or returns to, their seat."""
            try:
                from ..services.tournament_manager import tournament_manager

                table_id = (data or {}).get("table_id")
                sitting_out = bool((data or {}).get("sitting_out"))
                if table_id and tournament_manager.set_sitting_out(table_id, current_user.id, sitting_out):
                    self.broadcast_game_state_update(table_id)
            except Exception as e:
                logger.error(f"Tournament sit-out error: {e}")

        @self.socketio.on("leave_table")
        def handle_leave_table(data):
            """Handle leaving a table room."""
            try:
                table_id = data.get("table_id")
                if not table_id:
                    emit("error", {"message": "Table ID required"})
                    return

                self.perform_leave(current_user.id, current_user.username, table_id)
                emit("left_table", {"table_id": table_id, "timestamp": datetime.utcnow().isoformat() + "Z"})

            except Exception as e:
                logger.error(f"Leave table error: {e}")
                emit("error", {"message": "Failed to leave table"})

        @self.socketio.on("chat_message")
        def handle_chat_message(data):
            """Handle chat message."""
            try:
                table_id = data.get("table_id")
                message = data.get("message", "").strip()

                if not table_id or not message:
                    emit("error", {"message": "Table ID and message required"})
                    return

                user_id = current_user.id

                # Check if user has access to this table
                player_info = PlayerSessionManager.get_player_info(user_id, table_id)
                if not player_info:
                    emit("error", {"message": "No access to this table"})
                    return

                # Process message through chat service
                from ..services.chat_service import ChatService

                chat_service = ChatService()
                # Convert string IDs to UUID objects for ChatService
                table_uuid = uuid.UUID(table_id) if isinstance(table_id, str) else table_id
                user_uuid = uuid.UUID(user_id) if isinstance(user_id, str) else user_id
                chat_message = chat_service.send_message(table_id=table_uuid, user_id=user_uuid, message=message)

                if not chat_message:
                    emit("error", {"message": "Message blocked or user is muted"})
                    return

                # Broadcast chat message to table
                chat_data = chat_message.to_dict()
                chat_data["is_spectator"] = player_info["is_spectator"]

                self.broadcast_to_table(table_id, GameEvent.CHAT_MESSAGE, chat_data)

                # Send confirmation to sender
                emit(
                    "message_sent",
                    {"message_id": str(chat_message.id), "timestamp": chat_message.created_at.isoformat()},
                )

            except Exception as e:
                logger.error(f"Chat message error: {e}")
                emit("error", {"message": "Failed to send message"})

        @self.socketio.on("player_action")
        def handle_player_action(data):
            """Handle player action."""
            try:
                table_id = data.get("table_id")
                action = data.get("action")
                amount = data.get("amount", 0)

                if not table_id or not action:
                    emit("error", {"message": "Table ID and action required"})
                    return

                user_id = current_user.id

                # Process action through game orchestrator
                from ..services.game_orchestrator import game_orchestrator

                session = game_orchestrator.get_session(table_id)
                if not session:
                    emit("error", {"message": "Game session not found"})
                    return

                from generic_poker.game.game_state import PlayerAction

                try:
                    player_action = PlayerAction(action.lower())
                except ValueError:
                    emit("error", {"message": f"Invalid action: {action}"})
                    return

                # Parse cards for draw/discard actions
                cards_raw = data.get("cards", [])
                card_objects = None
                if cards_raw:
                    from generic_poker.core.card import Card

                    try:
                        card_objects = [Card.from_string(s) for s in cards_raw]
                    except (ValueError, Exception) as e:
                        emit("error", {"message": f"Invalid card format: {e}"})
                        return

                # Parse declaration data for declare actions
                declaration_data = data.get("declaration_data")

                success, message, result = session.process_player_action(
                    user_id, player_action, amount, cards=card_objects, declaration_data=declaration_data
                )

                if success:
                    # Check if we need to advance to the next step (betting round complete)
                    game = session.game
                    if result and hasattr(result, "advance_step") and result.advance_step:
                        from generic_poker.game.game_state import GameState

                        if game and game.state != GameState.COMPLETE:
                            logger.info("Betting round complete, advancing to next step")

                            game._next_step()
                            from ..services.game_orchestrator import game_orchestrator

                            game_orchestrator.advance_through_non_player_steps(game)
                            logger.info(
                                f"Game advanced to step {game.current_step}, state {game.state}, current_player: {game.current_player.name if game.current_player else None}"
                            )

                    # Broadcast action to all table participants
                    action_data = {
                        "user_id": user_id,
                        "username": current_user.username,
                        "action": action,
                        "amount": amount,
                        "timestamp": datetime.utcnow().isoformat() + "Z",
                    }

                    self.broadcast_to_table(table_id, GameEvent.PLAYER_ACTION, action_data)

                    # Broadcast game action to chat
                    action_lower = action.lower()
                    if action_lower == "fold":
                        action_message = f"{current_user.username} folds"
                    elif action_lower == "check":
                        action_message = f"{current_user.username} checks"
                    elif action_lower == "call":
                        action_message = (
                            f"{current_user.username} calls ${amount}" if amount else f"{current_user.username} calls"
                        )
                    elif action_lower == "bet":
                        action_message = f"{current_user.username} bets ${amount}"
                    elif action_lower == "raise":
                        action_message = f"{current_user.username} raises to ${amount}"
                    elif action_lower == "all_in" or action_lower == "all-in":
                        action_message = f"{current_user.username} is all-in for ${amount}"
                    else:
                        action_message = (
                            f"{current_user.username}: {action} ${amount}"
                            if amount
                            else f"{current_user.username}: {action}"
                        )
                    self.broadcast_game_action_chat(table_id, action_message, "player_action")

                    # Send updated game state to all participants
                    self.broadcast_game_state_update(table_id)

                    # Check if hand is complete and broadcast results
                    from generic_poker.game.game_state import GameState as GS

                    if game and game.state == GS.COMPLETE:
                        try:
                            hand_results = game.get_hand_results()
                            if hand_results:
                                from .player_action_manager import player_action_manager

                                player_action_manager._handle_hand_completion(table_id, session)
                        except Exception as hc_err:
                            logger.error(f"Failed to broadcast hand completion: {hc_err}")
                    else:
                        # Hand still in progress - check if new current player is pending leave
                        if session and session.pending_leaves:
                            self._auto_fold_pending_players(table_id, session)

                        # Trigger bot actions if next player is a bot
                        if game and game.state != GS.COMPLETE:
                            from ..services.bot_action_service import BotActionService

                            BotActionService.trigger_bot_actions_if_needed(table_id)

                    emit("action_result", {"success": True, "message": message})
                else:
                    emit("error", {"message": message})

            except Exception as e:
                logger.error(f"Player action error: {e}")
                emit("error", {"message": "Failed to process action"})

        @self.socketio.on("request_game_state")
        def handle_game_state_request(data):
            """Handle game state request."""
            try:
                table_id = data.get("table_id")
                if not table_id:
                    emit("error", {"message": "Table ID required"})
                    return

                user_id = current_user.id

                # Check access
                player_info = PlayerSessionManager.get_player_info(user_id, table_id)
                is_spectator = player_info["is_spectator"] if player_info else True

                # Generate and send game state
                game_state = GameStateManager.generate_game_state_view(table_id, user_id, is_spectator)

                if game_state:
                    emit("game_state_update", game_state.to_dict())
                # If no game state, silently skip - game may not have started yet

            except Exception as e:
                logger.error(f"Game state request error: {e}")
                emit("error", {"message": "Failed to get game state"})

        @self.socketio.on("request_chat_history")
        def handle_chat_history_request(data):
            """Handle chat history request."""
            try:
                table_id = data.get("table_id")
                limit = data.get("limit", 50)

                if not table_id:
                    emit("error", {"message": "Table ID required"})
                    return

                user_id = current_user.id

                # Check if user has access to this table
                player_info = PlayerSessionManager.get_player_info(user_id, table_id)
                if not player_info:
                    emit("error", {"message": "No access to this table"})
                    return

                # Get chat history
                from ..services.chat_service import ChatService

                chat_service = ChatService()
                messages = chat_service.get_table_messages(table_id, limit)
                chat_history = [msg.to_dict() for msg in messages]

                emit("chat_history", {"table_id": table_id, "messages": chat_history})

            except Exception as e:
                logger.error(f"Chat history request error: {e}")
                emit("error", {"message": "Failed to get chat history"})

        @self.socketio.on("moderate_user")
        def handle_moderate_user(data):
            """Handle user moderation request."""
            try:
                table_id = data.get("table_id")
                target_user_id = data.get("target_user_id")
                action_type = data.get("action_type")
                reason = data.get("reason", "")
                duration_minutes = data.get("duration_minutes")

                if not all([table_id, target_user_id, action_type]):
                    emit("error", {"message": "Table ID, target user ID, and action type required"})
                    return

                user_id = current_user.id

                # Check if user is table creator or has moderation rights
                from ..models.table import PokerTable

                table = db.session.query(PokerTable).filter(PokerTable.id == table_id).first()

                if not table:
                    emit("error", {"message": "Table not found"})
                    return

                if table.creator_id != user_id:
                    emit("error", {"message": "Only table creator can moderate users"})
                    return

                # Apply moderation
                from ..services.chat_service import ChatService

                chat_service = ChatService()

                if action_type == "mute":
                    chat_service.mute_user(
                        table_id=table_id,
                        target_user_id=target_user_id,
                        moderator_user_id=user_id,
                        duration_minutes=duration_minutes,
                        reason=reason,
                    )
                    success = True
                    message = "User muted successfully"
                elif action_type == "unmute":
                    unmute_action = chat_service.unmute_user(
                        table_id=table_id, target_user_id=target_user_id, moderator_user_id=user_id
                    )
                    success = unmute_action is not None
                    message = "User unmuted successfully" if success else "User was not muted"
                else:
                    success = False
                    message = f"Unsupported moderation action: {action_type}"

                if success:
                    emit("moderation_result", {"success": True, "message": message})

                    # Notify the moderated user
                    self.send_to_user(
                        target_user_id,
                        GameEvent.NOTIFICATION,
                        {
                            "message": f"You have been {action_type}d in table {table.name}. Reason: {reason}",
                            "type": "warning",
                            "timestamp": datetime.utcnow().isoformat() + "Z",
                        },
                    )

                    # Broadcast moderation action to table (optional)
                    if action_type in ["ban", "kick"]:
                        self.broadcast_to_table(
                            table_id,
                            "user_moderated",
                            {
                                "target_user_id": target_user_id,
                                "action_type": action_type,
                                "reason": reason,
                                "timestamp": datetime.utcnow().isoformat() + "Z",
                            },
                        )
                else:
                    emit("error", {"message": message})

            except Exception as e:
                logger.error(f"User moderation error: {e}")
                emit("error", {"message": "Failed to moderate user"})

        @self.socketio.on("toggle_chat")
        def handle_toggle_chat(data):
            """Handle chat toggle request."""
            try:
                table_id = data.get("table_id")
                enabled = data.get("enabled", True)

                if not table_id:
                    emit("error", {"message": "Table ID required"})
                    return

                # Store user's chat preference (could be stored in session or database)
                # For now, just acknowledge the toggle
                emit(
                    "chat_toggled",
                    {"table_id": table_id, "enabled": enabled, "timestamp": datetime.utcnow().isoformat() + "Z"},
                )

            except Exception as e:
                logger.error(f"Chat toggle error: {e}")
                emit("error", {"message": "Failed to toggle chat"})

        @self.socketio.on("set_ready")
        def handle_set_ready(data):
            """Handle player ready status change."""
            try:
                table_id = data.get("table_id")
                ready = data.get("ready", True)

                if not table_id:
                    emit("error", {"message": "Table ID required"})
                    return

                user_id = current_user.id

                from ..services.tournament_manager import tournament_manager

                if tournament_manager.is_tournament_table(table_id):
                    return  # the tournament deals the hands; nobody readies up

                # Update ready status in database
                from ..services.table_access_manager import TableAccessManager

                success, message = TableAccessManager.set_player_ready(user_id, table_id, ready)

                if not success:
                    emit("error", {"message": message})
                    return

                # Get updated ready status for all players
                ready_status = TableAccessManager.get_ready_status(table_id)

                # Broadcast ready status to all table participants
                self.broadcast_to_table(
                    table_id,
                    GameEvent.READY_STATUS_UPDATE,
                    {
                        "table_id": table_id,
                        "ready_status": ready_status,
                        "timestamp": datetime.utcnow().isoformat() + "Z",
                    },
                )

                # If all players are ready, start the hand
                if ready_status["all_ready"]:
                    self._start_hand_when_ready(table_id, ready_status)

            except Exception as e:
                logger.error(f"Set ready error: {e}")
                emit("error", {"message": "Failed to update ready status"})

        @self.socketio.on("dealer_choice")
        def handle_dealer_choice(data):
            """Handle the button player's Dealer's Choice pick (Phase 9.4)."""
            try:
                table_id = data.get("table_id")
                variant_index = data.get("variant_index")
                if not table_id or variant_index is None:
                    emit("error", {"message": "table_id and variant_index required"})
                    return

                from ..services.game_orchestrator import game_orchestrator

                session = game_orchestrator.get_session(table_id)
                if not session or not session.pending_dealer_choice:
                    emit("error", {"message": "No game choice is pending"})
                    return
                # Only the player on the button may choose.
                if current_user.id != session.dealer_choice_player_id:
                    emit("error", {"message": "Only the dealer may choose the game"})
                    return

                try:
                    chosen = session.apply_dealer_choice(int(variant_index))
                except (ValueError, TypeError):
                    emit("error", {"message": "Invalid game choice"})
                    return

                # Announce + broadcast the new variant, then start the held hand.
                self.broadcast_game_action_chat(table_id, f"*** NOW PLAYING: {chosen} ***", "phase_change")
                mixed_info = session.get_mixed_game_info()
                if mixed_info:
                    self.broadcast_to_table(table_id, "variant_changed", {"mixed_game": mixed_info})
                self._begin_hand(table_id, session)

            except Exception as e:
                logger.error(f"Dealer choice error: {e}", exc_info=True)
                emit("error", {"message": "Failed to apply game choice"})

        @self.socketio.on("request_ready_status")
        def handle_request_ready_status(data):
            """Handle request for current ready status."""
            try:
                table_id = data.get("table_id")

                if not table_id:
                    emit("error", {"message": "Table ID required"})
                    return

                from ..services.game_orchestrator import game_orchestrator
                from ..services.table_access_manager import TableAccessManager

                ready_status = TableAccessManager.get_ready_status(table_id)

                emit(
                    GameEvent.READY_STATUS_UPDATE,
                    {
                        "table_id": table_id,
                        "ready_status": ready_status,
                        "timestamp": datetime.utcnow().isoformat() + "Z",
                    },
                )

                # If all players are ready but no game session exists (e.g., after server restart),
                # start the hand
                if ready_status["all_ready"]:
                    session = game_orchestrator.get_session(table_id)
                    if not session or not session.game:
                        logger.info(f"All players ready at table {table_id} with no active game - starting hand")
                        self._start_hand_when_ready(table_id, ready_status)

            except Exception as e:
                logger.error(f"Request ready status error: {e}")
                emit("error", {"message": "Failed to get ready status"})

        @self.socketio.on("fill_bots")
        def handle_fill_bots(data):
            """Fill empty seats with bot players."""
            try:
                table_id = data.get("table_id")
                if not table_id:
                    emit("error", {"message": "Table ID required"})
                    return

                from ..models.table import PokerTable
                from ..models.table_access import TableAccess
                from ..services.game_orchestrator import game_orchestrator
                from ..services.simple_bot import BOT_NAMES, bot_manager
                from ..services.table_access_manager import TableAccessManager

                # Verify table exists and allows bots
                table = db.session.query(PokerTable).filter(PokerTable.id == table_id).first()
                if not table:
                    emit("error", {"message": "Table not found"})
                    return

                if table.tournament_id:
                    return  # tournament bots are entrants, added at the start

                if not table.allow_bots:
                    emit("error", {"message": "Table does not allow bots"})
                    return

                # Get or create game session
                session = game_orchestrator.get_session(table_id)
                if session and not session.is_active:
                    game_orchestrator.remove_session(table_id)
                    session = None
                if not session:
                    success, message, session = game_orchestrator.create_session(table_id)
                    if not success or not session:
                        emit("error", {"message": f"Failed to create game session: {message}"})
                        return

                # Add human players to game session first (they may only exist in DB)
                from ..services.user_manager import UserManager

                human_accesses = (
                    db.session.query(TableAccess)
                    .filter(
                        TableAccess.table_id == table_id,
                        TableAccess.is_active == True,
                        TableAccess.is_spectator == False,
                    )
                    .all()
                )
                user_manager = UserManager()
                for access in human_accesses:
                    if access.user_id not in session.connected_players:
                        user = user_manager.get_user_by_id(access.user_id)
                        username = user.username if user else "Unknown"
                        self._seat_human_in_session(
                            session, table_id, access.user_id, username, access.current_stack, access.seat_number
                        )

                # Get occupied seats (now includes human players)
                occupied_seats = set()
                if session.game:
                    occupied_seats = set(session.game.table.layout.get_occupied_seats())

                # Calculate how many bots to add
                max_seats = table.max_players
                empty_seats = []
                for seat in range(1, max_seats + 1):
                    if seat not in occupied_seats:
                        empty_seats.append(seat)

                if not empty_seats:
                    logger.info(f"No empty seats at table {table_id}, no bots needed")
                    # A human may have just been seated above (e.g. after taking a
                    # bot's seat), so everyone at the table still needs a refresh.
                    self.broadcast_game_state_update(table_id)
                    self.broadcast_to_table(
                        table_id,
                        GameEvent.READY_STATUS_UPDATE,
                        {
                            "table_id": table_id,
                            "ready_status": TableAccessManager.get_ready_status(table_id),
                            "timestamp": datetime.utcnow().isoformat() + "Z",
                        },
                    )
                    emit("fill_bots_result", {"success": True, "bots_added": 0})
                    return

                # Add bots to empty seats
                table_short = table_id[:8]
                # Bots buy in for a healthy stack (2x min, capped at max) so they
                # don't all sit down short-stacked
                buy_in = min(table.get_minimum_buyin() * 2, table.get_maximum_buyin())
                bots_added = 0
                bot_type = current_app.config.get("BOT_TYPE", "simple")

                for i, seat in enumerate(empty_seats):
                    bot_id = f"bot_{table_short}_{i}"
                    bot_name = BOT_NAMES[i % len(BOT_NAMES)]

                    # Create the bot in the bot manager
                    bot_manager.create_bot(bot_id, bot_name, bot_type=bot_type)

                    # Add to game session
                    session.add_player(bot_id, bot_name, buy_in, seat_number=seat)

                    # Track bot as connected
                    session.connected_players.add(bot_id)

                    bots_added += 1
                    logger.info(f"Added bot {bot_name} ({bot_id}) to seat {seat} at table {table_id}")

                logger.info(f"Added {bots_added} bots to table {table_id}")

                # Broadcast updated game state
                self.broadcast_game_state_update(table_id)

                # Broadcast updated ready status (bots count as ready)
                ready_status = TableAccessManager.get_ready_status(table_id)
                self.broadcast_to_table(
                    table_id,
                    GameEvent.READY_STATUS_UPDATE,
                    {
                        "table_id": table_id,
                        "ready_status": ready_status,
                        "timestamp": datetime.utcnow().isoformat() + "Z",
                    },
                )

                emit("fill_bots_result", {"success": True, "bots_added": bots_added})

            except Exception as e:
                logger.error(f"Fill bots error: {e}", exc_info=True)
                emit("error", {"message": "Failed to add bots"})

    def join_table_room(self, user_id: str, table_id: str) -> bool:
        """Join a user to a table room.

        Args:
            user_id: ID of the user
            table_id: ID of the table

        Returns:
            True if successful, False otherwise
        """
        try:
            session_id = self.user_sessions.get(user_id)
            if not session_id:
                logger.warning(f"No session found for user {user_id}")
                return False

            # Join the room
            join_room(f"table_{table_id}", sid=session_id)

            # Track room membership
            if table_id not in self.table_rooms:
                self.table_rooms[table_id] = set()
            self.table_rooms[table_id].add(session_id)
            self.user_tables[user_id] = table_id

            logger.info(f"User {user_id} joined table room {table_id}")

            # Get username for the notification
            username = "A player"
            try:
                from ..services.user_manager import UserManager

                user_manager = UserManager()
                user = user_manager.get_user_by_id(user_id)
                if user:
                    username = user.username
            except Exception as e:
                logger.warning(f"Could not get username for player_joined event: {e}")

            # Notify other participants
            self.broadcast_to_table(
                table_id,
                GameEvent.PLAYER_JOINED,
                {"user_id": user_id, "username": username, "timestamp": datetime.utcnow().isoformat() + "Z"},
                exclude_user=user_id,
            )

            return True

        except Exception as e:
            logger.error(f"Failed to join table room: {e}")
            return False

    @staticmethod
    def _seat_human_in_session(session, table_id: str, user_id: str, username: str, stack: int, seat) -> bool:
        """Put a human (who already holds the seat in the DB) into the live game.

        If a bot is sitting in that seat, evict it and retry — bots are
        disposable, humans paid for the seat. Failures are logged instead of
        silently dropped (GitHub #3: a swallowed failure here left a human
        charged, listed in the ready panel, and never dealt in).
        """
        from ..services.simple_bot import SimpleBot
        from ..services.table_access_manager import TableAccessManager

        if user_id in session.connected_players:
            return True
        ok, msg = session.add_player(user_id, username, stack, seat_number=seat)
        if ok:
            return True
        if seat and not SimpleBot.is_bot_player(user_id) and TableAccessManager.evict_bot_from_seat(table_id, seat):
            ok, msg = session.add_player(user_id, username, stack, seat_number=seat)
            if ok:
                return True
        logger.warning(f"Could not seat {username} ({user_id}) at seat {seat} on table {table_id}: {msg}")
        return False

    def perform_leave(self, user_id: str, username: str, table_id: str) -> tuple[bool, str]:
        """Remove a user from a table: fold if mid-hand, cash out, free the seat,
        clean up bots if last human, and broadcast.

        Shared by the in-table ``leave_table`` socket event and the lobby's HTTP
        leave endpoint, so it must be robust when the user is seated but not
        actively connected to the game session (the lobby case).

        Returns (success, message).
        """
        from generic_poker.game.game_state import GameState

        from ..services.game_orchestrator import game_orchestrator
        from ..services.table_access_manager import TableAccessManager
        from ..services.table_manager import TableManager
        from ..services.tournament_manager import tournament_manager

        if tournament_manager.director_for_table(table_id):
            # You cannot take tournament chips off the table. A player who walks
            # away keeps their seat and stack, sits out, and is blinded off; they
            # can come back any time. (Busted players are only watching.)
            self.leave_table_room(user_id, table_id)
            if tournament_manager.set_sitting_out(table_id, user_id, True):
                self.broadcast_game_action_chat(table_id, f"{username} is sitting out", "player_action")
                self.broadcast_game_state_update(table_id)
                return True, "You are sitting out. Your seat and chips stay in the tournament."
            return True, "Left table"

        session = game_orchestrator.get_session(table_id)
        in_game = bool(session and session.game and user_id in session.game.table.players)
        hand_active = bool(
            session
            and session.game
            and session.game.state in (GameState.BETTING, GameState.DEALING, GameState.SHOWDOWN, GameState.DRAWING)
        )
        hand_completed = False

        if hand_active and in_game:
            # Mid-hand: fold and mark for removal after the hand.
            hand_completed, msg = session.mark_player_leaving(user_id)
            logger.info(f"Player {user_id} leaving mid-hand: {msg}")
            self.broadcast_to_table(
                table_id,
                "player_leaving",
                {"user_id": user_id, "username": username, "timestamp": datetime.utcnow().isoformat() + "Z"},
            )
            if hand_completed and session.game.state == GameState.COMPLETE:
                try:
                    if session.game.get_hand_results():
                        from .player_action_manager import player_action_manager

                        player_action_manager._handle_hand_completion(table_id, session)
                except Exception as hc_err:
                    logger.error(f"Failed to handle hand completion after leave-fold: {hc_err}")
            else:
                self.broadcast_game_state_update(table_id)
        elif in_game:
            # Not mid-hand but in the session: remove immediately.
            session.remove_player(user_id, "Player left table")

        # Leave the WebSocket room (no-op if leaving from the lobby).
        self.leave_table_room(user_id, table_id)

        # Cash out chips and free the seat in the DB (skip if completion did it).
        if not (hand_active and hand_completed):
            success, message = TableAccessManager.leave_table(user_id, table_id)
            if not success:
                logger.warning(f"Failed to leave table in database: {message}")
                return False, message
            logger.info(f"User {user_id} left table {table_id}")

        # Clean up bots if the last human left.
        if session:
            from ..services.simple_bot import SimpleBot, bot_manager

            human_players = [pid for pid in session.connected_players if not SimpleBot.is_bot_player(pid)]
            if not human_players:
                bot_ids = [pid for pid in list(session.connected_players) if SimpleBot.is_bot_player(pid)]
                for bot_id in bot_ids:
                    session.remove_player(bot_id, "Last human left")
                    bot_manager.remove_bot(bot_id)
                logger.info(f"Removed {len(bot_ids)} bots after last human left table {table_id}")
            self.broadcast_game_state_update(table_id)

        # Notify the lobby so player counts update everywhere.
        table = TableManager.get_table_by_id(table_id)
        if table:
            self.socketio.emit("table_updated", {"table": table.to_dict(), "action": "player_left"})

        return True, "Left table"

    def leave_table_room(self, user_id: str, table_id: str) -> bool:
        """Remove a user from a table room.

        Args:
            user_id: ID of the user
            table_id: ID of the table

        Returns:
            True if successful, False otherwise
        """
        try:
            session_id = self.user_sessions.get(user_id)
            if not session_id:
                return False

            # Leave the room
            leave_room(f"table_{table_id}", sid=session_id)

            # Update tracking
            if table_id in self.table_rooms:
                self.table_rooms[table_id].discard(session_id)
                if not self.table_rooms[table_id]:
                    del self.table_rooms[table_id]

            self.user_tables.pop(user_id, None)

            logger.info(f"User {user_id} left table room {table_id}")

            # Get username for the notification
            username = "A player"
            try:
                from ..services.user_manager import UserManager

                user_manager = UserManager()
                user = user_manager.get_user_by_id(user_id)
                if user:
                    username = user.username
            except Exception as e:
                logger.warning(f"Could not get username for player_left event: {e}")

            # Notify other participants
            self.broadcast_to_table(
                table_id,
                GameEvent.PLAYER_LEFT,
                {"user_id": user_id, "username": username, "timestamp": datetime.utcnow().isoformat() + "Z"},
            )

            return True

        except Exception as e:
            logger.error(f"Failed to leave table room: {e}")
            return False

    def broadcast_to_table(
        self, table_id: str, event: str, data: dict[str, Any], exclude_user: str | None = None
    ) -> None:
        """Broadcast an event to all participants in a table.

        Args:
            table_id: ID of the table
            event: Event name
            data: Event data
            exclude_user: User ID to exclude from broadcast
        """
        try:
            room_name = f"table_{table_id}"

            if exclude_user:
                # Broadcast to all except excluded user
                exclude_session = self.user_sessions.get(exclude_user)
                if exclude_session:
                    # Get all sessions in room except excluded one
                    room_sessions = self.table_rooms.get(table_id, set())
                    target_sessions = room_sessions - {exclude_session}

                    for session_id in target_sessions:
                        self.socketio.emit(event, data, room=session_id)
                else:
                    # Excluded user not found, broadcast to all
                    self.socketio.emit(event, data, room=room_name)
            else:
                # Broadcast to all in room
                self.socketio.emit(event, data, room=room_name)

            logger.debug(f"Broadcasted {event} to table {table_id}")

        except Exception as e:
            logger.error(f"Failed to broadcast to table {table_id}: {e}")

    def send_to_user(self, user_id: str, event: str, data: dict[str, Any]) -> bool:
        """Send an event to a specific user.

        Args:
            user_id: ID of the user
            event: Event name
            data: Event data

        Returns:
            True if successful, False otherwise
        """
        try:
            session_id = self.user_sessions.get(user_id)
            if not session_id:
                logger.warning(f"No session found for user {user_id}")
                return False

            self.socketio.emit(event, data, room=session_id)
            logger.debug(f"Sent {event} to user {user_id}")
            return True

        except Exception as e:
            logger.error(f"Failed to send to user {user_id}: {e}")
            return False

    def handle_table_disconnect(self, user_id: str, table_id: str) -> None:
        """Handle user disconnection from a table.

        Args:
            user_id: ID of the disconnected user
            table_id: ID of the table
        """
        try:
            from ..services.tournament_manager import tournament_manager

            if tournament_manager.director_for_table(table_id):
                # Tournament seats are never given up on a disconnect: the player
                # sits out (their own clock still runs if it is their turn).
                session_id = self.user_sessions.get(user_id)
                if session_id and table_id in self.table_rooms:
                    self.table_rooms[table_id].discard(session_id)
                tournament_manager.set_sitting_out(table_id, user_id, True, act_now=False)
                self.broadcast_game_state_update(table_id)
                return

            # Check if user was current player
            from ..services.game_orchestrator import game_orchestrator
            from ..services.game_state_manager import GameStateManager

            is_current_player = False
            session = game_orchestrator.get_session(table_id)
            if session:
                current_player = GameStateManager._get_current_player(session)
                is_current_player = current_player == user_id

            # Handle disconnect through disconnect manager
            from ..services.disconnect_manager import disconnect_manager

            success, message = disconnect_manager.handle_player_disconnect(user_id, table_id, is_current_player)

            if success:
                logger.info(f"Handled disconnect for user {user_id} from table {table_id}")
            else:
                logger.warning(f"Failed to handle disconnect: {message}")

        except Exception as e:
            logger.error(f"Failed to handle table disconnect: {e}")

    def handle_table_reconnect(self, user_id: str, table_id: str) -> bool:
        """Handle user reconnection to a table.

        Args:
            user_id: ID of the reconnecting user
            table_id: ID of the table

        Returns:
            True if successful, False otherwise
        """
        try:
            # Handle reconnect through disconnect manager
            from ..services.disconnect_manager import disconnect_manager

            success, message, reconnect_info = disconnect_manager.handle_player_reconnect(user_id, table_id)

            if success:
                logger.info(f"Handled reconnect for user {user_id} to table {table_id}")
                return True
            else:
                logger.warning(f"Failed to reconnect user {user_id} to table {table_id}: {message}")
                return False

        except Exception as e:
            logger.error(f"Failed to handle table reconnect: {e}")
            return False

    def broadcast_game_state_update(self, table_id: str) -> None:
        """Broadcast game state update to all table participants.

        Args:
            table_id: ID of the table
        """
        try:
            from ..services.tournament_manager import tournament_manager

            # Arm the action clock for whoever is now to act (tournament tables only).
            tournament_manager.on_state_broadcast(table_id)

            # Get all participants in the table room
            room_sessions = self.table_rooms.get(table_id, set())

            for session_id in list(room_sessions):
                user_id = self.session_users.get(session_id)
                if user_id:
                    # Get player info to determine if spectator
                    player_info = PlayerSessionManager.get_player_info(user_id, table_id)
                    is_spectator = player_info["is_spectator"] if player_info else True

                    # Generate personalized game state
                    game_state = GameStateManager.generate_game_state_view(table_id, user_id, is_spectator)

                    if game_state:
                        self.socketio.emit(GameEvent.GAME_STATE_UPDATE, game_state.to_dict(), room=session_id)

            logger.debug(f"Broadcasted game state update to table {table_id}")

            # Announce stud up-cards when a new betting street begins.
            self._maybe_announce_stud_street(table_id)

        except Exception as e:
            logger.error(f"Failed to broadcast game state update: {e}")

    def _maybe_announce_stud_street(self, table_id: str) -> None:
        """Announce the up-cards for a stud street, once, when it begins.

        No-op for non-stud games or when not waiting on a player. Keyed on
        (hands_played, current_step) so it fires once per street and resets each
        hand. See BACKLOG 8.4 / stud_announcer.py.
        """
        try:
            from ..services.game_orchestrator import game_orchestrator
            from ..services.stud_announcer import build_street_announcement

            session = game_orchestrator.get_session(table_id)
            if not session or not session.game:
                return

            key = (session.hands_played, session.game.current_step)
            if self._last_stud_announce.get(table_id) == key:
                return
            self._last_stud_announce[table_id] = key

            message = build_street_announcement(session.game)
            if message:
                self.broadcast_game_action_chat(table_id, message, "phase_change")
        except Exception as e:
            logger.error(f"Failed to announce stud street for table {table_id}: {e}")

    def broadcast_hand_complete(self, table_id: str, hand_results: dict[str, Any], hand_number: int = 1) -> None:
        """Broadcast hand completion with showdown results to all table participants.

        Args:
            table_id: ID of the table
            hand_results: Hand results from the game engine
            hand_number: The hand number that completed
        """
        try:
            hand_complete_data = {
                "table_id": table_id,
                "hand_results": hand_results,
                "hand_number": hand_number,
                "timestamp": datetime.utcnow().isoformat() + "Z",
            }

            self.broadcast_to_table(table_id, GameEvent.HAND_COMPLETE, hand_complete_data)
            logger.info(f"Broadcasted hand completion to table {table_id}")

        except Exception as e:
            logger.error(f"Failed to broadcast hand completion: {e}")

    def send_notification(self, user_id: str, message: str, notification_type: str = "info") -> bool:
        """Send a notification to a user.

        Args:
            user_id: ID of the user
            message: Notification message
            notification_type: Type of notification (info, warning, error, success)

        Returns:
            True if successful, False otherwise
        """
        try:
            notification_data = {
                "message": message,
                "type": notification_type,
                "timestamp": datetime.utcnow().isoformat() + "Z",
            }

            return self.send_to_user(user_id, GameEvent.NOTIFICATION, notification_data)

        except Exception as e:
            logger.error(f"Failed to send notification: {e}")
            return False

    def broadcast_game_action_chat(self, table_id: str, message: str, action_type: str = "player_action") -> None:
        """Broadcast a game action message to the table chat.

        Args:
            table_id: ID of the table
            message: The action message to display
            action_type: Type of action (forced_bet, player_action, deal, phase_change, showdown)
        """
        try:
            chat_data = {
                "type": "game_action",
                "action_type": action_type,
                "message": message,
                "timestamp": datetime.utcnow().isoformat() + "Z",
            }
            self.broadcast_to_table(table_id, GameEvent.CHAT_MESSAGE, chat_data)
        except Exception as e:
            logger.error(f"Failed to broadcast game action chat: {e}")

    def get_connected_users(self) -> list[str]:
        """Get list of connected user IDs.

        Returns:
            List of connected user IDs
        """
        return list(self.user_sessions.keys())

    def get_table_participants(self, table_id: str) -> list[str]:
        """Get list of user IDs in a table room.

        Args:
            table_id: ID of the table

        Returns:
            List of user IDs in the table room
        """
        try:
            room_sessions = self.table_rooms.get(table_id, set())
            participants = []

            for session_id in room_sessions:
                user_id = self.session_users.get(session_id)
                if user_id:
                    participants.append(user_id)

            return participants

        except Exception as e:
            logger.error(f"Failed to get table participants: {e}")
            return []

    def is_user_connected(self, user_id: str) -> bool:
        """Check if a user is connected.

        Args:
            user_id: ID of the user

        Returns:
            True if connected, False otherwise
        """
        return user_id in self.user_sessions

    def get_connection_stats(self) -> dict[str, Any]:
        """Get connection statistics.

        Returns:
            Dictionary with connection statistics
        """
        return {
            "connected_users": len(self.user_sessions),
            "active_tables": len(self.table_rooms),
            "total_room_participants": sum(len(sessions) for sessions in self.table_rooms.values()),
        }

    def _start_hand_when_ready(self, table_id: str, ready_status: dict[str, Any]) -> None:
        """Start a new hand when all players are ready.

        Args:
            table_id: ID of the table
            ready_status: Ready status info from TableAccessManager
        """
        try:
            from ..services.game_orchestrator import game_orchestrator
            from ..services.table_access_manager import TableAccessManager
            from ..services.tournament_manager import tournament_manager
            from ..services.user_manager import UserManager

            if tournament_manager.is_tournament_table(table_id):
                return  # only the tournament deals hands at its tables

            # Notify that hand is starting
            self.broadcast_to_table(
                table_id,
                GameEvent.HAND_STARTING,
                {
                    "table_id": table_id,
                    "message": "All players ready - starting hand...",
                    "timestamp": datetime.utcnow().isoformat() + "Z",
                },
            )

            # Get or create game session
            session = game_orchestrator.get_session(table_id)
            if session and not session.is_active:
                # Stale session (everyone left) - remove and create fresh
                logger.info(f"Removing stale session for table {table_id}")
                game_orchestrator.remove_session(table_id)
                session = None
            if not session:
                # Create a new session - returns tuple (success, message, session)
                success, message, session = game_orchestrator.create_session(table_id)
                if not success or not session:
                    logger.error(f"Failed to create game session for table {table_id}: {message}")
                    self.broadcast_to_table(
                        table_id, GameEvent.ERROR, {"message": f"Failed to create game session: {message}"}
                    )
                    return

            # Get user info for adding players
            user_manager = UserManager()

            # Ensure all ready players are in the game session
            for player in ready_status["players"]:
                if player["is_ready"]:
                    user = user_manager.get_user_by_id(player["user_id"])
                    username = user.username if user else "Unknown"
                    # Get their stack and seat from table access
                    access = TableAccessManager.get_user_access(player["user_id"], table_id)
                    buy_in = access.current_stack if access else 100
                    seat = access.seat_number if access else None
                    self._seat_human_in_session(session, table_id, player["user_id"], username, buy_in, seat)

            # Restore session state from DB if this is a recovered session
            # (e.g., after server restart). Must happen BEFORE move_button().
            try:
                from ..models.game_session_state import GameSessionState

                saved_state = db.session.query(GameSessionState).filter_by(table_id=table_id, is_active=True).first()
                if saved_state:
                    session.hands_played = saved_state.hands_played
                    if session.game:
                        session.game.table.button_seat = saved_state.dealer_seat
                    # Restore mixed game rotation state
                    if session.mixed_game_config and saved_state.current_variant_index is not None:
                        session.current_variant_index = saved_state.current_variant_index
                        session.hands_in_current_variant = saved_state.hands_in_current_variant or 0
                        session.orbit_size = saved_state.orbit_size or 0
                        # Swap to the correct variant if not the first one
                        if session.current_variant_index > 0:
                            session._swap_game_for_variant()
                            # Re-add players after swap
                            for player in ready_status["players"]:
                                if player["is_ready"]:
                                    user = user_manager.get_user_by_id(player["user_id"])
                                    username = user.username if user else "Unknown"
                                    access = TableAccessManager.get_user_access(player["user_id"], table_id)
                                    buy_in = access.current_stack if access else 100
                                    seat = access.seat_number if access else None
                                    session.add_player(player["user_id"], username, buy_in, seat_number=seat)
                    logger.info(
                        f"Restored session state for table {table_id}: "
                        f"dealer_seat={saved_state.dealer_seat}, hands={saved_state.hands_played}"
                    )
            except Exception as restore_err:
                logger.error(f"Failed to restore session state for table {table_id}: {restore_err}")

            # Initialize orbit size for mixed games on first hand
            if session.mixed_game_config and session.orbit_size == 0:
                session.orbit_size = len(session.game.table.players)
                logger.info(f"Mixed game orbit size set to {session.orbit_size} for table {table_id}")

            # Check if mixed game needs to rotate variants. Dealer's Choice tables
            # do NOT auto-rotate — the button player picks at the orbit boundary
            # (handled by the dealer-choice gate after the button moves).
            if session.should_rotate() and not session.is_dealers_choice():
                new_variant = session.rotate_variant()
                logger.info(f"Mixed game rotated to {new_variant} at table {table_id}")
                # Re-add players that may not have been in the session yet
                for player in ready_status["players"]:
                    if player["is_ready"]:
                        user = user_manager.get_user_by_id(player["user_id"])
                        username = user.username if user else "Unknown"
                        access = TableAccessManager.get_user_access(player["user_id"], table_id)
                        buy_in = access.current_stack if access else 100
                        seat = access.seat_number if access else None
                        session.add_player(player["user_id"], username, buy_in, seat_number=seat)
                # Announce variant change in chat
                mixed_info = session.get_mixed_game_info()
                if mixed_info:
                    self.broadcast_game_action_chat(
                        table_id,
                        f"*** NOW PLAYING: {mixed_info['current_variant']} ***",
                        "phase_change",
                    )
                    self.broadcast_to_table(
                        table_id,
                        "variant_changed",
                        {"mixed_game": mixed_info},
                    )

            # Check if we can start a hand - use session.game directly
            game = session.game
            if game and len(game.table.players) >= 2:
                # Move the dealer button before starting new hand (rotates clockwise)
                game.table.move_button()
                logger.info(f"Moved dealer button to seat {game.table.button_seat}")

                # Dealer's Choice gate (Phase 9.4): the button player picks the
                # variant before the hand. Bot dealers auto-pick inline; a human
                # dealer is prompted and the hand is held until they choose (the
                # pick arrives via the dealer_choice socket event).
                if session.needs_dealer_choice():
                    if self._handle_dealer_choice_gate(table_id, session):
                        return

                self._begin_hand(table_id, session)
            else:
                player_count = len(game.table.players) if game else 0
                logger.warning(f"Cannot start hand at table {table_id} - only {player_count} players")
                self.broadcast_to_table(
                    table_id, GameEvent.ERROR, {"message": "Cannot start hand - not enough players with chips"}
                )

        except Exception as e:
            logger.error(f"Failed to start hand when ready: {e}", exc_info=True)
            self.broadcast_to_table(table_id, GameEvent.ERROR, {"message": "Failed to start hand"})

    def _handle_dealer_choice_gate(self, table_id: str, session) -> bool:
        """Resolve a Dealer's Choice pick before a hand starts (Phase 9.4).

        Call AFTER moving the button. A bot dealer picks a random menu variant
        inline; a human dealer is prompted and the hand held.

        Returns True if waiting on a human pick (caller must NOT start the hand),
        False if resolved inline (bot picked) and the hand may begin.
        """
        game = session.game
        btn_player = game.table.get_player_in_seat(game.table.button_seat)
        if btn_player is None:
            # No identifiable dealer — fall back to the first menu entry.
            session.apply_dealer_choice(0)
            return False

        from ..services.simple_bot import bot_manager

        if bot_manager.is_bot(btn_player.id):
            import random

            idx = random.randrange(len(session.mixed_game_config.rotation))
            chosen = session.apply_dealer_choice(idx)
            self.broadcast_game_action_chat(table_id, f"*** {btn_player.name} chooses {chosen} ***", "phase_change")
            mixed_info = session.get_mixed_game_info()
            if mixed_info:
                self.broadcast_to_table(table_id, "variant_changed", {"mixed_game": mixed_info})
            return False

        # Human dealer: prompt and hold the hand.
        session.pending_dealer_choice = True
        session.dealer_choice_player_id = btn_player.id
        self.broadcast_to_table(
            table_id,
            "dealer_choice_required",
            {
                "table_id": table_id,
                "chooser_id": btn_player.id,
                "chooser_name": btn_player.name,
                "menu": session.get_dealer_choice_menu(),
            },
        )
        self.broadcast_game_action_chat(table_id, f"*** {btn_player.name} is choosing the game ***", "phase_change")
        return True

    def _begin_hand(self, table_id: str, session) -> None:
        """Start a hand once the button is positioned (and any pick resolved).

        Extracted so both the normal ready flow and the dealer_choice handler
        share one path. The dealer button must already be set by the caller.
        """
        try:
            from ..services.table_access_manager import TableAccessManager

            game = session.game
            if not (game and len(game.table.players) >= 2):
                return
            # Start the hand
            game.start_hand(shuffle_deck=True)
            session.reset_action_tracking()  # clear seat action badges
            logger.info(f"Started new hand at table {table_id}")

            # Broadcast hand start and blinds to chat
            hand_number = session.hands_played + 1
            self.broadcast_game_action_chat(table_id, f"*** HAND #{hand_number} ***", "phase_change")

            # Get blind information and broadcast to chat
            from generic_poker.game.table import Position

            for player in game.table.players.values():
                if player.position and player.position.has_position(Position.SMALL_BLIND):
                    sb_amount = game.small_blind
                    self.broadcast_game_action_chat(
                        table_id, f"{player.name} posts small blind ${sb_amount}", "forced_bet"
                    )
                elif player.position and player.position.has_position(Position.BIG_BLIND):
                    bb_amount = game.big_blind
                    self.broadcast_game_action_chat(
                        table_id, f"{player.name} posts big blind ${bb_amount}", "forced_bet"
                    )

            # Note: "*** HOLE CARDS ***" is announced by the frontend when it receives
            # the game state update with the player's cards (see announceHoleCards in table.js)

            # For online games with auto_progress=False, we need to manually
            # advance through dealing steps until player input is needed
            # Note: _next_step() already calls process_current_step() internally
            while game.current_player is None and game.state != game.state.COMPLETE:
                game._next_step()
                if game.current_step >= len(game.rules.gameplay):
                    break
            logger.info(f"Game advanced to current_player: {game.current_player.name if game.current_player else None}")

            # Reset ready status for next hand
            TableAccessManager.reset_all_ready(table_id)

            # Broadcast updated game state
            self.broadcast_game_state_update(table_id)

            # Broadcast that ready status has been reset
            new_ready_status = TableAccessManager.get_ready_status(table_id)
            self.broadcast_to_table(
                table_id,
                GameEvent.READY_STATUS_UPDATE,
                {
                    "table_id": table_id,
                    "ready_status": new_ready_status,
                    "timestamp": datetime.utcnow().isoformat() + "Z",
                },
            )

            # Everyone was all-in from the forced bets alone, so the hand ran
            # straight to showdown above. No player action will ever arrive to
            # carry it through the completion hook; do it here.
            if game.state == game.state.COMPLETE:
                from ..services.player_action_manager import player_action_manager

                player_action_manager._handle_hand_completion(table_id, session)
                return

            # Trigger bot actions if first player to act is a bot
            from ..services.bot_action_service import BotActionService

            BotActionService.trigger_bot_actions_if_needed(table_id)

        except Exception as e:
            logger.error(f"Failed to begin hand: {e}", exc_info=True)
            self.broadcast_to_table(table_id, GameEvent.ERROR, {"message": "Failed to start hand"})

    def _auto_fold_pending_players(self, table_id: str, session) -> None:
        """Auto-fold any pending-leave players who are now current to act.

        Loops in case multiple consecutive players are pending leave.

        Args:
            table_id: ID of the table
            session: GameSession instance
        """
        try:
            from generic_poker.game.game_state import GameState as GS

            # Keep folding pending players until we reach a non-pending player
            # or the hand completes
            max_iterations = 10  # safety limit
            for _ in range(max_iterations):
                if not session.game or session.game.state == GS.COMPLETE:
                    break

                folded, folded_id = session.auto_fold_pending_player()
                if not folded:
                    break

                logger.info(f"Auto-folded pending-leave player {folded_id}")

                # Advance the game if needed (fold may have completed a betting round)
                game = session.game
                if hasattr(game, "state") and game.state != GS.COMPLETE:
                    # Check if we need to advance through non-player-input steps
                    while game.state != GS.COMPLETE:
                        if game.current_step >= len(game.rules.gameplay):
                            break
                        if game.state == GS.DEALING or game.state == GS.BETTING and game.current_player is None:
                            game._next_step()
                        else:
                            break

                # Broadcast updated state
                self.broadcast_game_state_update(table_id)

                # Check if hand completed
                if session.game.state == GS.COMPLETE:
                    try:
                        hand_results = session.game.get_hand_results()
                        if hand_results:
                            from .player_action_manager import player_action_manager

                            player_action_manager._handle_hand_completion(table_id, session)
                    except Exception as hc_err:
                        logger.error(f"Failed to handle hand completion after auto-fold: {hc_err}")
                    break

        except Exception as e:
            logger.error(f"Failed to auto-fold pending players at table {table_id}: {e}")

    def broadcast_ready_status(self, table_id: str) -> None:
        """Broadcast current ready status to all table participants.

        Args:
            table_id: ID of the table
        """
        try:
            from ..services.table_access_manager import TableAccessManager

            ready_status = TableAccessManager.get_ready_status(table_id)

            self.broadcast_to_table(
                table_id,
                GameEvent.READY_STATUS_UPDATE,
                {"table_id": table_id, "ready_status": ready_status, "timestamp": datetime.utcnow().isoformat() + "Z"},
            )

        except Exception as e:
            logger.error(f"Failed to broadcast ready status: {e}")


# Global WebSocket manager instance (will be initialized in app factory)
websocket_manager: WebSocketManager | None = None


def init_websocket_manager(socketio: SocketIO) -> WebSocketManager:
    """Initialize the global WebSocket manager.

    Args:
        socketio: Flask-SocketIO instance

    Returns:
        WebSocketManager instance
    """
    global websocket_manager
    websocket_manager = WebSocketManager(socketio)
    return websocket_manager


def get_websocket_manager() -> WebSocketManager | None:
    """Get the global WebSocket manager instance.

    Returns:
        WebSocketManager instance or None if not initialized
    """
    return websocket_manager
