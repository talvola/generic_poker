"""Table management service for the online poker platform."""

from pathlib import Path
from typing import Any

from flask import current_app

from generic_poker.config.loader import GameActionType, GameRules
from generic_poker.config.mixed_game_loader import MixedGameConfig
from generic_poker.game.betting import BettingStructure

from ..database import db
from ..models.table import PokerTable
from ..models.table_config import TableConfig
from ..services.user_manager import UserManager


class TableValidationError(Exception):
    """Exception raised for table validation errors."""

    pass


class TableNotFoundError(Exception):
    """Exception raised when table is not found."""

    pass


# Host powers (kick, close, transfer, settings) stop at a tournament table: the
# creator is one entrant among equals once buy-ins are in.
TOURNAMENT_TABLE_ERROR = "This table belongs to a tournament and is run by the tournament, not its creator"


class TableManager:
    """Service class for managing poker tables."""

    # Cache for loaded game rules to avoid repeated file I/O
    _rules_cache: dict[str, GameRules] = {}

    # Cache for loaded mixed game configs
    _mixed_game_cache: dict[str, MixedGameConfig] = {}

    # Actions not yet supported in the online platform — all actions now supported
    UNSUPPORTED_ACTIONS = set()

    @staticmethod
    def get_available_variants(include_disabled: bool = False) -> list[dict[str, Any]]:
        """Get list of all available poker variants.

        Filters out variants that use unsupported actions (expose, pass,
        declare, separate, choose).

        Args:
            include_disabled: If True, include disabled variants in results

        Returns:
            List of variant dictionaries with name, display_name, category,
            min_players, max_players, and supported betting structures
        """
        variants = []
        config_dir = Path("data/game_configs")

        if not config_dir.exists():
            return variants

        for config_file in config_dir.glob("*.json"):
            try:
                # Load game rules from cache or file
                variant_name = config_file.stem
                if variant_name not in TableManager._rules_cache:
                    rules = GameRules.from_file(config_file)
                    TableManager._rules_cache[variant_name] = rules
                else:
                    rules = TableManager._rules_cache[variant_name]

                # Skip variants with unsupported actions
                if TableManager.find_unsupported_action(rules) is not None:
                    continue

                # Convert betting structures to string values
                supported_structures = [structure.value for structure in rules.betting_structures]

                display_name = rules.game
                category = rules.category or "Other"

                variant_info = {
                    "name": variant_name,
                    "display_name": display_name,
                    "category": category,
                    "min_players": rules.min_players,
                    "max_players": rules.max_players,
                    "betting_structures": supported_structures,
                    "deck_type": rules.deck_type,
                    "forced_bet_style": rules.forced_bets.style,
                }
                variants.append(variant_info)

            except Exception as e:
                # Log error but continue with other variants
                current_app.logger.warning(f"Failed to load variant {config_file.stem}: {e}")
                continue

        # Filter out disabled variants (unless caller wants all)
        if not include_disabled:
            try:
                from ..models.disabled_variant import DisabledVariant

                disabled = {dv.variant_name for dv in db.session.query(DisabledVariant.variant_name).all()}
                variants = [v for v in variants if v["name"] not in disabled]
            except Exception as e:
                current_app.logger.debug(f"Skipping disabled variant filter: {e}")

        # Sort variants alphabetically by display name
        variants.sort(key=lambda x: x["display_name"])
        return variants

    @staticmethod
    def find_unsupported_action(rules: GameRules) -> GameActionType | None:
        """First gameplay action (incl. grouped sub-actions) not supported online.

        Returns None when every action in the config is playable on the platform.
        """
        for step in rules.gameplay:
            if step.action_type in TableManager.UNSUPPORTED_ACTIONS:
                return step.action_type
            # Also check sub-actions in grouped steps
            if step.action_type == GameActionType.GROUPED and isinstance(step.action_config, list):
                for sub_action in step.action_config:
                    for key in sub_action:
                        if key == "name":
                            continue
                        try:
                            sub_type = GameActionType[key.upper()]
                        except KeyError:
                            continue
                        if sub_type in TableManager.UNSUPPORTED_ACTIONS:
                            return sub_type
        return None

    @staticmethod
    def get_variant_rules(variant_name: str) -> GameRules | None:
        """Get game rules for a specific variant.

        Args:
            variant_name: Name of the poker variant

        Returns:
            GameRules object or None if variant not found
        """
        if variant_name in TableManager._rules_cache:
            return TableManager._rules_cache[variant_name]

        config_file = Path(f"data/game_configs/{variant_name}.json")
        if not config_file.exists():
            return None

        try:
            rules = GameRules.from_file(config_file)
            TableManager._rules_cache[variant_name] = rules
            return rules
        except Exception as e:
            current_app.logger.error(f"Failed to load rules for variant {variant_name}: {e}")
            return None

    @staticmethod
    def get_mixed_game_config(name: str) -> MixedGameConfig | None:
        """Get a mixed game rotation config by name.

        Args:
            name: Config name (e.g. "horse", "8_game_mix")

        Returns:
            MixedGameConfig or None if not found
        """
        if name in TableManager._mixed_game_cache:
            return TableManager._mixed_game_cache[name]

        config_file = Path(f"data/mixed_game_configs/{name}.json")
        if not config_file.exists():
            return None

        try:
            config = MixedGameConfig.from_file(config_file)
            TableManager._mixed_game_cache[name] = config
            return config
        except Exception as e:
            current_app.logger.error(f"Failed to load mixed game config {name}: {e}")
            return None

    @staticmethod
    def get_available_mixed_games() -> list[dict[str, Any]]:
        """Get list of available mixed game rotations.

        Returns:
            List of mixed game info dicts with name, display_name, etc.
        """
        mixed_games = []
        config_dir = Path("data/mixed_game_configs")

        if not config_dir.exists():
            return mixed_games

        for config_file in config_dir.glob("*.json"):
            try:
                name = config_file.stem
                config = TableManager.get_mixed_game_config(name)
                if config:
                    # Build rotation display names
                    rotation_display = []
                    for v in config.rotation:
                        rules = TableManager.get_variant_rules(v.variant)
                        display = rules.game if rules else v.variant
                        rotation_display.append(display)

                    mixed_games.append(
                        {
                            "name": config.name,
                            "display_name": config.display_name,
                            "category": "Mixed",
                            "min_players": config.min_players,
                            "max_players": config.max_players,
                            "betting_structures": config.betting_structures,
                            "is_mixed": True,
                            "rotation": rotation_display,
                            "rotation_letters": [v.letter for v in config.rotation],
                        }
                    )
            except Exception as e:
                current_app.logger.warning(f"Failed to load mixed game {config_file.stem}: {e}")
                continue

        mixed_games.sort(key=lambda x: x["display_name"])
        return mixed_games

    @staticmethod
    def is_mixed_game(variant_name: str) -> bool:
        """Check if a variant name refers to a mixed game config."""
        return Path(f"data/mixed_game_configs/{variant_name}.json").exists()

    # Sentinel variant name stored on tables that use an inline (user-authored) mix.
    CUSTOM_MIX_VARIANT = "custom_mix"

    # Sentinel variant name stored on tables that use an inline (user-authored) variant.
    # Never resolved against the filesystem, so a custom variant can shadow an official
    # stem name without ambiguity or path lookups.
    CUSTOM_VARIANT_VARIANT = "custom_variant"

    # Parsed rules for tables with an inline custom variant, keyed by table id.
    # Safe to cache: the inline config is immutable after creation (copy-on-create).
    _custom_variant_rules_cache: dict[str, GameRules] = {}

    @staticmethod
    def get_table_variant_rules(table: PokerTable) -> GameRules | None:
        """Resolve rules for a table: inline custom-variant JSON first, else file-based."""
        raw = getattr(table, "custom_variant_config", None)
        if table.variant == TableManager.CUSTOM_VARIANT_VARIANT and raw:
            cached = TableManager._custom_variant_rules_cache.get(table.id)
            if cached:
                return cached
            try:
                rules = GameRules.from_json(raw)
            except Exception as e:
                current_app.logger.error(f"Failed to parse custom variant for table {table.id}: {e}")
                return None
            TableManager._custom_variant_rules_cache[table.id] = rules
            return rules
        return TableManager.get_variant_rules(table.variant)

    @staticmethod
    def normalize_custom_mix(
        display_name: str, rotation: list[dict[str, Any]], dealers_choice: bool = False
    ) -> tuple[dict | None, str | None]:
        """Validate + normalize a user-authored mix into ``MixedGameConfig`` JSON.

        ``rotation`` is a list of ``{"variant", "bettingStructure", "letter"?}`` dicts.
        Each leg's variant must exist and must support the requested betting structure.
        Letters are auto-derived (and de-duplicated) from the variant name when absent.
        When ``dealers_choice`` is set the rotation is treated as an *allowed menu*
        (button player picks each orbit) rather than a fixed cycle.

        Returns ``(config_dict, None)`` on success — the dict is in the shape
        ``MixedGameConfig.from_dict`` accepts — or ``(None, error_message)`` on failure.
        """
        display_name = (display_name or "").strip()
        if not display_name:
            return None, "Mix needs a name"
        if not isinstance(rotation, list) or len(rotation) < 2:
            return None, "A mix needs at least 2 games"

        used_letters: set[str] = set()
        norm_rotation: list[dict[str, str]] = []
        min_players = 2
        max_players = 9
        for i, leg in enumerate(rotation):
            variant = (leg.get("variant") or "").strip()
            structure = (leg.get("bettingStructure") or "").strip()
            if not variant:
                return None, f"Game #{i + 1} is missing a variant"
            rules = TableManager.get_variant_rules(variant)
            if not rules:
                return None, f"Unknown variant: {variant}"
            supported = [s.value for s in rules.betting_structures]
            if structure not in supported:
                return None, f"{rules.game} does not support {structure or '(none)'} (allowed: {', '.join(supported)})"

            # Tighten player bounds to the most restrictive leg.
            min_players = max(min_players, rules.min_players)
            max_players = min(max_players, rules.max_players)

            # Auto-derive a unique display letter when not supplied.
            letter = (leg.get("letter") or "").strip().upper()
            if not letter:
                base = next((c for c in rules.game.upper() if c.isalpha()), "?")
                letter = base
                suffix = 2
                while letter in used_letters:
                    letter = f"{base}{suffix}"
                    suffix += 1
            used_letters.add(letter)
            norm_rotation.append({"variant": variant, "bettingStructure": structure, "letter": letter})

        if min_players > max_players:
            return None, "Selected games have incompatible player counts"

        # bettingStructures is the union of leg structures (for lobby display/filtering).
        structures = list(dict.fromkeys(leg["bettingStructure"] for leg in norm_rotation))
        config = {
            "name": TableManager.CUSTOM_MIX_VARIANT,
            "displayName": display_name,
            "category": "Mixed",
            "rotationType": "orbit",
            "minPlayers": min_players,
            "maxPlayers": max_players,
            "bettingStructures": structures,
            "dealersChoice": bool(dealers_choice),
            "rotation": norm_rotation,
        }
        return config, None

    @staticmethod
    def get_table_mixed_config(table: PokerTable) -> MixedGameConfig | None:
        """Resolve the mix config for a table: inline custom JSON, else file-based.

        Custom (user-authored) mixes are stored as JSON on ``table.custom_mix_config``
        and are never written to disk; everything else falls back to the on-disk
        ``data/mixed_game_configs/<variant>.json`` lookup.
        """
        raw = getattr(table, "custom_mix_config", None)
        if raw:
            import json

            try:
                return MixedGameConfig.from_dict(json.loads(raw))
            except Exception as e:
                current_app.logger.error(f"Failed to parse custom mix for table {table.id}: {e}")
                return None
        return TableManager.get_mixed_game_config(table.variant)

    @staticmethod
    def validate_table_config(config: TableConfig) -> None:
        """Validate table configuration against variant rules.

        Args:
            config: Table configuration to validate

        Raises:
            TableValidationError: If configuration is invalid
        """
        # Inline custom mix: already normalized/validated when the JSON was built
        # (normalize_custom_mix). Just enforce player-count bounds here.
        if config.variant == TableManager.CUSTOM_MIX_VARIANT and config.custom_mix_config:
            import json

            data = json.loads(config.custom_mix_config)
            min_p = data.get("minPlayers", 2)
            max_p = data.get("maxPlayers", 9)
            if config.max_players < min_p:
                raise TableValidationError(f"Maximum players ({config.max_players}) is less than mix minimum ({min_p})")
            if config.max_players > max_p:
                raise TableValidationError(f"Maximum players ({config.max_players}) exceeds mix maximum ({max_p})")
            return

        # Inline custom variant: config JSON was fully validated at save time
        # (variant_authoring pipeline). Enforce table-level bounds against it here.
        if config.variant == TableManager.CUSTOM_VARIANT_VARIANT and config.custom_variant_config:
            import json

            try:
                data = json.loads(config.custom_variant_config)
                rules = GameRules.from_json(config.custom_variant_config)
            except Exception as e:
                raise TableValidationError(f"Invalid custom variant config: {e}")
            if config.max_players < rules.min_players:
                raise TableValidationError(
                    f"Maximum players ({config.max_players}) is less than variant minimum ({rules.min_players})"
                )
            if config.max_players > rules.max_players:
                raise TableValidationError(
                    f"Maximum players ({config.max_players}) exceeds variant maximum ({rules.max_players})"
                )
            if config.betting_structure not in rules.betting_structures:
                supported = data.get("bettingStructures", [])
                raise TableValidationError(
                    f"Betting structure {config.betting_structure.value} not supported by this variant. "
                    f"Supported structures: {supported}"
                )
            return

        # Check if this is a mixed game
        mixed_config = TableManager.get_mixed_game_config(config.variant)
        if mixed_config:
            # Validate player count
            if config.max_players < mixed_config.min_players:
                raise TableValidationError(
                    f"Maximum players ({config.max_players}) is less than variant minimum ({mixed_config.min_players})"
                )
            if config.max_players > mixed_config.max_players:
                raise TableValidationError(
                    f"Maximum players ({config.max_players}) exceeds variant maximum ({mixed_config.max_players})"
                )
            # Validate all sub-variants exist
            for v in mixed_config.rotation:
                sub_rules = TableManager.get_variant_rules(v.variant)
                if not sub_rules:
                    raise TableValidationError(f"Mixed game references unknown variant: {v.variant}")
            return

        # Get variant rules
        rules = TableManager.get_variant_rules(config.variant)
        if not rules:
            raise TableValidationError(f"Unknown poker variant: {config.variant}")

        # Validate player count against variant limits
        if config.max_players < rules.min_players:
            raise TableValidationError(
                f"Maximum players ({config.max_players}) is less than variant minimum ({rules.min_players})"
            )

        if config.max_players > rules.max_players:
            raise TableValidationError(
                f"Maximum players ({config.max_players}) exceeds variant maximum ({rules.max_players})"
            )

        # Validate betting structure is supported by variant
        if config.betting_structure not in rules.betting_structures:
            supported = [s.value for s in rules.betting_structures]
            raise TableValidationError(
                f"Betting structure {config.betting_structure.value} not supported by {config.variant}. "
                f"Supported structures: {supported}"
            )

    @staticmethod
    def create_table(creator_id: str, config: TableConfig) -> PokerTable:
        """Create a new poker table.

        Args:
            creator_id: ID of the user creating the table
            config: Table configuration

        Returns:
            Created PokerTable instance

        Raises:
            TableValidationError: If configuration is invalid
            ValueError: If creator not found or other validation errors
        """
        # Validate creator exists
        user_manager = UserManager()
        creator = user_manager.get_user_by_id(creator_id)
        if not creator:
            raise ValueError(f"Creator with ID {creator_id} not found")

        # Validate table configuration
        config.validate()
        TableManager.validate_table_config(config)

        # Create table instance
        table = PokerTable(
            name=config.name.strip(),
            variant=config.variant,
            betting_structure=config.betting_structure.value,
            stakes=config.stakes,
            max_players=config.max_players,
            creator_id=creator_id,
            is_private=config.is_private,
            allow_bots=config.allow_bots,
            password=config.password,
            raise_cap_override=config.raise_cap_override,
            hand_cap_bb=config.hand_cap_bb,
            custom_mix_config=config.custom_mix_config,
            custom_variant_config=config.custom_variant_config,
            is_mixed_game=bool(config.custom_mix_config),
        )

        # Save to database
        try:
            db.session.add(table)
            db.session.commit()
            current_app.logger.info(f"Created table {table.id} ({table.name}) by user {creator_id}")
            return table
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to create table: {e}")
            raise TableValidationError(f"Failed to create table: {e}")

    @staticmethod
    def get_public_tables() -> list[dict[str, Any]]:
        """Get list of all public tables with basic information.

        Returns:
            List of public table information dictionaries
        """
        try:
            tables = (
                db.session.query(PokerTable)
                .filter(PokerTable.is_private == False, PokerTable.tournament_id.is_(None))
                .order_by(PokerTable.created_at.desc())
                .all()
            )

            return [table.to_dict() for table in tables]
        except Exception as e:
            current_app.logger.error(f"Failed to get public tables: {e}")
            return []

    @staticmethod
    def get_table_by_id(table_id: str) -> PokerTable | None:
        """Get table by ID.

        Args:
            table_id: Table ID to search for

        Returns:
            PokerTable instance or None if not found
        """
        try:
            return db.session.query(PokerTable).filter(PokerTable.id == table_id).first()
        except Exception as e:
            current_app.logger.error(f"Failed to get table {table_id}: {e}")
            return None

    @staticmethod
    def get_table_by_invite_code(invite_code: str) -> PokerTable | None:
        """Get private table by invite code.

        Args:
            invite_code: Invite code to search for

        Returns:
            PokerTable instance or None if not found
        """
        try:
            return (
                db.session.query(PokerTable)
                .filter(PokerTable.invite_code == invite_code, PokerTable.is_private == True)
                .first()
            )
        except Exception as e:
            current_app.logger.error(f"Failed to get table by invite code: {e}")
            return None

    @staticmethod
    def can_access_table(
        table: PokerTable, user_id: str, invite_code: str | None = None, password: str | None = None
    ) -> tuple[bool, str]:
        """Check if user can access a table.

        Args:
            table: Table to check access for
            user_id: ID of user requesting access
            invite_code: Invite code if joining private table
            password: Password if table is password protected

        Returns:
            Tuple of (can_access, error_message)
        """
        # Public tables are always accessible
        if not table.is_private:
            return True, ""

        # Private tables require invite code or creator access
        if table.creator_id == user_id:
            return True, ""  # Creator always has access

        if not invite_code:
            return False, "Invite code required for private table"

        if table.invite_code != invite_code:
            return False, "Invalid invite code"

        # Check password if table has one
        if table.password_hash and not table.check_password(password or ""):
            return False, "Incorrect table password"

        return True, ""

    @staticmethod
    def update_table_visibility(table_id: str, user_id: str, is_private: bool) -> tuple[bool, str]:
        """Update table visibility (public/private).

        Args:
            table_id: ID of table to update
            user_id: ID of user requesting change
            is_private: New privacy setting

        Returns:
            Tuple of (success, error_message)
        """
        try:
            table = TableManager.get_table_by_id(table_id)
            if not table:
                return False, "Table not found"

            # Only creator can change visibility
            if table.creator_id != user_id:
                return False, "Only table creator can change visibility"

            if table.tournament_id:
                return False, TOURNAMENT_TABLE_ERROR

            # TODO: Check if hand is in progress (requires game state integration)
            # For now, allow changes anytime

            table.is_private = is_private

            # Generate invite code if making private
            if is_private and not table.invite_code:
                table.invite_code = table._generate_invite_code()

            # Clear invite code if making public
            if not is_private:
                table.invite_code = None

            db.session.commit()
            current_app.logger.info(f"Updated table {table_id} visibility to {'private' if is_private else 'public'}")
            return True, ""

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to update table visibility: {e}")
            return False, "Failed to update table visibility"

    @staticmethod
    def regenerate_invite_code(table_id: str, user_id: str) -> tuple[bool, str, str | None]:
        """Regenerate invite code for a private table.

        Args:
            table_id: ID of table to update
            user_id: ID of user requesting change

        Returns:
            Tuple of (success, error_message, new_invite_code)
        """
        try:
            table = TableManager.get_table_by_id(table_id)
            if not table:
                return False, "Table not found", None

            # Only creator can regenerate invite code
            if table.creator_id != user_id:
                return False, "Only table creator can regenerate invite code", None

            if not table.is_private:
                return False, "Table must be private to have invite code", None

            # Generate new invite code
            table.invite_code = table._generate_invite_code()
            db.session.commit()

            current_app.logger.info(f"Regenerated invite code for table {table_id}")
            return True, "", table.invite_code

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to regenerate invite code: {e}")
            return False, "Failed to regenerate invite code", None

    @staticmethod
    def close_inactive_tables(timeout_minutes: int = 30) -> int:
        """Close tables that have been inactive for specified time.

        Args:
            timeout_minutes: Minutes of inactivity before closing table

        Returns:
            Number of tables closed
        """
        try:
            tables = db.session.query(PokerTable).all()
            closed_count = 0

            from .tournament_manager import tournament_manager

            for table in tables:
                if tournament_manager.is_running_at(table.id):
                    continue  # a live tournament is never closed for idleness
                if table.is_inactive(timeout_minutes):
                    tournament_manager.forget_table(table.id)
                    # Notify players before closing
                    TableManager._notify_table_closure(table, "inactivity")

                    # Clean up associated access records
                    from ..services.table_access_manager import TableAccessManager

                    TableAccessManager._cleanup_table_access(table.id)

                    # Remove table
                    TableManager._delete_table_rows(table)
                    TableManager._custom_variant_rules_cache.pop(table.id, None)
                    closed_count += 1
                    current_app.logger.info(f"Closed inactive table {table.id} ({table.name})")

            if closed_count > 0:
                db.session.commit()

            return closed_count
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to close inactive tables: {e}")
            return 0

    @staticmethod
    def _delete_table_rows(table: PokerTable) -> None:
        """Delete a table together with everything that points at it.

        Hand history, chat, saved session state and access rows all carry a
        NOT NULL foreign key to the table, so a table that has seen a single
        hand cannot be deleted on its own (and the failure used to roll back
        the whole sweep). Transactions keep their audit trail; only their
        table reference is cleared. Nothing is cashed out here, and the
        caller commits."""
        from ..models.chat import ChatMessage, ChatModerationAction
        from ..models.game_history import GameHistory
        from ..models.game_session_state import GameSessionState
        from ..models.table_access import TableAccess
        from ..models.transaction import Transaction

        db.session.query(Transaction).filter_by(table_id=table.id).update({"table_id": None})
        for model in (ChatMessage, ChatModerationAction, GameHistory, GameSessionState, TableAccess):
            db.session.query(model).filter_by(table_id=table.id).delete()
        db.session.delete(table)

    @staticmethod
    def purge_empty_tables(idle_minutes: int = 30) -> int:
        """Delete tables nobody is using (GitHub #11).

        A table is purged when it has no seated humans (spectators don't count),
        no live game session with humans in it, and has been idle for
        ``idle_minutes``. Tables created by an admin are kept: they are the
        curated "house" tables a newcomer should always find in the lobby.
        Nothing is cashed out because nobody is seated. Returns the count.
        """
        try:
            from ..models.table_access import TableAccess
            from ..models.user import User
            from ..services.game_orchestrator import game_orchestrator
            from ..services.simple_bot import SimpleBot

            purged = 0
            admin_ids = {u.id for u in db.session.query(User.id).filter(User.is_admin == True).all()}  # noqa: E712
            for table in db.session.query(PokerTable).all():
                if table.creator_id in admin_ids or not table.is_inactive(idle_minutes):
                    continue
                if table.tournament_id:
                    from ..services.tournament_manager import tournament_manager

                    if tournament_manager.is_running_at(table.id):
                        continue  # a tournament in progress owns this table
                    tournament_manager.forget_table(table.id)
                seated = (
                    db.session.query(TableAccess)
                    .filter(
                        TableAccess.table_id == table.id,
                        TableAccess.is_active == True,  # noqa: E712
                        TableAccess.is_spectator == False,  # noqa: E712
                    )
                    .count()
                )
                if seated:
                    continue
                session = game_orchestrator.get_session(table.id)
                if session and any(not SimpleBot.is_bot_player(pid) for pid in session.connected_players):
                    continue
                if session:
                    game_orchestrator.remove_session(table.id)
                # Spectator rows, hand history and chat would block the delete via FK
                TableManager._delete_table_rows(table)
                TableManager._custom_variant_rules_cache.pop(table.id, None)
                purged += 1
                current_app.logger.info(f"Purged empty table {table.id} ({table.name})")
            if purged:
                db.session.commit()
            return purged
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to purge empty tables: {e}")
            return 0

    @staticmethod
    def _notify_table_closure(table: PokerTable, reason: str) -> None:
        """Notify players about table closure.

        Args:
            table: Table being closed
            reason: Reason for closure
        """
        # TODO: Implement real-time notifications (WebSocket/Socket.IO)
        # For now, just log the notification
        current_app.logger.info(f"Table {table.name} closing due to {reason}")

    @staticmethod
    def can_modify_table_settings(table_id: str, user_id: str) -> tuple[bool, str]:
        """Check if user can modify table settings.

        Args:
            table_id: ID of table to check
            user_id: ID of user requesting modification

        Returns:
            Tuple of (can_modify, error_message)
        """
        table = TableManager.get_table_by_id(table_id)
        if not table:
            return False, "Table not found"

        # Only table creator can modify settings
        if table.creator_id != user_id:
            return False, "Only table creator can modify settings"

        if table.tournament_id:
            return False, TOURNAMENT_TABLE_ERROR

        # Check if hand is in progress
        if TableManager._is_hand_in_progress(table):
            return False, "Cannot modify settings while hand is in progress"

        return True, ""

    @staticmethod
    def _is_hand_in_progress(table: PokerTable) -> bool:
        """Check if a hand is currently in progress at the table.

        Args:
            table: Table to check

        Returns:
            True if hand is in progress, False otherwise
        """
        # For now, we'll use a simple heuristic:
        # If there are 2+ active players and recent activity (within 5 minutes), assume hand in progress
        from datetime import datetime, timedelta

        active_players = sum(1 for access in table.access_records if access.is_active and not access.is_spectator)

        if active_players < 2:
            return False  # Need at least 2 players for a hand

        # Check for recent activity (within 5 minutes)
        recent_activity_threshold = datetime.utcnow() - timedelta(minutes=5)
        has_recent_activity = table.last_activity > recent_activity_threshold

        return has_recent_activity

    @staticmethod
    def update_table_settings(table_id: str, user_id: str, settings: dict[str, Any]) -> tuple[bool, str]:
        """Update table settings.

        Args:
            table_id: ID of table to update
            user_id: ID of user requesting update
            settings: Dictionary of settings to update

        Returns:
            Tuple of (success, error_message)
        """
        try:
            # Check permissions
            can_modify, error = TableManager.can_modify_table_settings(table_id, user_id)
            if not can_modify:
                return False, error

            table = TableManager.get_table_by_id(table_id)
            if not table:
                return False, "Table not found"

            # Update allowed settings
            updated_fields = []

            if "name" in settings:
                new_name = settings["name"].strip()
                if not new_name:
                    return False, "Table name cannot be empty"
                if len(new_name) > 100:
                    return False, "Table name cannot exceed 100 characters"
                table.name = new_name
                updated_fields.append("name")

            if "is_private" in settings:
                table.is_private = bool(settings["is_private"])

                # Generate invite code if making private
                if table.is_private and not table.invite_code:
                    table.invite_code = table._generate_invite_code()

                # Clear invite code if making public
                if not table.is_private:
                    table.invite_code = None

                updated_fields.append("visibility")

            if "allow_bots" in settings:
                table.allow_bots = bool(settings["allow_bots"])
                updated_fields.append("allow_bots")

            # Update activity timestamp
            table.update_activity()

            db.session.commit()
            current_app.logger.info(f"Updated table {table_id} settings: {updated_fields}")

            return True, f"Updated: {', '.join(updated_fields)}"

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to update table settings: {e}")
            return False, "Failed to update table settings"

    @staticmethod
    def kick_player(table_id: str, creator_id: str, player_id: str, reason: str = "") -> tuple[bool, str]:
        """Kick a player from the table.

        Args:
            table_id: ID of table
            creator_id: ID of table creator
            player_id: ID of player to kick
            reason: Optional reason for kicking

        Returns:
            Tuple of (success, error_message)
        """
        try:
            table = TableManager.get_table_by_id(table_id)
            if not table:
                return False, "Table not found"

            # Only table creator can kick players
            if table.creator_id != creator_id:
                return False, "Only table creator can kick players"

            # Creating a tournament gives no power over the other entrants.
            if table.tournament_id:
                return False, TOURNAMENT_TABLE_ERROR

            # Cannot kick yourself
            if creator_id == player_id:
                return False, "Cannot kick yourself"

            # Check if hand is in progress
            if TableManager._is_hand_in_progress(table):
                return False, "Cannot kick players while hand is in progress"

            # Remove player from table
            # Take them out of the live game too, or their chips would stay in
            # play after the cash-out below.
            from ..services.game_orchestrator import game_orchestrator
            from ..services.table_access_manager import TableAccessManager

            live_session = game_orchestrator.get_session(table_id)
            seated = bool(live_session and live_session.game and player_id in live_session.game.table.players)
            if seated:
                from generic_poker.game.game_state import GameState

                # The check above is a heuristic; ask the engine itself.
                if live_session.game.state not in (GameState.WAITING, GameState.COMPLETE):
                    return False, "Cannot kick players while hand is in progress"

                # Take them out of the game right away, with nothing in between
                # that could let a new hand start and deal them in. Between
                # hands the DB stack is in step with the engine, so the cash-out
                # below pays the right amount; record it anyway to be sure.
                stack = live_session.game.table.players[player_id].stack
                live_session.mark_player_present(player_id)
                removed, error = live_session.remove_player(player_id, "Kicked")
                if not removed:
                    return False, error
                TableAccessManager.update_player_stack(player_id, table_id, stack)

            success, error = TableAccessManager.leave_table(player_id, table_id)

            # If anything re-seated them from the still-active DB row while the
            # cash-out was committing, take them out again.
            if success and live_session and live_session.game and player_id in live_session.game.table.players:
                live_session.mark_player_present(player_id)
                live_session.remove_player(player_id, "Kicked")

            if success:
                current_app.logger.info(
                    f"Player {player_id} kicked from table {table_id} by {creator_id}. Reason: {reason}"
                )
                return True, "Player kicked successfully"
            else:
                return False, error

        except Exception as e:
            current_app.logger.error(f"Failed to kick player: {e}")
            return False, "Failed to kick player"

    @staticmethod
    def transfer_host_privileges(table_id: str, current_creator_id: str, new_creator_id: str) -> tuple[bool, str]:
        """Transfer host privileges to another player.

        Args:
            table_id: ID of table
            current_creator_id: ID of current table creator
            new_creator_id: ID of new table creator

        Returns:
            Tuple of (success, error_message)
        """
        try:
            table = TableManager.get_table_by_id(table_id)
            if not table:
                return False, "Table not found"

            # Only current creator can transfer privileges
            if table.creator_id != current_creator_id:
                return False, "Only current table creator can transfer privileges"

            if table.tournament_id:
                return False, TOURNAMENT_TABLE_ERROR

            # Cannot transfer to yourself
            if current_creator_id == new_creator_id:
                return False, "Cannot transfer privileges to yourself"

            # Check if new creator is at the table
            from ..models.table_access import TableAccess

            new_creator_access = (
                db.session.query(TableAccess)
                .filter(
                    TableAccess.table_id == table_id,
                    TableAccess.user_id == new_creator_id,
                    TableAccess.is_active == True,
                    TableAccess.is_spectator == False,
                )
                .first()
            )

            if not new_creator_access:
                return False, "New host must be an active player at the table"

            # Check if hand is in progress
            if TableManager._is_hand_in_progress(table):
                return False, "Cannot transfer host privileges while hand is in progress"

            # Transfer privileges
            old_creator_id = table.creator_id
            table.creator_id = new_creator_id
            table.update_activity()

            db.session.commit()

            current_app.logger.info(
                f"Host privileges transferred from {old_creator_id} to {new_creator_id} for table {table_id}"
            )
            return True, "Host privileges transferred successfully"

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to transfer host privileges: {e}")
            return False, "Failed to transfer host privileges"

    @staticmethod
    def close_table(table_id: str, creator_id: str, reason: str = "Manual closure") -> tuple[bool, str]:
        """Manually close a table.

        Args:
            table_id: ID of table to close
            creator_id: ID of table creator
            reason: Reason for closure

        Returns:
            Tuple of (success, error_message)
        """
        try:
            table = TableManager.get_table_by_id(table_id)
            if not table:
                return False, "Table not found"

            # Only table creator can close table
            if table.creator_id != creator_id:
                return False, "Only table creator can close the table"

            if table.tournament_id:
                return False, TOURNAMENT_TABLE_ERROR

            # Check if hand is in progress
            if TableManager._is_hand_in_progress(table):
                return False, "Cannot close table while hand is in progress"

            # Notify players
            TableManager._notify_table_closure(table, reason)

            # Clean up access records
            from ..services.table_access_manager import TableAccessManager

            TableAccessManager._cleanup_table_access(table_id)

            # Remove table
            db.session.delete(table)
            db.session.commit()
            TableManager._custom_variant_rules_cache.pop(table_id, None)

            current_app.logger.info(f"Table {table_id} closed by creator {creator_id}. Reason: {reason}")
            return True, "Table closed successfully"

        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Failed to close table: {e}")
            return False, "Failed to close table"

    @staticmethod
    def cleanup_expired_private_tables() -> int:
        """Clean up expired private tables and their access permissions.

        Returns:
            Number of tables cleaned up
        """
        try:
            # For now, we'll consider private tables expired if they've been inactive for 24 hours
            # This could be made configurable
            expired_count = TableManager.close_inactive_tables(timeout_minutes=24 * 60)

            current_app.logger.info(f"Cleaned up {expired_count} expired private tables")
            return expired_count

        except Exception as e:
            current_app.logger.error(f"Failed to cleanup expired private tables: {e}")
            return 0

    @staticmethod
    def get_suggested_stakes(betting_structure: BettingStructure) -> list[dict[str, Any]]:
        """Get suggested stakes configurations for a betting structure.

        Args:
            betting_structure: Betting structure to get suggestions for

        Returns:
            List of suggested stakes configurations
        """
        if betting_structure in [BettingStructure.NO_LIMIT, BettingStructure.POT_LIMIT]:
            return [
                {"name": "Micro Stakes", "stakes": {"small_blind": 1, "big_blind": 2}},
                {"name": "Low Stakes", "stakes": {"small_blind": 5, "big_blind": 10}},
                {"name": "Medium Stakes", "stakes": {"small_blind": 25, "big_blind": 50}},
                {"name": "High Stakes", "stakes": {"small_blind": 100, "big_blind": 200}},
                {"name": "Nosebleed", "stakes": {"small_blind": 500, "big_blind": 1000}},
            ]
        else:  # Limit
            return [
                {"name": "Micro Limit", "stakes": {"small_bet": 2, "big_bet": 4, "ante": 0}},
                {"name": "Low Limit", "stakes": {"small_bet": 10, "big_bet": 20, "ante": 0}},
                {"name": "Medium Limit", "stakes": {"small_bet": 50, "big_bet": 100, "ante": 0}},
                {"name": "High Limit", "stakes": {"small_bet": 200, "big_bet": 400, "ante": 0}},
            ]
