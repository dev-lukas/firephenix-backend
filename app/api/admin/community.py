"""Admin controls for the community game server."""

from flask import Blueprint, jsonify, request

from app.api.admin.routes import _admin_error, _write_audit
from app.utils import community_server as server
from app.utils.database import DatabaseManager
from app.utils.security import (
    admin_required, csrf_required, handle_errors, is_admin, is_protected, team_required,
)

admin_community_bp = Blueprint("admin_community", __name__)


def _overview(db, state):
    now = server.utc_now()
    db.cursor.execute(
        """SELECT m.steam_id, m.uuid, m.name, m.blocked, m.created_at, u.id, u.name, m.confirmed
        FROM minecraft_account m LEFT JOIN user u ON u.steam_id = m.steam_id
        ORDER BY m.name"""
    )
    accounts = db.cursor.fetchall()
    saved = server.all_settings(db)
    return {
        **server.describe(db, state, None, now),
        "reported_at": server.iso(state["reported_at"]),
        "desired_game": state["desired_game"],
        "games": [
            {
                "id": game["id"], "name": game["display_name"], "has_world": game["id"] in state["worlds"],
                "has_settings": bool(game["settings"]),
                "changed_settings": len(server.current_overrides(game, saved.get(game["id"]))),
                "settings_status": server.settings_status(state, game["id"], saved.get(game["id"])),
                "restart": server.restart_status(state, game["id"], saved.get(game["id"])),
            }
            for game in state["catalog"]["games"]
        ],
        "minecraft_accounts": [
            {
                "steam_id": str(row[0]), "uuid": row[1], "name": row[2], "blocked": bool(row[3]),
                "created_at": server.iso(row[4]), "user_id": row[5], "user_name": row[6],
                "confirmed": bool(row[7]), "protected": is_protected(row[0]),
            }
            for row in accounts
        ],
    }


def _respond(db, state):
    body = _overview(db, state)
    db.conn.commit()
    return jsonify(body)


@admin_community_bp.route("/api/admin/community-server")
@team_required
@handle_errors
def community_overview():
    db = DatabaseManager()
    try:
        return _respond(db, server.advance(db))
    finally:
        db.close()


@admin_community_bp.route("/api/admin/community-server/game", methods=["POST"])
@admin_required
@csrf_required
@handle_errors
def set_game():
    """Run a game, on request with a new world."""
    payload = request.get_json(silent=True) or {}
    game_id, new_world = payload.get("game"), payload.get("new_world") is True
    action = "community_new_world" if new_world else "community_set_game"
    db = DatabaseManager()
    try:
        state = server.advance(db)
        game = server.find_game(state["catalog"], game_id)
        if not game:
            return _admin_error(db, action, {}, {"game": str(game_id)[:64]}, "Unbekanntes Spiel")
        before = state["desired_game"]
        server.wake_up(db, state, game_id, server.utc_now(), new_world=new_world)
        _write_audit(db, action, {}, {"before": before, "after": game_id}, "success")
        return _respond(db, state)
    finally:
        db.close()


def _settings_answer(db, state, game, saved):
    overrides = server.current_overrides(game, saved)
    status = server.describe_server(state, server.utc_now())
    body = {
        "id": game["id"],
        "name": game["display_name"],
        "status": server.settings_status(state, game["id"], saved),
        "running": bool(state["awake_since"]) and state["desired_game"] == game["id"],
        "restarting": server.restart_status(state, game["id"], saved) == "running",
        "players": status["players"],
        "groups": [
            {**group, "fields": [
                {**field, "value": overrides.get(field["name"], field["default"]),
                 "locked": field["admin_only"] and not is_admin()}
                for field in group["fields"]
            ]}
            for group in game["settings"]
        ],
    }
    db.conn.commit()
    return jsonify(body)


@admin_community_bp.route("/api/admin/community-server/settings/<game_id>")
@team_required
@handle_errors
def game_settings(game_id):
    db = DatabaseManager()
    try:
        state = server.advance(db)
        game = server.find_game(state["catalog"], game_id)
        if not game:
            db.conn.commit()
            return jsonify({"error": "Unbekanntes Spiel"}), 404
        return _settings_answer(db, state, game, server.all_settings(db).get(game_id))
    finally:
        db.close()


@admin_community_bp.route("/api/admin/community-server/settings/<game_id>", methods=["POST"])
@team_required
@csrf_required
@handle_errors
def change_game_settings(game_id):
    """Change single values; null goes back to the default. On request the game restarts for them."""
    payload = request.get_json(silent=True) or {}
    values, restart = payload.get("values"), payload.get("restart") is True
    if not isinstance(values, dict):
        return jsonify({"error": "Ungültige Eingabe"}), 400
    action = "community_settings"
    target = {"game": game_id[:64], "name": None}
    db = DatabaseManager()
    try:
        state = server.advance(db)
        game = server.find_game(state["catalog"], game_id)
        if not game:
            return _admin_error(db, action, target, {}, "Unbekanntes Spiel", 404)
        target["name"] = game["display_name"]
        if restart and not (state["awake_since"] and state["desired_game"] == game_id):
            return _admin_error(db, action, target, {}, "Dieses Spiel läuft gerade nicht", 409)
        fields = server.game_fields(game)
        saved = server.all_settings(db).get(game_id)
        overrides = server.current_overrides(game, saved)
        changes = {}
        for name, value in values.items():
            field = fields.get(name)
            if not field or value is not None and not server.allowed_value(field, value):
                label = field["label"] if field else str(name)[:64]
                return _admin_error(db, action, target, {}, f"Ungültiger Wert für {label}")
            if field["admin_only"] and not is_admin():
                return _admin_error(db, action, target, {}, f"{field['label']} kann nur ein Admin ändern", 403)
            before, after = overrides.get(name, field["default"]), field["default"] if value is None else value
            if before != after:
                changes[field["label"]] = [server.value_text(field, before), server.value_text(field, after)]
            if after == field["default"]:
                overrides.pop(name, None)
            else:
                overrides[name] = after
        if changes:
            saved = server.save_settings(db, state, game, saved, overrides)
        if restart:
            saved = server.order_restart(db, state, game, saved)
        if restart and not changes:
            _write_audit(db, "community_restart", target, {}, "success")
        elif changes:
            _write_audit(db, action, target, {"changes": changes, "restart": restart}, "success")
        return _settings_answer(db, state, game, saved)
    finally:
        db.close()


