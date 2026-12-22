from flask import Blueprint, jsonify, request
from app.utils.database import (
    DatabaseManager,
    get_season_division_achievement_base,
    is_season_division_achievement_type,
    sum_ttt_achievement_levels,
)
from app.utils.security import limiter, handle_errors

ranking_top_bp = Blueprint('ranking_top', __name__)

TOP_DIVISION = 6
TTT_KD_MIN_ROUNDS = 100

@ranking_top_bp.route('/api/ranking/top', methods=['GET'])
@handle_errors
@limiter.limit("60 per minute")
def get_top_ranking():
    period = request.args.get('period', 'total')  # 'total', 'weekly', or 'monthly'
    
    time_column = {
        'weekly': 'weekly_time',
        'monthly': 'monthly_time',
        'total': 'total_time'
    }.get(period, 'total_time')

    db = DatabaseManager()
    query = f"""
    SELECT 
        user.id,
        COALESCE(user.name, 'Unknown') as name,
        COALESCE(user.level, 0) as level,
        (COALESCE(discord_time.{time_column}, 0) + 
            COALESCE(teamspeak_time.{time_column}, 0)) as minutes
    FROM user
    LEFT JOIN time AS discord_time 
        ON user.discord_id = discord_time.platform_uid 
        AND discord_time.platform = 'discord'
    LEFT JOIN time AS teamspeak_time 
        ON user.teamspeak_id = teamspeak_time.platform_uid 
        AND teamspeak_time.platform = 'teamspeak'
    WHERE COALESCE(user.ranking_disabled, 0) = 0
        AND (COALESCE(discord_time.{time_column}, 0) +
            COALESCE(teamspeak_time.{time_column}, 0)) > 0
    ORDER BY minutes DESC
    LIMIT 10
    """
    
    result = db.execute_query(query)
    db.close()
    
    top_players = [
        {
            'id': row[0],
            'name': row[1],
            'level': row[2],
            'minutes': row[3]
        }
        for row in result
    ] if result else []
    
    return jsonify(top_players)


