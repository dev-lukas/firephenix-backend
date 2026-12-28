"""The community game server: one game at a time, picked by vote.

It is off until a vote picks a game, and goes off again when nobody plays. The
VM runs the game and calls in every few seconds, and its host asks whether the
VM should be on; everything here only decides that and who may join. ``advance`` moves votes forward and
is called on every request, so no scheduler is needed.
"""

import json
import math
import secrets
from datetime import datetime, timedelta, timezone

from app.config import Config

STATE_COLUMNS = (
    "catalog", "active_game", "desired_game", "running", "players", "online",
    "join_password", "reported_at", "quiet_since", "awake_since", "chosen_at",
    "worlds", "new_world", "settings_report", "slots",
)
# Ballot entries of the question whether to go on in the saved world.
KEEP_WORLD, NEW_WORLD = "world:keep", "world:new"


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def iso(value):
    return f"{value.isoformat()}Z" if value else None


# -- catalogue ---------------------------------------------------------------

def _text(value, limit):
    return str(value)[:limit] if value else None


def clean_catalog(raw):
    """Keep only the fields we know, in a shape the website can rely on."""
    games = []
    groups = {}
    for group_id, group in (raw.get("groups") or {}).items():
        groups[_text(group_id, 64)] = {
            "display_name": _text(group.get("display_name"), 100) or _text(group_id, 64),
            "description": _text(group.get("description"), 500),
        }
    for game in raw["games"]:
        group = _text(game.get("group"), 64)
        games.append({
            "id": _text(game["id"], 64),
            "display_name": _text(game["display_name"], 100),
            "group": group if group in groups else None,
            "description": _text(game.get("description"), 500),
            "players": int(game.get("players") or 0),
            "join": _text(game.get("join"), 1000),
            "access": _text(game.get("access"), 32),
            "port": int(game.get("port") or 0) or None,
            "settings": clean_settings(game.get("settings") or []),
        })
    if not games or any(not game["id"] or not game["display_name"] for game in games):
        raise ValueError("invalid catalog")
    return {"groups": groups, "games": games}


def clean_settings(groups):
    """The form for admins, as admin.yml in the catalogue describes it."""
    return [{
        "title": _text(group["title"], 100),
        "fields": [clean_field(field) for field in group["fields"]],
    } for group in groups]


def clean_field(raw):
    field = {
        "name": _text(raw["name"], 64), "label": _text(raw["label"], 100), "type": raw["type"],
        "hint": _text(raw.get("hint"), 300), "unit": _text(raw.get("unit"), 32),
        "new_world": raw.get("new_world") is True, "admin_only": raw.get("admin_only") is True,
        "default": raw["default"],
    }
    if raw["type"] == "choice":
        field["choices"] = [
            {"value": choice["value"], "label": _text(choice["label"], 100)} for choice in raw["choices"]
        ]
    elif raw["type"] == "number":
        field |= {key: raw[key] for key in ("min", "max", "step")}
    elif raw["type"] == "text":
        field["max_length"] = int(raw["max_length"])
    if not allowed_value(field, raw["default"]):
        raise ValueError(f"invalid setting {field['name']}")
    return field


def allowed_value(field, value):
    """The same check as on the VM (render.py in the catalogue)."""
    if field["type"] == "switch":
        return isinstance(value, bool)
    if field["type"] == "choice":
        return any(type(choice["value"]) is type(value) and choice["value"] == value for choice in field["choices"])
    if field["type"] == "text":
        return isinstance(value, str) and len(value) <= field["max_length"] and value.isprintable() and "$" not in value
    if field["type"] != "number":
        return False
    whole = all(isinstance(field[key], int) for key in ("min", "max", "step"))
    return (type(value) in ((int,) if whole else (int, float)) and math.isfinite(value)
            and field["min"] <= value <= field["max"])


def value_text(field, value):
    """A dropdown's value as admins know it, everything else as it is."""
    return next((choice["label"] for choice in field.get("choices") or [] if choice["value"] == value), value)


def find_game(catalog, game_id):
    return next((game for game in catalog["games"] if game["id"] == game_id), None)


def option_id(game):
    return game["group"] or game["id"]


