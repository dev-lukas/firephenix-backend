from flask import Blueprint, jsonify

from app.utils.database import DatabaseManager
from app.utils.security import handle_errors, limiter

ranking_community_bp = Blueprint('ranking_community', __name__)

TIME_CATEGORIES = ('morning', 'noon', 'evening', 'night')
TTT_FIELDS = (
    'players', 'rounds_played', 'kills',
    'innocent_wins', 'detective_wins', 'traitor_wins',
)

# usage_stats has one row per platform and full hour, so summing the user
# counts gives the hours that players spent online.
HOURLY_USERS = """
    SELECT timestamp, SUM(user_count) AS users
    FROM usage_stats
    GROUP BY timestamp
"""


@ranking_community_bp.route('/api/ranking/community', methods=['GET'])
@handle_errors
@limiter.limit("60 per minute")
def get_community():
    """Long-term activity of the whole community."""
    db = DatabaseManager()
    try:
        return jsonify({
            'heatmap': _heatmap(db),
            'days': _days(db),
            'typical_day': _typical_day(db),
            'peak': _peak(db),
            'active': _active_players(db),
            'new_players': _new_players(db),
            'ttt': _ttt(db),
        })
    finally:
        db.close()


def _heatmap(db):
    """Minutes per weekday (0 = Monday) and time of day."""
    heatmap = {
        day: dict.fromkeys(TIME_CATEGORIES, 0)
        for day in range(7)
    }
    rows = db.execute_query("""
        SELECT ah.day_of_week, ah.time_category, SUM(ah.activity_minutes)
        FROM activity_heatmap ah
        INNER JOIN user u ON
            (ah.platform = 'discord' AND ah.platform_uid = u.discord_id) OR
            (ah.platform = 'teamspeak' AND ah.platform_uid = u.teamspeak_id)
        WHERE COALESCE(u.ranking_disabled, 0) = 0
        GROUP BY ah.day_of_week, ah.time_category
    """) or []
    for day, category, minutes in rows:
        heatmap[day][category] = int(minutes or 0)
    return heatmap


def _days(db):
    """Hours spent online on each day of the last year."""
    rows = db.execute_query("""
        SELECT DATE(timestamp) AS day, SUM(user_count)
        FROM usage_stats
        WHERE timestamp >= CURDATE() - INTERVAL 1 YEAR
        GROUP BY day
        ORDER BY day
    """) or []
    return [{'date': day.isoformat(), 'hours': int(hours)} for day, hours in rows]


def _typical_day(db):
    """Average number of users for each hour, over the last 90 days."""
    rows = db.execute_query(f"""
        SELECT HOUR(timestamp) AS hour, AVG(users)
        FROM ({HOURLY_USERS}) hourly
        WHERE timestamp >= CURDATE() - INTERVAL 90 DAY
        GROUP BY hour
    """) or []
    return {hour: round(float(users), 1) for hour, users in rows}


def _peak(db):
    rows = db.execute_query(f"""
        SELECT timestamp, users
        FROM ({HOURLY_USERS}) hourly
        ORDER BY users DESC, timestamp DESC
        LIMIT 1
    """)
    if not rows or not rows[0][1]:
        return None
    return {'date': rows[0][0].date().isoformat(), 'users': int(rows[0][1])}


def _active_players(db):
    rows = db.execute_query("""
        SELECT
            COUNT(DISTINCT CASE WHEN t.weekly_time > 0 THEN u.id END),
            COUNT(DISTINCT CASE WHEN t.monthly_time > 0 THEN u.id END),
            COUNT(DISTINCT CASE WHEN t.season_time > 0 THEN u.id END)
        FROM user u
        INNER JOIN time t ON
            (t.platform = 'discord' AND t.platform_uid = u.discord_id) OR
            (t.platform = 'teamspeak' AND t.platform_uid = u.teamspeak_id)
        WHERE COALESCE(u.ranking_disabled, 0) = 0
    """)
    week, month, season = rows[0] if rows else (0, 0, 0)
    return {'week': week, 'month': month, 'season': season}


def _new_players(db):
    rows = db.execute_query("""
        SELECT YEAR(created_at) AS joined, COUNT(*)
        FROM user
        WHERE COALESCE(ranking_disabled, 0) = 0 AND created_at IS NOT NULL
        GROUP BY joined
        ORDER BY joined
    """) or []
    return [{'year': year, 'count': count} for year, count in rows]


def _ttt(db):
    rows = db.execute_query("""
        SELECT COUNT(*), SUM(ttt.rounds_played), SUM(ttt.kills),
            SUM(ttt.innocent_wins), SUM(ttt.detective_wins), SUM(ttt.traitor_wins)
        FROM ttt_player_stats ttt
        LEFT JOIN user u ON u.steam_id = ttt.steam_id
        WHERE COALESCE(u.ranking_disabled, 0) = 0 AND ttt.rounds_played > 0
    """)
    values = rows[0] if rows else (0,) * len(TTT_FIELDS)
    return {field: int(value or 0) for field, value in zip(TTT_FIELDS, values)}