@ranking_top_bp.route('/api/ranking/hall-of-fame', methods=['GET'])
@handle_errors
@limiter.limit("60 per minute")
def get_hall_of_fame():
    db = DatabaseManager()

    def query_top3(sql):
        result = db.execute_query(sql)
        return [{'id': r[0], 'name': r[1], 'level': r[2], 'value': r[3]} for r in result] if result else []

    longest_streak = query_top3("""
        SELECT u.id, COALESCE(u.name,'Unknown'), u.level, MAX(ls.longest_streak) as val
        FROM user u
        INNER JOIN login_streak ls ON
            (ls.platform='discord' AND ls.platform_uid=u.discord_id) OR
            (ls.platform='teamspeak' AND ls.platform_uid=u.teamspeak_id)
        WHERE COALESCE(u.ranking_disabled, 0) = 0
        GROUP BY u.id, u.name, u.level
        ORDER BY val DESC LIMIT 3
    """)

    most_logins = query_top3("""
        SELECT u.id, COALESCE(u.name,'Unknown'), u.level, SUM(ls.logins) as val
        FROM user u
        INNER JOIN login_streak ls ON
            (ls.platform='discord' AND ls.platform_uid=u.discord_id) OR
            (ls.platform='teamspeak' AND ls.platform_uid=u.teamspeak_id)
        WHERE COALESCE(u.ranking_disabled, 0) = 0
        GROUP BY u.id, u.name, u.level
        ORDER BY val DESC LIMIT 3
    """)

    # Achievements are computed from multiple sources, not a single table count.
    # We need to replicate the achievement calculation logic per user.
    ach_query = """
        SELECT
            u.id, COALESCE(u.name,'Unknown') as name, u.level,
            u.discord_id, u.teamspeak_id,
            COALESCE(SUM(CASE WHEN t.platform='discord' THEN t.total_time ELSE 0 END) +
                     SUM(CASE WHEN t.platform='teamspeak' THEN t.total_time ELSE 0 END), 0) as total_time,
            (SELECT MAX(ls2.longest_streak) FROM login_streak ls2
             WHERE (ls2.platform='discord' AND ls2.platform_uid=u.discord_id)
                OR (ls2.platform='teamspeak' AND ls2.platform_uid=u.teamspeak_id)) as longest_streak,
            (SELECT SUM(ls3.logins) FROM login_streak ls3
             WHERE (ls3.platform='discord' AND ls3.platform_uid=u.discord_id)
                OR (ls3.platform='teamspeak' AND ls3.platform_uid=u.teamspeak_id)) as total_logins,
            (SELECT COUNT(DISTINCT CONCAT(ah.day_of_week,'_',ah.time_category))
             FROM activity_heatmap ah
             WHERE ((ah.platform='discord' AND ah.platform_uid=u.discord_id)
                 OR (ah.platform='teamspeak' AND ah.platform_uid=u.teamspeak_id))
               AND ah.activity_minutes > 0) as active_slots,
            (SELECT COUNT(DISTINCT ah2.day_of_week)
             FROM activity_heatmap ah2
             WHERE ((ah2.platform='discord' AND ah2.platform_uid=u.discord_id)
                 OR (ah2.platform='teamspeak' AND ah2.platform_uid=u.teamspeak_id))
               AND ah2.activity_minutes > 0) as active_days,
            COALESCE(ttt.rounds_played, 0) as ttt_rounds_played,
            COALESCE(ttt.rounds_won, 0) as ttt_rounds_won,
            COALESCE(ttt.kills, 0) as ttt_kills
        FROM user u
        LEFT JOIN time t ON
            (t.platform='discord' AND t.platform_uid=u.discord_id) OR
            (t.platform='teamspeak' AND t.platform_uid=u.teamspeak_id)
        LEFT JOIN ttt_player_stats ttt ON ttt.steam_id = u.steam_id
        WHERE COALESCE(u.ranking_disabled, 0) = 0
            AND (u.discord_id IS NOT NULL OR u.teamspeak_id IS NOT NULL OR ttt.steam_id IS NOT NULL)
        GROUP BY u.id, u.name, u.level, u.discord_id, u.teamspeak_id,
                 ttt.rounds_played, ttt.rounds_won, ttt.kills
    """
    ach_rows = db.execute_query(ach_query) or []

    # Get all special achievements in one query
    sa_query = "SELECT platform, platform_id, achievement_type FROM special_achievements"
    sa_rows = db.execute_query(sa_query) or []
    # Build lookup by platform plus ID so equal Discord/TeamSpeak IDs do not collide.
    sa_map = {}
    for platform, pid, atype in sa_rows:
        sa_map.setdefault((platform, str(pid)), set()).add(atype)

    def calc_achievement_count(row):
        (
            uid,
            name,
            level,
            discord_id,
            ts_id,
            total_time,
            longest_streak,
            total_logins,
            active_slots,
            active_days,
            ttt_rounds_played,
            ttt_rounds_won,
            ttt_kills,
        ) = row
        longest_streak = longest_streak or 0
        total_logins = total_logins or 0
        active_slots = active_slots or 0
        active_days = active_days or 0
        total_hours = total_time / 60

        count = 0
        # Streak (4 levels)
        for threshold in [2, 7, 14, 30]:
            if longest_streak >= threshold: count += 1
        # Logins (4 levels)
        for threshold in [2, 30, 365, 3650]:
            if total_logins >= threshold: count += 1
        # Time (4 levels)
        for threshold in [1, 10, 100, 1000]:
            if total_hours >= threshold: count += 1
        # Heatmap (4 levels): 3 days, 5 days, 7 days, all 28 slots
        if active_days >= 3: count += 1
        if active_days >= 5: count += 1
        if active_days >= 7: count += 1
        if active_slots >= 28: count += 1
        # Special achievements from sa_map
        user_sa = set()
        if discord_id: user_sa |= sa_map.get(('discord', str(discord_id)), set())
        if ts_id: user_sa |= sa_map.get(('teamspeak', str(ts_id)), set())
        # Season division markers are stored in season-specific ranges.
        count += sum(1 for achievement_type in user_sa if is_season_division_achievement_type(achievement_type))
        if 1 in user_sa: count += 1   # old member
        if 2 in user_sa: count += 1   # legacy supporter
        if 200 in user_sa: count += 1 # apex
        count += sum_ttt_achievement_levels({
            'rounds_played': ttt_rounds_played,
            'rounds_won': ttt_rounds_won,
            'kills': ttt_kills,
        })
        return {'id': uid, 'name': name, 'level': level, 'value': count}

    scored = [calc_achievement_count(r) for r in ach_rows]
    scored.sort(key=lambda x: x['value'], reverse=True)
    most_achievements = scored[:3]

    most_active_times = query_top3("""
        SELECT u.id, COALESCE(u.name,'Unknown'), u.level,
            COUNT(DISTINCT CONCAT(ah.day_of_week,'_',ah.time_category)) as val
        FROM user u
        INNER JOIN activity_heatmap ah ON
            (ah.platform='discord' AND ah.platform_uid=u.discord_id) OR
            (ah.platform='teamspeak' AND ah.platform_uid=u.teamspeak_id)
        WHERE COALESCE(u.ranking_disabled, 0) = 0
            AND ah.activity_minutes > 0
        GROUP BY u.id, u.name, u.level
        ORDER BY val DESC LIMIT 3
    """)

    oldest_member = query_top3("""
        SELECT u.id, COALESCE(u.name,'Unknown'), u.level,
            DATEDIFF(CURDATE(), DATE(u.created_at)) as val
        FROM user u
        WHERE COALESCE(u.ranking_disabled, 0) = 0
            AND u.created_at IS NOT NULL
        ORDER BY u.created_at ASC LIMIT 3
    """)

    current_streak = query_top3("""
        SELECT u.id, COALESCE(u.name,'Unknown'), u.level, MAX(ls.current_streak) as val
        FROM user u
        INNER JOIN login_streak ls ON
            (ls.platform='discord' AND ls.platform_uid=u.discord_id) OR
            (ls.platform='teamspeak' AND ls.platform_uid=u.teamspeak_id)
        WHERE COALESCE(u.ranking_disabled, 0) = 0
            AND ls.last_login >= CURDATE() - INTERVAL 1 DAY
        GROUP BY u.id, u.name, u.level
        ORDER BY val DESC LIMIT 3
    """)

    most_active_month = query_top3("""
        SELECT u.id, COALESCE(u.name,'Unknown'), u.level, SUM(t.monthly_time) as val
        FROM user u
        INNER JOIN time t ON
            (t.platform='discord' AND t.platform_uid=u.discord_id) OR
            (t.platform='teamspeak' AND t.platform_uid=u.teamspeak_id)
        WHERE COALESCE(u.ranking_disabled, 0) = 0
        GROUP BY u.id, u.name, u.level
        HAVING val > 0
        ORDER BY val DESC LIMIT 3
    """)

    def query_time_of_day(category):
        return query_top3(f"""
            SELECT u.id, COALESCE(u.name,'Unknown'), u.level, SUM(ah.activity_minutes) as val
            FROM user u
            INNER JOIN activity_heatmap ah ON
                (ah.platform='discord' AND ah.platform_uid=u.discord_id) OR
                (ah.platform='teamspeak' AND ah.platform_uid=u.teamspeak_id)
            WHERE COALESCE(u.ranking_disabled, 0) = 0
                AND ah.time_category = '{category}'
            GROUP BY u.id, u.name, u.level
            HAVING val > 0
            ORDER BY val DESC LIMIT 3
        """)

    def query_ttt(expression, min_rounds=1):
        return query_top3(f"""
            SELECT u.id, COALESCE(u.name,'Unknown'), u.level, {expression} as val
            FROM user u
            INNER JOIN ttt_player_stats ttt ON ttt.steam_id = u.steam_id
            WHERE COALESCE(u.ranking_disabled, 0) = 0
                AND ttt.rounds_played >= {min_rounds}
            HAVING val > 0
            ORDER BY val DESC LIMIT 3
        """)

    night_owl = query_time_of_day('night')
    early_bird = query_time_of_day('morning')
    ttt_kills = query_ttt('ttt.kills')
    ttt_wins = query_ttt('ttt.rounds_won')
    ttt_traitor_wins = query_ttt('ttt.traitor_wins')
    # One lucky round must not beat the regulars
    ttt_kd = query_ttt(
        'CAST(ROUND(ttt.kills / GREATEST(ttt.deaths, 1), 2) AS DOUBLE)',
        min_rounds=TTT_KD_MIN_ROUNDS,
    )

    season_champions = _get_season_champions(db)

    db.close()

    return jsonify({
        'most_active_month': most_active_month,
        'night_owl': night_owl,
        'early_bird': early_bird,
        'ttt_kills': ttt_kills,
        'ttt_wins': ttt_wins,
        'ttt_traitor_wins': ttt_traitor_wins,
        'ttt_kd': ttt_kd,
        'season_champions': season_champions,
        'longest_streak': longest_streak,
        'most_logins': most_logins,
        'most_achievements': most_achievements,
        'most_active_times': most_active_times,
        'oldest_member': oldest_member,
        'current_streak': current_streak
    })


def _get_season_champions(db):
    """Players who finished a past season in the highest division, newest season first."""
    first_marker = get_season_division_achievement_base(1) + TOP_DIVISION
    rows = db.execute_query("""
        SELECT DISTINCT sa.achievement_type, u.id, COALESCE(u.name, 'Unknown') AS name, u.level
        FROM special_achievements sa
        INNER JOIN user u ON
            (sa.platform = 'discord' AND sa.platform_id = u.discord_id) OR
            (sa.platform = 'teamspeak' AND sa.platform_id = u.teamspeak_id)
        WHERE COALESCE(u.ranking_disabled, 0) = 0
            AND sa.achievement_type >= %s
            AND MOD(sa.achievement_type, 10) = %s
        ORDER BY sa.achievement_type DESC, u.level DESC, name
    """, (first_marker, TOP_DIVISION)) or []

    seasons = {}
    for achievement_type, user_id, name, level in rows:
        season = (achievement_type - first_marker) // 10 + 1
        seasons.setdefault(season, []).append({'id': user_id, 'name': name, 'level': level})
    return [{'season': season, 'players': players} for season, players in seasons.items()]