def vote_options(catalog):
    """Ids for the first vote: a group counts as one option."""
    return list(dict.fromkeys(option_id(game) for game in catalog["games"]))


def group_games(catalog, group_id):
    return [game["id"] for game in catalog["games"] if game["group"] == group_id]


def describe_option(catalog, option):
    entry = catalog["groups"].get(option) or find_game(catalog, option)
    return {
        "id": option,
        "name": entry["display_name"] if entry else option,
        "description": entry["description"] if entry else None,
    }


# -- state and votes ---------------------------------------------------------

def lock_state(db):
    """Read the state row and lock it, so votes are only ever moved once."""
    db.cursor.execute(
        f"SELECT {', '.join(STATE_COLUMNS)} FROM gameserver_state WHERE id = 1 FOR UPDATE"
    )
    state = dict(zip(STATE_COLUMNS, db.cursor.fetchone()))
    state["catalog"] = json.loads(state["catalog"]) if state["catalog"] else {"groups": {}, "games": []}
    for game in state["catalog"]["games"]:
        # Not there in a catalogue stored before admins could change settings.
        game.setdefault("settings", [])
    state["running"] = bool(state["running"])
    state["online"] = json.loads(state["online"]) if state["online"] else []
    state["worlds"] = json.loads(state["worlds"]) if state["worlds"] else []
    state["settings_report"] = json.loads(state["settings_report"]) if state["settings_report"] else {}
    return state


def open_round(db):
    db.cursor.execute(
        "SELECT id, group_id, options, ends_at, ask_world FROM game_round WHERE status = 'open' ORDER BY id DESC LIMIT 1"
    )
    row = db.cursor.fetchone()
    if not row:
        return None
    return {"id": row[0], "group": row[1], "options": json.loads(row[2]), "ends_at": row[3],
            "ask_world": bool(row[4])}


def start_round(db, state, options, now, group=None, ask_world=False):
    if group:
        hours = Config.GAME_VARIANT_VOTE_HOURS
    else:
        hours = Config.GAME_VOTE_HOURS if state["awake_since"] else Config.GAME_VOTE_HOURS_ASLEEP
    db.cursor.execute(
        "INSERT INTO game_round (group_id, options, ask_world, started_at, ends_at) VALUES (%s, %s, %s, %s, %s)",
        (group, json.dumps(options), ask_world, now, now + timedelta(hours=hours)),
    )
    db.cursor.execute("DELETE FROM game_vote_request")


def wake_up(db, state, game_id, now, new_world=False):
    """Run this game, and switch the server on for it if necessary.

    new_world orders a fresh world; None leaves an earlier order as it is.
    """
    if new_world is not None:
        # The VM carries out every order once, so each needs a name of its own.
        state["new_world"] = secrets.token_hex(8) if new_world else None
    state["desired_game"], state["quiet_since"], state["chosen_at"] = game_id, now, now
    state["awake_since"] = state["awake_since"] or now
    db.cursor.execute(
        """UPDATE gameserver_state
        SET desired_game = %s, quiet_since = %s, chosen_at = %s, awake_since = %s, new_world = %s
        WHERE id = 1""",
        (game_id, now, now, state["awake_since"], state["new_world"]),
    )


def go_to_sleep(db, state):
    state["awake_since"] = None
    db.cursor.execute("UPDATE gameserver_state SET awake_since = NULL WHERE id = 1")


def count_votes(db, round_id):
    """Return ({option: votes}, number of voters)."""
    db.cursor.execute(
        "SELECT option_id, COUNT(*) FROM game_ballot WHERE round_id = %s GROUP BY option_id", (round_id,)
    )
    votes = dict(db.cursor.fetchall())
    db.cursor.execute("SELECT COUNT(DISTINCT steam_id) FROM game_ballot WHERE round_id = %s", (round_id,))
    return votes, db.cursor.fetchone()[0]


def leaders(options, votes):
    """The options with the most votes."""
    best = max((votes.get(option, 0) for option in options), default=0)
    return [option for option in options if votes.get(option, 0) == best]


def running_option(state, group):
    """The running game as an option of this vote, or None while the server sleeps."""
    game = find_game(state["catalog"], state["desired_game"]) if state["awake_since"] else None
    if not game:
        return None
    return game["id"] if group else option_id(game)


