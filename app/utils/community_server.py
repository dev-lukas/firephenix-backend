"""The community game server: one game at a time, picked by vote.

The VM runs the game and calls in every few seconds; everything here only
decides what it should run and who may join. ``advance`` moves votes forward and
is called on every request, so no scheduler is needed.
"""

import json
import secrets
from datetime import datetime, timedelta, timezone

from app.config import Config

STATE_COLUMNS = (
    "catalog", "active_game", "desired_game", "running", "players", "online",
    "join_password", "reported_at", "quiet_since",
)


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
        })
    if not games or any(not game["id"] or not game["display_name"] for game in games):
        raise ValueError("invalid catalog")
    return {"groups": groups, "games": games}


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
    state["running"] = bool(state["running"])
    state["online"] = json.loads(state["online"]) if state["online"] else []
    return state


def open_round(db):
    db.cursor.execute(
        "SELECT id, group_id, options, ends_at FROM game_round WHERE status = 'open' ORDER BY id DESC LIMIT 1"
    )
    row = db.cursor.fetchone()
    if not row:
        return None
    return {"id": row[0], "group": row[1], "options": json.loads(row[2]), "ends_at": row[3]}


def start_round(db, options, now, group=None):
    hours = Config.GAME_VARIANT_VOTE_HOURS if group else Config.GAME_VOTE_HOURS
    db.cursor.execute(
        "INSERT INTO game_round (group_id, options, started_at, ends_at) VALUES (%s, %s, %s, %s)",
        (group, json.dumps(options), now, now + timedelta(hours=hours)),
    )
    db.cursor.execute("DELETE FROM game_vote_request")


def set_desired_game(db, state, game_id, now):
    db.cursor.execute(
        "UPDATE gameserver_state SET desired_game = %s, quiet_since = %s WHERE id = 1", (game_id, now)
    )
    state["desired_game"], state["quiet_since"] = game_id, now


def count_votes(db, round_id):
    """Return ({option: votes}, number of voters)."""
    db.cursor.execute(
        "SELECT option_id, COUNT(*) FROM game_ballot WHERE round_id = %s GROUP BY option_id", (round_id,)
    )
    votes = dict(db.cursor.fetchall())
    db.cursor.execute("SELECT COUNT(DISTINCT steam_id) FROM game_ballot WHERE round_id = %s", (round_id,))
    return votes, db.cursor.fetchone()[0]


def pick_winner(options, votes, current):
    """Most votes win. On a tie the current game stays, then catalogue order."""
    best = max((votes.get(option, 0) for option in options), default=0)
    tied = [option for option in options if votes.get(option, 0) == best]
    return current if current in tied else (tied[0] if tied else None)


def finish_round(db, state, vote, now):
    catalog = state["catalog"]
    current = find_game(catalog, state["desired_game"] or state["active_game"])
    votes, voters = count_votes(db, vote["id"])
    winner = None

    if vote["group"]:
        # The group already won, so one of its variants is taken in any case.
        options = [game for game in vote["options"] if find_game(catalog, game)]
        winner = pick_winner(options, votes, current["id"] if current else None)
    elif voters >= Config.GAME_VOTE_MIN_VOTERS:
        known = vote_options(catalog)
        options = [option for option in vote["options"] if option in known]
        winner = pick_winner(options, votes, option_id(current) if current else None)

    db.cursor.execute(
        "UPDATE game_round SET status = 'closed', winner = %s, ends_at = %s WHERE id = %s",
        (winner, now, vote["id"]),
    )
    if winner is None:
        # Nothing changes; wait the full time before asking again.
        db.cursor.execute("UPDATE gameserver_state SET quiet_since = %s WHERE id = 1", (now,))
        state["quiet_since"] = now
    elif vote["group"] or find_game(catalog, winner):
        set_desired_game(db, state, winner, now)
    else:
        variants = group_games(catalog, winner)
        if len(variants) > 1:
            start_round(db, variants, now, group=winner)
        else:
            set_desired_game(db, state, variants[0], now)


def last_round_end(db):
    """End of the last vote that ran to its end; a cancelled one does not count."""
    db.cursor.execute("SELECT MAX(ends_at) FROM game_round WHERE status = 'closed'")
    return db.cursor.fetchone()[0]


def next_vote_from(db):
    """From when a new vote may start, or None if that is possible now or never was one."""
    ended = last_round_end(db)
    return ended + timedelta(days=Config.GAME_VOTE_PAUSE_DAYS) if ended else None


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


def advance(db, now=None):
    """Lock the state, finish or start votes that are due and return the state.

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

    options = vote_options(state["catalog"])
    allowed_from = next_vote_from(db)
    if len(options) < 2 or (allowed_from and now < allowed_from):
        return state
    quiet = (
        is_online(state, now)
        and state["quiet_since"]
        and now - state["quiet_since"] >= timedelta(days=Config.GAME_VOTE_QUIET_DAYS)
    )
    if quiet or count_requests(db, now) >= Config.GAME_VOTE_REQUESTS_NEEDED:
        start_round(db, options, now)
    return state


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
    return {
        "id": vote["id"],
        "group": describe_option(state["catalog"], vote["group"]) if vote["group"] else None,
        "ends_at": iso(vote["ends_at"]),
        "voters": voters,
        "min_voters": None if vote["group"] else Config.GAME_VOTE_MIN_VOTERS,
        "options": [
            {**describe_option(state["catalog"], option), "votes": votes.get(option, 0)}
            for option in vote["options"]
        ],
    }


def describe_server(state, now):
    online = is_online(state, now)
    game = find_game(state["catalog"], state["active_game"])
    desired = find_game(state["catalog"], state["desired_game"])
    switching = bool(online and desired and state["desired_game"] != state["active_game"])
    if not online or not game:
        status = "offline"
    elif switching or not state["running"]:
        status = "starting"
    else:
        status = "online"
    return {
        "status": status,
        "game": game,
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
    allowed_from = next_vote_from(db)
    return {
        "server": describe_server(state, now),
        "options": [describe_option(state["catalog"], option) for option in vote_options(state["catalog"])],
        "vote": describe_vote(db, state),
        "vote_level": Config.GAME_VOTE_MIN_LEVEL,
        "requests": {
            "count": count_requests(db, now),
            "needed": Config.GAME_VOTE_REQUESTS_NEEDED,
            "possible_from": iso(allowed_from) if allowed_from and allowed_from > now else None,
        },
        "me": describe_me(db, state, steam_id, now),
    }
