"""Community game server: status and votes for the website, sync for the VM and its host."""

import json
import secrets
import uuid

from flask import Blueprint, jsonify, request, session

from app.config import Config
from app.utils import community_server as server
from app.utils.database import DatabaseManager
from app.utils.security import csrf_required, handle_errors, limiter, login_required, user_limit

community_server_bp = Blueprint("community_server", __name__)

NOT_A_MEMBER = "Verbinde zuerst Discord oder TeamSpeak mit deinem Profil."


def _vote_blocker(db, steam_id):
    """Why this account may not vote, or None."""
    level = server.member_level(db, steam_id)
    if level is None:
        return NOT_A_MEMBER
    if level < Config.GAME_VOTE_MIN_LEVEL:
        return f"Abstimmen kannst du ab Level {Config.GAME_VOTE_MIN_LEVEL}."
    return None


def _describe(db, state):
    body = server.describe(db, state, session.get("steam_id"))
    db.conn.commit()
    return jsonify(body)


@community_server_bp.route("/api/gameservers/community")
@handle_errors
def community_status():
    db = DatabaseManager()
    try:
        return _describe(db, server.advance(db))
    finally:
        db.close()


@community_server_bp.route("/api/gameservers/community/vote", methods=["PUT"])
@login_required
@csrf_required
@handle_errors
@limiter.limit("30 per minute")
@user_limit("30 per minute")
def cast_vote():
    """Replace the own ballot. An empty list takes the vote back."""
    payload = request.get_json(silent=True) or {}
    options = payload.get("options")
    if not isinstance(options, list) or not all(isinstance(option, str) for option in options):
        return jsonify({"error": "Ungültige Auswahl."}), 400
    steam_id = session["steam_id"]

    db = DatabaseManager()
    try:
        state = server.advance(db)
        vote = server.open_round(db)
        blocker = _vote_blocker(db, steam_id)
        if blocker:
            db.conn.commit()
            return jsonify({"error": blocker}), 403
        if not vote or vote["id"] != payload.get("vote_id"):
            db.conn.commit()
            return jsonify({"error": "Diese Abstimmung ist schon vorbei."}), 409
        world = {server.KEEP_WORLD, server.NEW_WORLD} if vote["ask_world"] else set()
        if not set(options) <= set(vote["options"]) | world or world and world <= set(options):
            db.conn.commit()
            return jsonify({"error": "Ungültige Auswahl."}), 400
        db.cursor.execute(
            "DELETE FROM game_ballot WHERE round_id = %s AND steam_id = %s", (vote["id"], steam_id)
        )
        for option in set(options):
            db.cursor.execute(
                "INSERT INTO game_ballot (round_id, steam_id, option_id) VALUES (%s, %s, %s)",
                (vote["id"], steam_id, option),
            )
        return _describe(db, state)
    finally:
        db.close()


@community_server_bp.route("/api/gameservers/community/request", methods=["PUT", "DELETE"])
@login_required
@csrf_required
@handle_errors
@limiter.limit("10 per minute")
@user_limit("10 per minute")
def request_vote():
    """Ask for a new vote, or take that back."""
    steam_id = session["steam_id"]
    db = DatabaseManager()
    try:
        server.advance(db)
        blocker = _vote_blocker(db, steam_id)
        if blocker:
            db.conn.commit()
            return jsonify({"error": blocker}), 403
        if server.open_round(db):
            db.conn.commit()
            return jsonify({"error": "Es läuft schon eine Abstimmung."}), 409
        if request.method == "DELETE":
            db.cursor.execute("DELETE FROM game_vote_request WHERE steam_id = %s", (steam_id,))
        else:
            db.cursor.execute(
                "REPLACE INTO game_vote_request (steam_id, created_at) VALUES (%s, %s)",
                (steam_id, server.utc_now()),
            )
        # This request may be the one that starts the vote.
        return _describe(db, server.advance(db))
    finally:
        db.close()