def pick_winner(options, votes, running):
    """Most votes win. On a draw the running game stays, otherwise chance decides."""
    tied = leaders(options, votes)
    if running in tied:
        return running
    return secrets.choice(tied) if tied else None


def finish_round(db, state, vote, now):
    """Count the votes. A second vote may follow about the winner: which variant,
    and whether to start a new world if there is a saved one."""
    catalog = state["catalog"]
    running = running_option(state, vote["group"])
    votes, voters = count_votes(db, vote["id"])
    winner = None

    if vote["group"]:
        # The group already won, so one of its variants is taken in any case.
        options = [game for game in vote["options"] if find_game(catalog, game)]
        winner = pick_winner(options, votes, running)
    elif voters >= Config.GAME_VOTE_MIN_VOTERS:
        known = vote_options(catalog)
        options = [option for option in vote["options"] if option in known]
        winner = pick_winner(options, votes, running)

    db.cursor.execute(
        "UPDATE game_round SET status = 'closed', winner = %s, ends_at = %s WHERE id = %s",
        (winner, now, vote["id"]),
    )
    if winner is None:
        return
    if vote["group"]:
        fresh = votes.get(NEW_WORLD, 0) > votes.get(KEEP_WORLD, 0)
        wake_up(db, state, winner, now, new_world=fresh and winner in state["worlds"])
        return
    games = group_games(catalog, winner) or [winner]
    ask_world = any(game in state["worlds"] for game in games)
    if len(games) > 1 or ask_world:
        start_round(db, state, games, now, group=winner, ask_world=ask_world)
    else:
        wake_up(db, state, games[0], now)


def next_vote_from(state):
    """Until when the running game is safe from a vote, or None while the server sleeps."""
    if not state["awake_since"] or not state["chosen_at"]:
        return None
    return state["chosen_at"] + timedelta(days=Config.GAME_KEEP_DAYS)


def count_requests(db, now):
    db.cursor.execute(
        "SELECT COUNT(*) FROM game_vote_request WHERE created_at > %s",
        (now - timedelta(days=Config.GAME_VOTE_REQUEST_VALID_DAYS),),
    )
    return db.cursor.fetchone()[0]


def is_online(state, now):
    return bool(state["reported_at"]) and (
        now - state["reported_at"] <= timedelta(seconds=Config.GAMESERVER_OFFLINE_AFTER_SECONDS)
    )


def sleeps_from(state):
    """When the server goes off if nobody plays until then, or None."""
    if not state["awake_since"] or not state["quiet_since"]:
        return None
    return state["quiet_since"] + timedelta(days=Config.GAMESERVER_SLEEP_AFTER_DAYS)


def advance(db, now=None):
    """Lock the state, do what is due (votes, going to sleep) and return the state.

    The caller commits.
    """
    now = now or utc_now()
    state = lock_state(db)
    drop_expired_names(db, now)
    vote = open_round(db)
    if vote:
        if now >= vote["ends_at"]:
            finish_round(db, state, vote, now)
        return state

    # Not during a vote: its winner would only switch the server on again.
    if sleeps_from(state) and now >= sleeps_from(state):
        go_to_sleep(db, state)

    options = vote_options(state["catalog"])
    allowed_from = next_vote_from(state)
    if len(options) < 2 or (allowed_from and now < allowed_from):
        return state
    if count_requests(db, now) >= Config.GAME_VOTE_REQUESTS_NEEDED:
        start_round(db, state, options, now)
    return state


# -- game settings -----------------------------------------------------------
#
# The catalogue has the defaults, admins override single values. The VM gets the
# overrides with every report and applies them at the next start of the game.

def game_fields(game):
    return {field["name"]: field for group in game["settings"] for field in group["fields"]}


def all_settings(db):
    db.cursor.execute("SELECT game_id, version, restart_for, overrides FROM gameserver_settings")
    return {
        row[0]: {"version": row[1], "restart_for": row[2], "overrides": json.loads(row[3])}
        for row in db.cursor.fetchall()
    }


