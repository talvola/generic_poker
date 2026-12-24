"""Routes for the poker lobby interface."""

from datetime import datetime, timedelta

from flask import Blueprint, current_app, jsonify, redirect, render_template, request, url_for
from flask_limiter.util import get_remote_address
from flask_login import current_user, login_required
from flask_socketio import emit

from ..database import db
from ..extensions import limiter
from ..models.table import PokerTable
from ..models.table_access import TableAccess
from ..models.transaction import Transaction
from ..services.table_access_manager import TableAccessManager
from ..services.table_manager import TableManager

lobby_bp = Blueprint("lobby", __name__)
table_manager = TableManager()


@lobby_bp.route("/")
def index():
    """Main lobby page."""
    from generic_poker.evaluation.evaluator import EvaluationType

    return render_template("lobby.html", evaluation_types=sorted(e.value for e in EvaluationType))


@lobby_bp.route("/api/tables")
def get_tables():
    """Get list of active tables."""
    try:
        # Get all public tables
        tables = (
            db.session.query(PokerTable)
            .filter(PokerTable.is_private == False, PokerTable.tournament_id.is_(None))
            .all()
        )

        table_list = []
        for table in tables:
            table_data = table.to_dict()
            table_list.append(table_data)

        # Get list of table IDs where current user is seated (for "Rejoin" button)
        user_tables = []
        if current_user.is_authenticated:
            user_access_records = (
                db.session.query(TableAccess)
                .filter(
                    TableAccess.user_id == current_user.id,
                    TableAccess.is_active == True,
                    TableAccess.is_spectator == False,
                )
                .all()
            )
            user_tables = [str(access.table_id) for access in user_access_records]

        return jsonify(
            {
                "success": True,
                "tables": table_list,
                "user_tables": user_tables,  # Tables where user is already seated
            }
        )

    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@lobby_bp.route("/api/tables", methods=["POST"])
