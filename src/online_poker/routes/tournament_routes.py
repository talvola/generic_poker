"""HTTP API for tournaments (sit-and-go)."""

from flask import Blueprint, current_app, jsonify, request
from flask_limiter.util import get_remote_address
from flask_login import current_user

from generic_poker.tournament import BlindStructure, TournamentError

from ..database import db
from ..extensions import limiter
from ..models.tournament import Tournament
from ..services.tournament_manager import tournament_manager

tournament_bp = Blueprint("tournament", __name__)


def _error(message: str, status: int = 400):
    return jsonify({"success": False, "error": message}), status


def _load(tournament_id: str) -> Tournament | None:
    return db.session.get(Tournament, tournament_id)


def _view(tournament: Tournament) -> dict:
    view = tournament_manager.public_view(tournament)
    if current_user.is_authenticated:
        view["is_registered"] = any(e.user_id == current_user.id for e in tournament.entries)
        view["is_creator"] = tournament.creator_id == current_user.id
    return view


@tournament_bp.route("/api/tournaments", methods=["GET"])
def list_tournaments():
    """Open and running tournaments, then recent results."""
    tournaments = tournament_manager.list_views()
    if current_user.is_authenticated:
        mine = {t.id: t for t in Tournament.query.filter(Tournament.id.in_([v["id"] for v in tournaments])).all()}
        for view in tournaments:
            tournament = mine.get(view["id"])
            if tournament:
                view["is_registered"] = any(e.user_id == current_user.id for e in tournament.entries)
                view["is_creator"] = tournament.creator_id == current_user.id
    return jsonify({"success": True, "tournaments": tournaments})


@tournament_bp.route("/api/tournaments/structures", methods=["GET"])
def list_structures():
    """Blind structure presets for the create form."""
    structures = []
    for structure in BlindStructure.available():
        structures.append(
            {
                "name": structure.name,
                "display_name": structure.display_name,
                "description": structure.description,
                "starting_stack": structure.starting_stack,
                "level_seconds": structure.levels[0].duration_seconds,
            }
        )
    structures.sort(key=lambda s: s["level_seconds"])
    return jsonify({"success": True, "structures": structures})


@tournament_bp.route("/api/tournaments", methods=["POST"])
@limiter.limit(
    lambda: current_app.config["RATELIMIT_TABLE_CREATE"],
    key_func=lambda: current_user.id if current_user.is_authenticated else get_remote_address(),
)
def create_tournament():
    """Any logged-in user may create a tournament, as with tables."""
    if not current_user.is_authenticated:
        return _error("Authentication required", 401)
    try:
        tournament = tournament_manager.create(current_user, request.get_json(silent=True) or {})
    except TournamentError as error:
        db.session.rollback()
        return _error(str(error))
    return jsonify({"success": True, "tournament": _view(tournament), "bankroll": current_user.bankroll}), 201


@tournament_bp.route("/api/tournaments/<tournament_id>", methods=["GET"])
def get_tournament(tournament_id):
    tournament = _load(tournament_id)
    if not tournament:
        return _error("Tournament not found", 404)
    return jsonify({"success": True, "tournament": _view(tournament)})


def _act(tournament_id: str, action):
    """Shared shape of register / unregister / start / cancel."""
    if not current_user.is_authenticated:
        return _error("Authentication required", 401)
    tournament = _load(tournament_id)
    if not tournament:
        return _error("Tournament not found", 404)
    try:
        action(tournament)
    except TournamentError as error:
        db.session.rollback()
        return _error(str(error))
    return jsonify({"success": True, "tournament": _view(tournament), "bankroll": current_user.bankroll})


@tournament_bp.route("/api/tournaments/<tournament_id>/register", methods=["POST"])
def register(tournament_id):
    return _act(tournament_id, lambda t: tournament_manager.register(t, current_user))


@tournament_bp.route("/api/tournaments/<tournament_id>/unregister", methods=["POST"])
def unregister(tournament_id):
    return _act(tournament_id, lambda t: tournament_manager.unregister(t, current_user))


@tournament_bp.route("/api/tournaments/<tournament_id>/start", methods=["POST"])
def start(tournament_id):
    """Creator starts now; ``fill_bots`` fills the empty seats with bots."""
    fill_bots = bool((request.get_json(silent=True) or {}).get("fill_bots", True))
    return _act(tournament_id, lambda t: tournament_manager.start_requested(t, current_user, fill_bots))


@tournament_bp.route("/api/tournaments/<tournament_id>/cancel", methods=["POST"])
def cancel(tournament_id):
    return _act(tournament_id, lambda t: tournament_manager.cancel(t, current_user))