def current_overrides(game, saved):
    """The saved values that still fit the catalogue and differ from its default."""
    fields = game_fields(game)
    return {
        name: value for name, value in (saved["overrides"] if saved else {}).items()
        if name in fields and allowed_value(fields[name], value) and value != fields[name]["default"]
    }


def settings_status(state, game_id, saved):
    """default, active, waiting for the next start, or refused by the game."""
    if not saved:
        return "default"
    report = state["settings_report"].get(game_id) or {}
    if report.get("failed") == saved["version"]:
        return "failed"
    return "active" if report.get("used") == saved["version"] else "waiting"


def save_settings(db, state, game, saved, overrides):
    """Store the overrides under a new version, which the caller gets back."""
    report = state["settings_report"].get(game["id"]) or {}
    # Also above what the VM knows, in case this database is older than the VM's files.
    version = max(saved["version"] if saved else 0, report.get("used") or 0, report.get("failed") or 0) + 1
    saved = {"version": version, "restart_for": saved["restart_for"] if saved else None, "overrides": overrides}
    db.cursor.execute(
        """INSERT INTO gameserver_settings (game_id, version, overrides) VALUES (%s, %s, %s)
        ON DUPLICATE KEY UPDATE version = VALUES(version), overrides = VALUES(overrides)""",
        (game["id"], version, json.dumps(overrides)),
    )
    return saved


def restart_status(state, game_id, saved):
    """Whether an ordered restart is under way or did not bring the game back."""
    if settings_status(state, game_id, saved) != "waiting" or saved["restart_for"] != saved["version"]:
        return None
    report = state["settings_report"].get(game_id) or {}
    return "failed" if report.get("gave_up") == saved["version"] else "running"


def order_restart(db, state, game, saved):
    """Restart the running game with its saved settings, which the caller gets back."""
    game_id = game["id"]
    if restart_status(state, game_id, saved) == "running":
        return saved
    if settings_status(state, game_id, saved) != "waiting" or saved["restart_for"] == saved["version"]:
        saved = save_settings(db, state, game, saved, current_overrides(game, saved))
    saved["restart_for"] = saved["version"]
    db.cursor.execute("UPDATE gameserver_settings SET restart_for = version WHERE game_id = %s", (game_id,))
    return saved


def report_refusals(db, state, before):
    """Log it for admins when a game did not start with its new settings."""
    for game_id, entry in state["settings_report"].items():
        game = find_game(state["catalog"], game_id)
        if game and entry["failed"] and entry["failed"] != (before.get(game_id) or {}).get("failed"):
            db.cursor.execute(
                """INSERT INTO admin_audit_log
                    (admin_steam_id, action, target_identifiers, summary, result_status)
                VALUES ('server', 'community_settings_refused', %s, %s, 'failed')""",
                (json.dumps({"game": game_id, "name": game["display_name"]}),
                 json.dumps({"error": "Es läuft mit den vorherigen Einstellungen weiter."})),
            )


def clear_spent(db, state, before):
    """A seed made its world, so the next new world is random again. The version stays,
    because nothing changes for the running game."""
    saved = None
    for game_id, entry in state["settings_report"].items():
        spent = entry["spent"]
        if not spent or spent["id"] == ((before.get(game_id) or {}).get("spent") or {}).get("id"):
            continue
        saved = saved or all_settings(db)
        overrides = saved[game_id]["overrides"] if game_id in saved else {}
        # Unless an admin already entered another one for the world after that.
        left = {name: value for name, value in overrides.items() if spent["values"].get(name) != value}
        if left != overrides:
            db.cursor.execute(
                "UPDATE gameserver_settings SET overrides = %s WHERE game_id = %s", (json.dumps(left), game_id)
            )


# -- people ------------------------------------------------------------------

def is_member(db, steam_id):
    """Only accounts with a linked Discord or TeamSpeak may play."""
    return member_level(db, steam_id) is not None


def member_level(db, steam_id):
    """The level of a member, or None without a linked Discord or TeamSpeak."""
    db.cursor.execute(
        """SELECT COALESCE(level, 0) FROM user
        WHERE steam_id = %s AND (discord_id IS NOT NULL OR teamspeak_id IS NOT NULL)""",
        (steam_id,),
    )
    row = db.cursor.fetchone()
    return row[0] if row else None