@limiter.limit(
    lambda: current_app.config["RATELIMIT_TABLE_CREATE"],
    key_func=lambda: current_user.id if current_user.is_authenticated else get_remote_address(),
)
def create_table():
    """Create a new poker table."""
    try:
        # Check authentication for API calls
        if not current_user.is_authenticated:
            return jsonify({"success": False, "error": "Authentication required"}), 401

        data = request.get_json()

        # Inline custom mix (Phase 9.3): a user-authored rotation built in the lobby.
        # Validate/normalize it, then treat the table as a Limit-base mixed game
        # (per-leg NL/PL blinds are derived from the limit stakes, like HORSE/10-Game).
        custom_mix_json = None
        if data.get("custom_mix"):
            cm = data["custom_mix"]
            config_dict, err = table_manager.normalize_custom_mix(
                cm.get("display_name", ""), cm.get("rotation", []), dealers_choice=cm.get("dealers_choice", False)
            )
            if err:
                return jsonify({"success": False, "error": err}), 400
            import json as _json

            custom_mix_json = _json.dumps(config_dict)
            data["variant"] = table_manager.CUSTOM_MIX_VARIANT
            data["betting_structure"] = "limit"  # mixes store limit base stakes

        # Inline custom variant (Phase 9.5): created only from a SAVED library entry
        # (validation has a single entry point — the save endpoint). The config is
        # copied inline so deleting the library entry never affects this table.
        custom_variant_json = None
        if data.get("custom_variant_id"):
            from ..models.custom_variant import CustomVariant

            cv = (
                db.session.query(CustomVariant)
                .filter(CustomVariant.id == data["custom_variant_id"], CustomVariant.user_id == current_user.id)
                .first()
            )
            if not cv:
                return jsonify({"success": False, "error": "Custom variant not found"}), 404
            custom_variant_json = cv.config
            data["variant"] = table_manager.CUSTOM_VARIANT_VARIANT

        # Validate required fields
        required_fields = ["name", "variant", "betting_structure", "max_players", "stakes"]
        for field in required_fields:
            if field not in data:
                return jsonify({"success": False, "error": f"Missing required field: {field}"}), 400

        # Validate stakes
        stakes = data["stakes"]
        betting_structure = data["betting_structure"]

        if betting_structure == "limit":
            if "small_bet" not in stakes or "big_bet" not in stakes:
                return jsonify({"success": False, "error": "Limit games require small_bet and big_bet"}), 400
        else:
            if "small_blind" not in stakes or "big_blind" not in stakes:
                return jsonify({"success": False, "error": "Blind games require small_blind and big_blind"}), 400

        # Ante and who posts it (#52). Both travel with the stakes.
        ante = stakes.get("ante", 0)
        if isinstance(ante, bool) or not isinstance(ante, int | float) or ante < 0:
            return jsonify({"success": False, "error": "Ante must be zero or more"}), 400
        if "ante_style" in stakes and stakes["ante_style"] not in ("big_blind", "traditional"):
            return jsonify({"success": False, "error": "Ante style must be big_blind or traditional"}), 400

        # Create table config object
        from generic_poker.game.betting import BettingStructure

        from ..models.table_config import TableConfig

        # Convert betting structure string to enum
        betting_structure_map = {
            "no-limit": BettingStructure.NO_LIMIT,
            "pot-limit": BettingStructure.POT_LIMIT,
            "limit": BettingStructure.LIMIT,
        }

        betting_structure_enum = betting_structure_map.get(data["betting_structure"])
        if not betting_structure_enum:
            return jsonify({"success": False, "error": f"Invalid betting structure: {data['betting_structure']}"}), 400

        # Betting caps (BACKLOG 6.2.13), only the one relevant to the structure.
        raise_cap_override = None
        hand_cap_bb = None
        if data["betting_structure"] == "limit":
            raw = data.get("raise_cap_override")
            if raw not in (None, "", "standard"):
                # "unlimited" -> 0; otherwise an integer raise count.
                raise_cap_override = 0 if str(raw) == "unlimited" else int(raw)
        else:  # no-limit / pot-limit
            raw = data.get("hand_cap_bb")
            if raw not in (None, "", "0", 0):
                hand_cap_bb = int(raw)
                if hand_cap_bb <= 0:
                    hand_cap_bb = None

        # Create table config
        config = TableConfig(
            name=data["name"],
            variant=data["variant"],
            betting_structure=betting_structure_enum,
            stakes=stakes,
            max_players=data["max_players"],
            is_private=data.get("is_private", False),
            password=data.get("password") if data.get("is_private") else None,
            allow_bots=data.get("allow_bots", False),
            raise_cap_override=raise_cap_override,
            hand_cap_bb=hand_cap_bb,
            custom_mix_config=custom_mix_json,
            custom_variant_config=custom_variant_json,
        )

        # Create table using table manager
        table = table_manager.create_table(current_user.id, config)

        if table:
            # Mark as mixed game if applicable
            if table_manager.is_mixed_game(data["variant"]):
                table.is_mixed_game = True
                db.session.commit()
            return jsonify({"success": True, "table_id": table.id, "message": "Table created successfully"})
        else:
            return jsonify({"success": False, "error": "Failed to create table"}), 500

    except Exception as e:
        current_app.logger.error(f"Failed to create table: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


# --- Custom mix library (Phase 9.3): user-saved mixed-game rotations -----------------


@lobby_bp.route("/api/custom-mixes", methods=["GET"])
@login_required
def list_custom_mixes():
    """List the current user's saved custom mixes."""
    from ..models.custom_mix import CustomMix

    mixes = (
        db.session.query(CustomMix)
        .filter(CustomMix.user_id == current_user.id)
        .order_by(CustomMix.created_at.desc())
        .all()
    )
    return jsonify({"success": True, "mixes": [m.to_dict() for m in mixes]})


@lobby_bp.route("/api/custom-mixes", methods=["POST"])
@login_required
def save_custom_mix():
    """Save a custom mix to the current user's library (validated + normalized)."""
    from ..models.custom_mix import CustomMix

    data = request.get_json() or {}
    display_name = (data.get("display_name") or "").strip()
    config_dict, err = table_manager.normalize_custom_mix(display_name, data.get("rotation", []))
    if err:
        return jsonify({"success": False, "error": err}), 400

    existing = (
        db.session.query(CustomMix)
        .filter(CustomMix.user_id == current_user.id, CustomMix.display_name == display_name)
        .first()
    )
    import json as _json

    rotation_json = _json.dumps(config_dict)
    if existing:
        existing.rotation = rotation_json  # overwrite same-named mix
        mix = existing
    else:
        mix = CustomMix(user_id=current_user.id, display_name=display_name, rotation=rotation_json)
        db.session.add(mix)
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Failed to save custom mix: {e}")
        return jsonify({"success": False, "error": "Could not save mix"}), 500
    return jsonify({"success": True, "mix": mix.to_dict()})


@lobby_bp.route("/api/custom-mixes/<mix_id>", methods=["DELETE"])
@login_required
def delete_custom_mix(mix_id):
    """Delete one of the current user's saved mixes (tables keep their inline copy)."""
    from ..models.custom_mix import CustomMix

    mix = db.session.query(CustomMix).filter(CustomMix.id == mix_id, CustomMix.user_id == current_user.id).first()
    if not mix:
        return jsonify({"success": False, "error": "Mix not found"}), 404
    db.session.delete(mix)
    db.session.commit()
    return jsonify({"success": True})


# --- Custom variant library (Phase 9.5): user-authored game configs -----------------

MAX_CUSTOM_VARIANTS_PER_USER = 50


@lobby_bp.route("/api/custom-variants", methods=["GET"])
@login_required
def list_custom_variants():
    """List the current user's saved custom variants."""
    from ..models.custom_variant import CustomVariant

    variants = (
        db.session.query(CustomVariant)
        .filter(CustomVariant.user_id == current_user.id)
        .order_by(CustomVariant.created_at.desc())
        .all()
    )
    return jsonify({"success": True, "variants": [v.to_dict() for v in variants]})


@lobby_bp.route("/api/custom-variants/validate", methods=["POST"])
@login_required
@limiter.limit(
    "30 per minute", key_func=lambda: current_user.id if current_user.is_authenticated else get_remote_address()
)
def validate_custom_variant_endpoint():
    """Validate a candidate config without saving (live editor feedback).

    Body: {"config": {...}, "smoke": bool}. Smoke-play (in-memory bot hands)
    only runs when requested — the debounced editor check sends smoke=false.
    """
    from ..services.variant_authoring import validate_custom_variant

    data = request.get_json() or {}
    config = data.get("config")
    if not isinstance(config, dict):
        return jsonify({"success": False, "error": "Body must include a 'config' object"}), 400

    ok, errors, warnings = validate_custom_variant(config, run_smoke=bool(data.get("smoke", True)))
    return jsonify({"success": True, "valid": ok, "errors": [e.to_dict() for e in errors], "warnings": warnings})


@lobby_bp.route("/api/custom-variants", methods=["POST"])
@login_required
def save_custom_variant():
    """Save a custom variant to the current user's library (full validation, smoke on)."""
    from ..models.custom_variant import CustomVariant
    from ..services.variant_authoring import validate_custom_variant

    data = request.get_json() or {}
    display_name = (data.get("display_name") or "").strip()
    config = data.get("config")
    if not display_name:
        return jsonify({"success": False, "error": "Variant needs a name"}), 400
    if not isinstance(config, dict):
        return jsonify({"success": False, "error": "Body must include a 'config' object"}), 400

    # The name field is authoritative — the stored config always matches it.
    config["game"] = display_name

    ok, errors, warnings = validate_custom_variant(config, run_smoke=True)
    if not ok:
        return (
            jsonify({"success": False, "error": "Validation failed", "errors": [e.to_dict() for e in errors]}),
            400,
        )

    import json as _json

    config_json = _json.dumps(config)
    existing = (
        db.session.query(CustomVariant)
        .filter(CustomVariant.user_id == current_user.id, CustomVariant.display_name == display_name)
        .first()
    )
    if existing:
        existing.config = config_json  # overwrite same-named variant
        existing.base_variant = data.get("base_variant") or existing.base_variant
        variant = existing
    else:
        count = db.session.query(CustomVariant).filter(CustomVariant.user_id == current_user.id).count()
        if count >= MAX_CUSTOM_VARIANTS_PER_USER:
            return jsonify({"success": False, "error": "Variant library is full (50 max)"}), 400
        variant = CustomVariant(
            user_id=current_user.id,
            display_name=display_name,
            base_variant=data.get("base_variant"),
            config=config_json,
        )
        db.session.add(variant)
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Failed to save custom variant: {e}")
        return jsonify({"success": False, "error": "Could not save variant"}), 500
    return jsonify({"success": True, "variant": variant.to_dict(), "warnings": warnings})


@lobby_bp.route("/api/custom-variants/<variant_id>", methods=["DELETE"])
@login_required
def delete_custom_variant(variant_id):
    """Delete one of the current user's saved variants (tables keep their inline copy)."""
    from ..models.custom_variant import CustomVariant

    variant = (
        db.session.query(CustomVariant)
        .filter(CustomVariant.id == variant_id, CustomVariant.user_id == current_user.id)
        .first()
    )
    if not variant:
        return jsonify({"success": False, "error": "Variant not found"}), 404
    db.session.delete(variant)
    db.session.commit()
    return jsonify({"success": True})


@lobby_bp.route("/api/tables/<table_id>/seats")
def get_table_seats(table_id):
    """Get seat information for a table."""
    try:
        import traceback

        # Get table
        table = db.session.query(PokerTable).filter(PokerTable.id == table_id).first()

        if not table:
            return jsonify({"success": False, "error": "Table not found"}), 404

        # Get all access records for this table (active players)
        access_records = (
            db.session.query(TableAccess)
            .filter(TableAccess.table_id == table_id, TableAccess.is_active == True, TableAccess.is_spectator == False)
            .all()
        )

        # Create a map of seat_number -> access record
        occupied_seats = {}
        for access in access_records:
            if access.seat_number is not None:
                occupied_seats[access.seat_number] = access

        # Bots live only in the in-memory game session (no TableAccess rows).
        # They yield their seat to a joining human, so bot seats stay joinable
        # but are shown as bot-held rather than empty (GitHub #3).
        bot_seats = TableAccessManager.get_bot_seats(table_id)

        # Build seats array
        seats = []
        for seat_num in range(1, table.max_players + 1):
            if seat_num in occupied_seats:
                access = occupied_seats[seat_num]
                seats.append(
                    {
                        "seat_number": seat_num,
                        "is_available": False,
                        "player": {"username": access.user.username, "stack": access.current_stack},
                    }
                )
            elif seat_num in bot_seats:
                bot = bot_seats[seat_num]
                seats.append(
                    {
                        "seat_number": seat_num,
                        "is_available": True,
                        "player": {"username": bot["username"], "stack": bot["stack"], "is_bot": True},
                    }
                )
            else:
                seats.append({"seat_number": seat_num, "is_available": True, "player": None})

        # Count active players
        current_players = len(access_records)

        return jsonify(
            {
                "success": True,
                "current_players": current_players,
                "max_players": table.max_players,
                "minimum_buyin": table.get_minimum_buyin(),
                "maximum_buyin": table.get_maximum_buyin(),
                "seats": seats,
            }
        )

    except Exception as e:
        import logging
        import traceback

        logger = logging.getLogger(__name__)
        logger.error(f"Error in get_table_seats: {str(e)}")
        logger.error(traceback.format_exc())
        return jsonify({"success": False, "error": str(e)}), 500


@lobby_bp.route("/api/tables/<table_id>/join", methods=["POST"])
@login_required
def join_table(table_id):
    """Join a poker table."""
    try:
        # Get request data
        data = request.get_json() or {}

        # Get table
        table = db.session.query(PokerTable).filter(PokerTable.id == table_id).first()

        if not table:
            return jsonify({"success": False, "error": "Table not found"}), 404

        # Check if table is private
        if table.is_private:
            return jsonify({"success": False, "error": "Cannot join private table without invite code"}), 403

        # Check if table is full
        active_players = sum(1 for access in table.access_records if access.is_active and not access.is_spectator)

        if active_players >= table.max_players:
            return jsonify({"success": False, "error": "Table is full"}), 400

        # Get buy-in amount (default to minimum if not specified)
        buy_in_amount = data.get("buy_in_amount", table.get_minimum_buyin())

        # Get seat number if specified (None for auto-assign)
        seat_number = data.get("seat_number")

        # Validate buy-in amount
        if buy_in_amount < table.get_minimum_buyin():
            return jsonify({"success": False, "error": f"Buy-in must be at least ${table.get_minimum_buyin()}"}), 400

        if buy_in_amount > table.get_maximum_buyin():
            return jsonify({"success": False, "error": f"Buy-in cannot exceed ${table.get_maximum_buyin()}"}), 400

        # Check if user has sufficient bankroll
        if current_user.bankroll < buy_in_amount:
            return jsonify(
                {"success": False, "error": f"Insufficient bankroll. You have ${current_user.bankroll}"}
            ), 400

        # Join table using table access manager
        success, message, access = TableAccessManager.join_table(
            user_id=current_user.id, table_id=table_id, buy_in_amount=buy_in_amount, seat_number=seat_number
        )

        if success:
            return jsonify({"success": True, "table_id": table_id, "message": "Joined table successfully"})
        else:
            return jsonify({"success": False, "error": message}), 400

    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@lobby_bp.route("/api/tables/<table_id>/rebuy", methods=["POST"])
@login_required
def rebuy_at_table(table_id):
    """Add chips to your stack from your bankroll (between hands, e.g. after busting)."""
    data = request.get_json() or {}
    amount = data.get("amount")
    if not isinstance(amount, int):
        return jsonify({"success": False, "error": "amount (integer) required"}), 400
    success, message, new_stack = TableAccessManager.rebuy(current_user.id, table_id, amount)
    if not success:
        return jsonify({"success": False, "error": message}), 400

    from ..services.websocket_manager import get_websocket_manager

    ws_manager = get_websocket_manager()
    if ws_manager:
        ws_manager.broadcast_game_state_update(table_id)
        ws_manager.broadcast_to_table(
            table_id,
            "ready_status_update",
            {"table_id": table_id, "ready_status": TableAccessManager.get_ready_status(table_id)},
        )
    return jsonify({"success": True, "stack": new_stack, "bankroll": current_user.bankroll})


def _reload_status(user):
    """Whether the user may reload their play-money bankroll right now."""
    threshold = current_app.config.get("BANKROLL_RELOAD_THRESHOLD", 50)
    reload_to = current_app.config.get("DEFAULT_BANKROLL", 1000)
    cooldown = timedelta(hours=current_app.config.get("BANKROLL_RELOAD_COOLDOWN_HOURS", 24))
    last = (
        db.session.query(Transaction)
        .filter(Transaction.user_id == user.id, Transaction.transaction_type == Transaction.TYPE_BONUS)
        .order_by(Transaction.created_at.desc())
        .first()
    )
    next_at = last.created_at + cooldown if last else None
    on_cooldown = bool(next_at and next_at > datetime.utcnow())
    return {
        "bankroll": user.bankroll,
        "threshold": threshold,
        "reload_to": reload_to,
        "eligible": user.bankroll < threshold and user.bankroll < reload_to and not on_cooldown,
        "next_eligible_at": next_at.isoformat() + "Z" if on_cooldown else None,
    }


@lobby_bp.route("/api/bankroll/reload-status", methods=["GET"])
@login_required
def bankroll_reload_status():
    return jsonify({"success": True, **_reload_status(current_user)})


@lobby_bp.route("/api/bankroll/reload", methods=["POST"])
@login_required
def bankroll_reload():
    """Top a nearly-broke play-money bankroll back up to the starting amount (GitHub #10)."""
    status = _reload_status(current_user)
    if not status["eligible"]:
        if status["next_eligible_at"]:
            msg = "You already reloaded recently. Try again later."
        else:
            msg = f"Reload is available once your bankroll drops below ${status['threshold']}"
        return jsonify({"success": False, "error": msg, **status}), 400
    amount = status["reload_to"] - current_user.bankroll
    current_user.update_bankroll(amount)
    db.session.add(
        Transaction(
            user_id=current_user.id,
            amount=amount,
            transaction_type=Transaction.TYPE_BONUS,
            description="Play-money reload",
        )
    )
    db.session.commit()
    return jsonify({"success": True, "bankroll": current_user.bankroll, "amount": amount})


@lobby_bp.route("/api/tables/<table_id>/leave", methods=["POST"])
@login_required
def leave_table_http(table_id):
    """Leave a table from the lobby (cash out + free the seat).

    Reuses the same logic as the in-table leave: if a hand is in progress the
    player is folded and removed after it completes; otherwise they're removed
    immediately. Lets a tester drop seats without opening each table.
    """
    try:
        access = (
            db.session.query(TableAccess)
            .filter(
                TableAccess.table_id == table_id,
                TableAccess.user_id == current_user.id,
                TableAccess.is_active == True,
            )
            .first()
        )
        if not access:
            return jsonify({"success": False, "error": "You are not seated at this table"}), 400

        from ..services.websocket_manager import get_websocket_manager

        ws_manager = get_websocket_manager()
        if not ws_manager:
            # Fall back to a plain DB cash-out if the socket layer isn't available.
            success, message = TableAccessManager.leave_table(current_user.id, table_id)
        else:
            success, message = ws_manager.perform_leave(current_user.id, current_user.username, table_id)

        if success:
            return jsonify({"success": True, "message": "Left table"})
        return jsonify({"success": False, "error": message}), 400

    except Exception as e:
        current_app.logger.error(f"Failed to leave table {table_id}: {e}", exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@lobby_bp.route("/api/tables/private/join", methods=["POST"])
@login_required
def join_private_table():
    """Join a private table using invite code."""
    try:
        data = request.get_json()
        invite_code = data.get("invite_code")
        password = data.get("password")

        if not invite_code:
            return jsonify({"success": False, "error": "Invite code required"}), 400

        # Find table by invite code
        table = (
            db.session.query(PokerTable)
            .filter(PokerTable.invite_code == invite_code.upper(), PokerTable.is_private == True)
            .first()
        )

        if not table:
            return jsonify({"success": False, "error": "Invalid invite code"}), 404

        # Check password if required
        if table.password_hash and not table.check_password(password or ""):
            return jsonify({"success": False, "error": "Incorrect password"}), 403

        # Check if table is full
        active_players = sum(1 for access in table.access_records if access.is_active and not access.is_spectator)

        if active_players >= table.max_players:
            return jsonify({"success": False, "error": "Table is full"}), 400

        # Get buy-in amount (default to minimum if not specified)
        buy_in_amount = data.get("buy_in_amount", table.get_minimum_buyin())

        # Get seat number if specified (None for auto-assign)
        seat_number = data.get("seat_number")

        # Validate buy-in amount
        if buy_in_amount < table.get_minimum_buyin():
            return jsonify({"success": False, "error": f"Buy-in must be at least ${table.get_minimum_buyin()}"}), 400

        if buy_in_amount > table.get_maximum_buyin():
            return jsonify({"success": False, "error": f"Buy-in cannot exceed ${table.get_maximum_buyin()}"}), 400

        # Check if user has sufficient bankroll
        if current_user.bankroll < buy_in_amount:
            return jsonify(
                {"success": False, "error": f"Insufficient bankroll. You have ${current_user.bankroll}"}
            ), 400

        # Join table using table access manager
        success, message, access = TableAccessManager.join_table(
            user_id=current_user.id,
            table_id=table.id,
            buy_in_amount=buy_in_amount,
            invite_code=invite_code,
            password=password,
            seat_number=seat_number,
        )

        if success:
            return jsonify({"success": True, "table_id": table.id, "message": "Joined private table successfully"})
        else:
            return jsonify({"success": False, "error": message}), 400

    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@lobby_bp.route("/api/tables/<table_id>/spectate", methods=["POST"])
@login_required
def spectate_table(table_id):
    """Join a table as spectator."""
    try:
        # Get table
        table = db.session.query(PokerTable).filter(PokerTable.id == table_id).first()

        if not table:
            return jsonify({"success": False, "error": "Table not found"}), 404

        # Private tables require invite code for spectating too
        if table.is_private:
            return jsonify({"success": False, "error": "Cannot spectate private table without invite code"}), 403

        # Join as spectator using table access manager
        success, message, access = TableAccessManager.join_table(
            user_id=current_user.id, table_id=table_id, buy_in_amount=0, as_spectator=True
        )

        if success:
            return jsonify({"success": True, "table_id": table_id, "message": "Joined as spectator successfully"})
        else:
            return jsonify({"success": False, "error": message}), 400

    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@lobby_bp.route("/table/<table_id>")
@login_required
def table_view(table_id):
    """View a specific table (game interface)."""
    # Get table
    table = db.session.query(PokerTable).filter(PokerTable.id == table_id).first()

    if not table:
        return redirect(url_for("lobby.index"))

    # Check if user has access to this table
    user_access = None
    for access in table.access_records:
        if access.user_id == current_user.id and access.is_active:
            user_access = access
            break

    # Tournaments are public: anyone logged in may watch a tournament table
    # (the state view hides every hole card from a viewer who is not seated).
    if not user_access and not table.tournament_id:
        # User doesn't have access, redirect to lobby
        return redirect(url_for("lobby.index"))

    # Build table data dict for template
    # Count active players
    active_players = sum(1 for access in table.access_records if access.is_active and not access.is_spectator)

    # Build players dict keyed by seat number
    players = {}
    for access in table.access_records:
        if access.is_active and not access.is_spectator and access.seat_number:
            players[access.seat_number] = {
                "user_id": access.user_id,
                "username": access.user.username,
                "stack": access.current_stack,
                "seat_number": access.seat_number,
            }

    table_data = {
        "id": table.id,
        "name": table.name,
        "variant": table.variant,
        "variant_display": table.variant_display_name(),
        "betting_structure": table.betting_structure,
        "max_players": table.max_players,
        "current_players": active_players,
        "players": players,
        "allow_bots": table.allow_bots,
        "creator_id": table.creator_id,
        "tournament_id": table.tournament_id,
        "minimum_buyin": table.get_minimum_buyin(),
        "maximum_buyin": table.get_maximum_buyin(),
        "get_stakes": table.get_stakes,  # Pass the method for template to call
    }

    # Render the game interface
    action_timeout_enabled = current_app.config.get("ACTION_TIMEOUT_ENABLED", True)
    return render_template(
        "table.html", table=table_data, user_access=user_access, action_timeout_enabled=action_timeout_enabled
    )


# WebSocket events for lobby
def register_lobby_socket_events(socketio):
    """Register WebSocket events for lobby functionality."""

    @socketio.on("get_table_list")
    def handle_get_table_list(data=None):
        """Send list of active tables."""
        try:
            # Get all public tables
            tables = db.session.query(PokerTable).filter(PokerTable.is_private == False).all()

            table_list = []
            for table in tables:
                table_data = table.to_dict()
                table_list.append(table_data)

            # Get list of table IDs where current user is seated (for "Rejoin" button)
            user_tables = []
            if current_user.is_authenticated:
                user_access_records = (
                    db.session.query(TableAccess)
                    .filter(
                        TableAccess.user_id == current_user.id,
                        TableAccess.is_active == True,
                        TableAccess.is_spectator == False,
                    )
                    .all()
                )
                user_tables = [str(access.table_id) for access in user_access_records]

            emit("table_list", {"tables": table_list, "user_tables": user_tables})

        except Exception as e:
            emit("error", {"message": f"Failed to get table list: {str(e)}"})

    @socketio.on("join_table")
    def handle_join_table(data):
        """Handle joining a table via WebSocket."""
        try:
            if not current_user.is_authenticated:
                emit("error", {"message": "Authentication required"})
                return

            table_id = data.get("table_id")
            if not table_id:
                emit("error", {"message": "Table ID required"})
                return

            # Get table
            table = db.session.query(PokerTable).filter(PokerTable.id == table_id).first()

            if not table:
                emit("error", {"message": "Table not found"})
                return

            # Check if table is private
            if table.is_private:
                emit("error", {"message": "Cannot join private table without invite code"})
                return

            # Get buy-in amount (default to minimum if not specified)
            buy_in_amount = data.get("buy_in_amount", table.get_minimum_buyin())
            seat_number = data.get("seat_number")

            # Validate buy-in amount
            if buy_in_amount < table.get_minimum_buyin():
                emit("error", {"message": f"Buy-in must be at least ${table.get_minimum_buyin()}"})
                return
            if buy_in_amount > table.get_maximum_buyin():
                emit("error", {"message": f"Buy-in cannot exceed ${table.get_maximum_buyin()}"})
                return
            if current_user.bankroll < buy_in_amount:
                emit("error", {"message": f"Insufficient bankroll. You have ${current_user.bankroll}"})
                return

            # Join table using table access manager
            success, message, access = TableAccessManager.join_table(
                user_id=current_user.id, table_id=table_id, buy_in_amount=buy_in_amount, seat_number=seat_number
            )

            if success:
                emit("table_joined", {"table_id": table_id, "message": "Joined table successfully"})

                # Broadcast table update to all lobby users so they see updated player count
                table = db.session.query(PokerTable).filter(PokerTable.id == table_id).first()
                if table:
                    socketio.emit("table_updated", {"table": table.to_dict(), "action": "player_joined"})
            else:
                emit("error", {"message": message})

        except Exception as e:
            emit("error", {"message": f"Failed to join table: {str(e)}"})

    @socketio.on("join_private_table")
    def handle_join_private_table(data):
        """Handle joining a private table via WebSocket."""
        try:
            if not current_user.is_authenticated:
                emit("error", {"message": "Authentication required"})
                return

            invite_code = data.get("invite_code")
            password = data.get("password")

            if not invite_code:
                emit("error", {"message": "Invite code required"})
                return

            # Find table by invite code
            table = (
                db.session.query(PokerTable)
                .filter(PokerTable.invite_code == invite_code.upper(), PokerTable.is_private == True)
                .first()
            )

            if not table:
                emit("error", {"message": "Invalid invite code"})
                return

            # Check password if required
            if table.password_hash and not table.check_password(password or ""):
                emit("error", {"message": "Incorrect password"})
                return

            # Get buy-in amount (default to minimum if not specified)
            buy_in_amount = data.get("buy_in_amount", table.get_minimum_buyin())
            seat_number = data.get("seat_number")

            # Validate buy-in amount
            if buy_in_amount < table.get_minimum_buyin():
                emit("error", {"message": f"Buy-in must be at least ${table.get_minimum_buyin()}"})
                return
            if buy_in_amount > table.get_maximum_buyin():
                emit("error", {"message": f"Buy-in cannot exceed ${table.get_maximum_buyin()}"})
                return
            if current_user.bankroll < buy_in_amount:
                emit("error", {"message": f"Insufficient bankroll. You have ${current_user.bankroll}"})
                return

            # Join table using table access manager
            success, message, access = TableAccessManager.join_table(
                user_id=current_user.id, table_id=table.id, buy_in_amount=buy_in_amount, seat_number=seat_number
            )

            if success:
                emit("table_joined", {"table_id": table.id, "message": "Joined private table successfully"})
            else:
                emit("error", {"message": message})

        except Exception as e:
            emit("error", {"message": f"Failed to join private table: {str(e)}"})

    @socketio.on("spectate_table")
    def handle_spectate_table(data):
        """Handle spectating a table via WebSocket."""
        try:
            if not current_user.is_authenticated:
                emit("error", {"message": "Authentication required"})
                return

            table_id = data.get("table_id")
            if not table_id:
                emit("error", {"message": "Table ID required"})
                return

            # Get table
            table = db.session.query(PokerTable).filter(PokerTable.id == table_id).first()

            if not table:
                emit("error", {"message": "Table not found"})
                return

            # Join as spectator using table access manager
            success, message, access = TableAccessManager.join_table(
                user_id=current_user.id, table_id=table_id, buy_in_amount=0, as_spectator=True
            )

            if success:
                emit("table_joined", {"table_id": table_id, "message": "Joined as spectator successfully"})
            else:
                emit("error", {"message": message})

        except Exception as e:
            emit("error", {"message": f"Failed to spectate table: {str(e)}"})
