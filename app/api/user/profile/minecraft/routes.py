"""Link a Minecraft account with a code that only its player sees in the game."""

from flask import Blueprint, jsonify, request, session

from app.utils import community_server as server
from app.utils.database import DatabaseManager
from app.utils.minecraft import NAME_PATTERN, MinecraftLookupError, fetch_skin, find_account
from app.utils.security import csrf_required, generate_verification_code, handle_errors, limiter, login_required, user_limit

user_profile_minecraft_bp = Blueprint("user_profile_minecraft", __name__)

NOT_A_MEMBER = "Verbinde zuerst Discord oder TeamSpeak mit deinem Profil."
ALREADY_LINKED = "Dieser Minecraft Account ist schon mit einem anderen Profil verbunden."


def _respond(db, state):
    """The account, and whether the server can send a code right now."""
    running = server.describe_server(state, server.utc_now())
    body = {
        "account": server.minecraft_account(db, session["steam_id"]),
        "server": {
            "address": running["address"],
            "ready": running["status"] == "online" and running["game"]["access"] == "whitelist",
        },
    }
    db.conn.commit()
    return jsonify(body)


def _lookup(name):
    """Return (account, None) or (None, error response)."""
    name = str(name or "").strip()
    if not NAME_PATTERN.fullmatch(name):
        return None, (jsonify({"error": "Ein Minecraft Name hat 3 bis 16 Buchstaben, Zahlen oder Unterstriche."}), 400)
    try:
        account = find_account(name)
    except MinecraftLookupError:
        return None, (jsonify({"error": "Mojang antwortet gerade nicht. Versuche es gleich noch einmal."}), 502)
    if not account:
        return None, (jsonify({"error": "Diesen Namen gibt es in Minecraft Java Edition nicht."}), 404)
    return {**account, "skin": fetch_skin(account["uuid"])}, None


@user_profile_minecraft_bp.route("/api/user/profile/minecraft")
@login_required
@handle_errors
def get_minecraft():
    db = DatabaseManager()
    try:
        return _respond(db, server.advance(db))
    finally:
        db.close()


@user_profile_minecraft_bp.route("/api/user/profile/minecraft/lookup")
@login_required
@handle_errors
@limiter.limit("10 per minute; 60 per day")
@user_limit("10 per minute; 60 per day")
def lookup_minecraft():
    """Show whose account it is before the name is used."""
    account, error = _lookup(request.args.get("name"))
    return error or jsonify({"account": account})


@user_profile_minecraft_bp.route("/api/user/profile/minecraft", methods=["PUT"])
@login_required
@csrf_required
@handle_errors
@limiter.limit("5 per minute; 20 per day")
@user_limit("5 per minute; 20 per day")
def reserve_minecraft():
    """Put the name on the whitelist; the code from the game links it later."""
    steam_id = session["steam_id"]
    db = DatabaseManager()
    try:
        if not server.is_member(db, steam_id):
            return jsonify({"error": NOT_A_MEMBER}), 403
        current = server.minecraft_account(db, steam_id)
        if current:
            message = "Dein Zugang zum Minecraft Server ist gesperrt." if current["blocked"] else "Trenne zuerst deinen aktuellen Minecraft Account."
            return jsonify({"error": message}), 409
        # Do not hold a transaction while waiting for Mojang.
        db.conn.rollback()
        account, error = _lookup((request.get_json(silent=True) or {}).get("name"))
        if error:
            return error
        # Locks, so the checks still hold when the name is saved.
        state = server.advance(db)
        if server.minecraft_taken(db, account["uuid"]):
            db.conn.commit()
            return jsonify({"error": ALREADY_LINKED}), 409
        if not server.minecraft_account(db, steam_id):
            server.reserve_minecraft(db, steam_id, account, generate_verification_code(), server.utc_now())
        return _respond(db, state)
    finally:
        db.close()


@user_profile_minecraft_bp.route("/api/user/profile/minecraft/confirm", methods=["POST"])
@login_required
@csrf_required
@handle_errors
@limiter.limit("5 per minute; 30 per day")
@user_limit("5 per minute; 30 per day")
def confirm_minecraft():
    code = str((request.get_json(silent=True) or {}).get("code") or "").strip()
    db = DatabaseManager()
    try:
        state = server.advance(db)
        if not server.confirm_minecraft(db, session["steam_id"], code):
            db.conn.commit()
            return jsonify({"error": "Der Code stimmt nicht."}), 400
        return _respond(db, state)
    finally:
        db.close()


@user_profile_minecraft_bp.route("/api/user/profile/minecraft", methods=["DELETE"])
@login_required
@csrf_required
@handle_errors
@limiter.limit("5 per minute")
@user_limit("5 per minute")
def unlink_minecraft():
    db = DatabaseManager()
    try:
        # A blocked account stays, otherwise unlinking would lift the block.
        db.cursor.execute(
            "DELETE FROM minecraft_account WHERE steam_id = %s AND blocked = 0", (session["steam_id"],)
        )
        removed = db.cursor.rowcount
        db.conn.commit()
        if not removed:
            return jsonify({"error": "Es ist kein Minecraft Account verbunden, den du trennen kannst."}), 409
        return _respond(db, server.advance(db))
    finally:
        db.close()
