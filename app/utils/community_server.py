"""The community game server: one game at a time, picked by vote.

It is off until a vote picks a game, and goes off again when nobody plays. The
VM runs the game and calls in every few seconds, and its host asks whether the
VM should be on; everything here only decides that and who may join. ``advance`` moves votes forward and
is called on every request, so no scheduler is needed.
"""

import json
import secrets
from datetime import datetime, timedelta, timezone

from app.config import Config

STATE_COLUMNS = (
    "catalog", "active_game", "desired_game", "running", "players", "online",
    "join_password", "reported_at", "quiet_since", "awake_since", "chosen_at",
    "worlds", "new_world",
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
    state["worlds"] = json.loads(state["worlds"]) if state["worlds"] else []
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
    # What an unreachable VM reported last may be a game from before it slept.
    active = find_game(state["catalog"], state["active_game"]) if is_online(state, now) else None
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