@admin_community_bp.route("/api/admin/community-server/restart", methods=["POST"])
@team_required
@csrf_required
@handle_errors
def restart_game():
    """Restart the running game, for example because it hangs."""
    db = DatabaseManager()
    try:
        state = server.advance(db)
        game = server.find_game(state["catalog"], state["desired_game"]) if state["awake_since"] else None
        if not game:
            return _admin_error(db, "community_restart", {}, {}, "Der Server ist ausgeschaltet", 409)
        server.order_restart(db, state, game, server.all_settings(db).get(game["id"]))
        _write_audit(db, "community_restart", {"game": game["id"], "name": game["display_name"]}, {}, "success")
        return _respond(db, state)
    finally:
        db.close()


@admin_community_bp.route("/api/admin/community-server/power", methods=["POST"])
@admin_required
@csrf_required
@handle_errors
def set_power():
    """Switch the server on with the last game, or off."""
    on = (request.get_json(silent=True) or {}).get("on")
    if not isinstance(on, bool):
        return jsonify({"error": "Unbekannte Aktion"}), 400
    action = "community_power_on" if on else "community_power_off"
    db = DatabaseManager()
    try:
        state = server.advance(db)
        game = server.find_game(state["catalog"], state["desired_game"])
        if on and not game:
            return _admin_error(db, action, {}, {}, "Wähle zuerst ein Spiel", 409)
        # Already on: waking it again would restart the month of its game.
        if on and not state["awake_since"]:
            server.wake_up(db, state, game["id"], server.utc_now(), new_world=None)
        elif not on:
            server.go_to_sleep(db, state)
        _write_audit(db, action, {}, {}, "success")
        return _respond(db, state)
    finally:
        db.close()


@admin_community_bp.route("/api/admin/community-server/vote", methods=["POST"])
@admin_required
@csrf_required
@handle_errors
def control_vote():
    command = (request.get_json(silent=True) or {}).get("action")
    db = DatabaseManager()
    try:
        state = server.advance(db)
        vote = server.open_round(db)
        now = server.utc_now()
        action = f"community_vote_{command}"
        if command == "start":
            options = server.vote_options(state["catalog"])
            if vote or len(options) < 2:
                message = "Es läuft schon eine Abstimmung" if vote else "Es gibt noch nicht genug Spiele"
                return _admin_error(db, action, {}, {}, message, 409)
            server.start_round(db, state, options, now)
        elif command in ("finish", "cancel"):
            if not vote:
                return _admin_error(db, action, {}, {}, "Es läuft keine Abstimmung", 409)
            if command == "finish":
                server.finish_round(db, state, vote, now)
            else:
                db.cursor.execute(
                    "UPDATE game_round SET status = 'cancelled', ends_at = %s WHERE id = %s", (now, vote["id"])
                )
        else:
            db.conn.commit()
            return jsonify({"error": "Unbekannte Aktion"}), 400
        _write_audit(db, action, {}, {}, "success")
        return _respond(db, state)
    finally:
        db.close()


@admin_community_bp.route("/api/admin/community-server/minecraft", methods=["POST"])
@team_required
@csrf_required
@handle_errors
def control_minecraft():
    """Block or unblock a linked account, or remove it so it can be linked again."""
    payload = request.get_json(silent=True) or {}
    command = payload.get("action")
    statements = {
        "block": "UPDATE minecraft_account SET blocked = 1 WHERE steam_id = %s",
        "unblock": "UPDATE minecraft_account SET blocked = 0 WHERE steam_id = %s",
        "remove": "DELETE FROM minecraft_account WHERE steam_id = %s",
    }
    if command not in statements:
        return jsonify({"error": "Unbekannte Aktion"}), 400
    steam_id = str(payload.get("steam_id") or "")
    db = DatabaseManager()
    try:
        state = server.advance(db)
        action = f"minecraft_{command}"
        target = {"steam_id64": steam_id[:32]}
        account = server.minecraft_account(db, steam_id) if steam_id.isdigit() else None
        if not account:
            return _admin_error(db, action, target, {}, "Dieser Minecraft Account ist nicht verbunden", 404)
        if is_protected(steam_id):
            return _admin_error(db, action, target, {}, "team accounts are protected", 403)
        db.cursor.execute(statements[command], (steam_id,))
        _write_audit(db, action, target, {"minecraft_name": account["name"]}, "success")
        return _respond(db, state)
    finally:
        db.close()