# -- Minecraft accounts ------------------------------------------------------
#
# Entering a name puts it on the whitelist, but only as a reservation. Whoever
# joins with it gets a code in the game, and that code links it to the profile.

def drop_expired_names(db, now):
    db.cursor.execute(
        "DELETE FROM minecraft_account WHERE confirmed = 0 AND blocked = 0 AND created_at <= %s",
        (now - timedelta(days=Config.MINECRAFT_CONFIRM_DAYS),),
    )


def minecraft_account(db, steam_id):
    """The account as the website may see it, so without the code."""
    db.cursor.execute(
        """SELECT uuid, name, skin, confirmed, blocked, code_sent_at IS NOT NULL
        FROM minecraft_account WHERE steam_id = %s""",
        (steam_id,),
    )
    row = db.cursor.fetchone()
    if not row:
        return None
    return {
        "uuid": row[0], "name": row[1], "skin": row[2],
        "confirmed": bool(row[3]), "blocked": bool(row[4]), "code_sent": bool(row[5]),
    }


def minecraft_taken(db, uuid):
    """Whether another profile already confirmed the account, or it is blocked."""
    db.cursor.execute(
        "SELECT 1 FROM minecraft_account WHERE uuid = %s AND (confirmed = 1 OR blocked = 1) LIMIT 1", (uuid,)
    )
    return db.cursor.fetchone() is not None


def reserve_minecraft(db, steam_id, account, code, now):
    db.cursor.execute(
        """INSERT INTO minecraft_account (steam_id, uuid, name, skin, code, created_at)
        VALUES (%s, %s, %s, %s, %s, %s)""",
        (steam_id, account["uuid"], account["name"], account["skin"], code, now),
    )


def confirm_minecraft(db, steam_id, code):
    """Link the account if the code is right. Call with the state locked."""
    db.cursor.execute(
        "SELECT uuid, code FROM minecraft_account WHERE steam_id = %s AND confirmed = 0 AND blocked = 0",
        (steam_id,),
    )
    row = db.cursor.fetchone()
    if not row or not row[1] or not secrets.compare_digest(row[1].encode(), str(code).encode()):
        return False
    db.cursor.execute(
        "DELETE FROM minecraft_account WHERE uuid = %s AND steam_id <> %s AND blocked = 0", (row[0], steam_id)
    )
    db.cursor.execute("UPDATE minecraft_account SET confirmed = 1, code = NULL WHERE steam_id = %s", (steam_id,))
    return True


def codes_to_send(db, online, joined, now):
    """Codes for players who just joined, or who entered their name while playing."""
    if not online:
        return []
    db.cursor.execute(
        f"""SELECT m.steam_id, m.uuid, m.name, m.code, m.code_sent_at, u.name
        FROM minecraft_account m JOIN user u ON u.steam_id = m.steam_id
        WHERE m.confirmed = 0 AND m.blocked = 0 AND m.uuid IN ({", ".join(["%s"] * len(online))})""",
        tuple(online),
    )
    due = [row for row in db.cursor.fetchall() if row[4] is None or row[1] in joined]
    for row in due:
        db.cursor.execute("UPDATE minecraft_account SET code_sent_at = %s WHERE steam_id = %s", (now, row[0]))
    return [{"uuid": row[1], "name": row[2], "code": row[3], "profile": row[5]} for row in due]


def whitelist(db):
    db.cursor.execute(
        """SELECT DISTINCT m.uuid, m.name FROM minecraft_account m
        JOIN user u ON u.steam_id = m.steam_id
        WHERE (u.discord_id IS NOT NULL OR u.teamspeak_id IS NOT NULL)
          AND NOT EXISTS (SELECT 1 FROM minecraft_account b WHERE b.uuid = m.uuid AND b.blocked = 1)
        ORDER BY m.name"""
    )
    return [{"uuid": row[0], "name": row[1]} for row in db.cursor.fetchall()]


# -- what the website shows --------------------------------------------------