def _agent_refusal():
    """The answer to anybody but our own game server, or None."""
    if not Config.GAMESERVER_AGENT_TOKEN:
        return jsonify({"error": "Not configured"}), 503
    provided = request.headers.get("Authorization", "").removeprefix("Bearer ")
    if not secrets.compare_digest(provided.encode(), Config.GAMESERVER_AGENT_TOKEN.encode()):
        return jsonify({"error": "Unauthorized"}), 401
    return None


@community_server_bp.route("/api/gameservers/agent/power")
@handle_errors
def agent_power():
    """Tells the VM's host whether the VM should be on."""
    refusal = _agent_refusal()
    if refusal:
        return refusal
    db = DatabaseManager()
    try:
        state = server.advance(db)
        db.conn.commit()
        return jsonify({"on": bool(state["awake_since"])})
    finally:
        db.close()


def _settings_in_use(entry):
    spent = entry.get("spent")
    return {
        "used": int(entry.get("used") or 0),
        "failed": int(entry.get("failed") or 0) or None,
        "gave_up": int(entry.get("gave_up") or 0) or None,
        "spent": {"id": str(spent["id"])[:32], "values": dict(spent["values"])} if spent else None,
    }


@community_server_bp.route("/api/gameservers/agent/sync", methods=["POST"])
@handle_errors
def agent_sync():
    """The VM reports what it runs and gets back what it should run."""
    refusal = _agent_refusal()
    if refusal:
        return refusal

    payload = request.get_json(silent=True) or {}
    try:
        # Not in every report, because it is long and rarely changes.
        catalog = server.clean_catalog(payload["catalog"]) if "catalog" in payload else None
        players = max(0, int(payload.get("players") or 0))
        slots = max(0, int(payload.get("slots") or 0)) or None
        settings = {str(game): _settings_in_use(entry) for game, entry in (payload.get("settings") or {}).items()}
        online = sorted({str(uuid.UUID(player)) for player in payload.get("online") or []})[:200]
    except (AttributeError, KeyError, TypeError, ValueError):
        return jsonify({"error": "Invalid report"}), 400
    password = payload.get("password")

    now = server.utc_now()
    db = DatabaseManager()
    try:
        before = server.lock_state(db)
        catalog = catalog or before["catalog"]
        active = payload.get("active")
        active = active if server.find_game(catalog, active) else None
        worlds = [str(game) for game in payload.get("worlds") or [] if server.find_game(catalog, game)]
        db.cursor.execute(
            """UPDATE gameserver_state
            SET catalog = %s, active_game = %s, desired_game = COALESCE(desired_game, %s),
                running = %s, players = %s, online = %s, join_password = %s, reported_at = %s,
                quiet_since = %s, worlds = %s, settings_report = %s, slots = %s
            WHERE id = 1""",
            (
                json.dumps(catalog), active, active, bool(payload.get("running")), players, json.dumps(online),
                str(password)[:64] if password else None, now,
                now if players or not before["quiet_since"] else before["quiet_since"], json.dumps(worlds),
                json.dumps(settings), slots,
            ),
        )
        state = server.advance(db, now)
        server.report_refusals(db, state, before["settings_report"])
        server.clear_spent(db, state, before["settings_report"])
        wanted = state["desired_game"] if state["awake_since"] else None
        saved = server.all_settings(db)
        body = {
            "settings": {
                game["id"]: {
                    "version": saved[game["id"]]["version"],
                    "values": server.current_overrides(game, saved[game["id"]]),
                }
                for game in state["catalog"]["games"] if game["id"] in saved
            },
            "restart_for": saved[wanted]["restart_for"] if wanted in saved else None,
            "game": wanted if server.find_game(catalog, wanted) else None,
            "new_world": state["new_world"] if state["awake_since"] else None,
            "whitelist": server.whitelist(db),
            "codes": server.codes_to_send(db, online, set(online) - set(before["online"]), now),
        }
        db.conn.commit()
        return jsonify(body)
    finally:
        db.close()