def describe_vote(db, state):
    vote = open_round(db)
    if not vote:
        return None
    votes, voters = count_votes(db, vote["id"])
    tied = leaders(vote["options"], votes)
    draw = len(tied) > 1 and votes.get(tied[0], 0) > 0
    running = running_option(state, vote["group"])
    return {
        "id": vote["id"],
        "group": describe_option(state["catalog"], vote["group"]) if vote["group"] else None,
        "ends_at": iso(vote["ends_at"]),
        "voters": voters,
        "min_voters": None if vote["group"] else Config.GAME_VOTE_MIN_VOTERS,
        # On a draw: the game that would stay, or None if chance would decide.
        "draw": {
            "stays": describe_option(state["catalog"], running)["name"] if running in tied else None,
        } if draw else None,
        "world": {
            "keep": votes.get(KEEP_WORLD, 0),
            "new": votes.get(NEW_WORLD, 0),
            "games": [game for game in vote["options"] if game in state["worlds"]],
        } if vote["ask_world"] else None,
        "options": [
            {**describe_option(state["catalog"], option), "votes": votes.get(option, 0)}
            for option in vote["options"]
        ],
    }


def describe_server(state, now):
    awake = state["awake_since"]
    online = is_online(state, now)
    # What an unreachable VM reported last may be a game from before it slept.
    active = find_game(state["catalog"], state["active_game"]) if online else None
    desired = find_game(state["catalog"], state["desired_game"])
    switching = bool(active and desired and active != desired)
    game = active or desired
    if not awake:
        status, game, switching = "sleeping", None, False
    elif active and state["running"] and not switching:
        status = "online"
    elif active or now - awake <= timedelta(minutes=Config.GAMESERVER_WAKE_UP_MINUTES):
        status = "starting"
    else:
        status = "offline"
    return {
        "status": status,
        "game": {
            **{key: value for key, value in game.items() if key != "settings"},
            # Admins can change the slots, and the VM knows what is in use.
            "players": state["slots"] if status == "online" and state["slots"] else game["players"],
        } if game else None,
        "next_game": desired["display_name"] if switching else None,
        "players": state["players"] if status == "online" else 0,
        "address": Config.COMMUNITY_SERVER_HOST + (f":{game['port']}" if game and game.get("port") else ""),
    }


def describe_me(db, state, steam_id, now):
    if not steam_id:
        return {"authenticated": False, "member": False, "can_vote": False}
    level = member_level(db, steam_id)
    member = level is not None
    vote = open_round(db)
    ballot = []
    if vote:
        db.cursor.execute(
            "SELECT option_id FROM game_ballot WHERE round_id = %s AND steam_id = %s", (vote["id"], steam_id)
        )
        ballot = [row[0] for row in db.cursor.fetchall()]
    db.cursor.execute(
        "SELECT 1 FROM game_vote_request WHERE steam_id = %s AND created_at > %s",
        (steam_id, now - timedelta(days=Config.GAME_VOTE_REQUEST_VALID_DAYS)),
    )
    requested = db.cursor.fetchone() is not None
    return {
        "authenticated": True,
        "member": member,
        "can_vote": member and level >= Config.GAME_VOTE_MIN_LEVEL,
        "ballot": ballot,
        "requested": requested,
        "minecraft": minecraft_account(db, steam_id),
        "join_password": state["join_password"] if member else None,
    }


def describe(db, state, steam_id, now=None):
    now = now or utc_now()
    allowed_from = next_vote_from(state)
    vote = describe_vote(db, state)
    sleeps = None if vote else sleeps_from(state)
    if sleeps and now < sleeps - timedelta(days=Config.GAMESERVER_SLEEP_NOTICE_DAYS):
        sleeps = None
    return {
        "server": {**describe_server(state, now), "sleeps_from": iso(sleeps)},
        "options": [describe_option(state["catalog"], option) for option in vote_options(state["catalog"])],
        "vote": vote,
        "vote_level": Config.GAME_VOTE_MIN_LEVEL,
        "requests": {
            "count": count_requests(db, now),
            "needed": Config.GAME_VOTE_REQUESTS_NEEDED,
            "possible_from": iso(allowed_from) if allowed_from and allowed_from > now else None,
        },
        "me": describe_me(db, state, steam_id, now),
    }
