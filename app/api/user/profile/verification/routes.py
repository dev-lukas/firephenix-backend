import secrets

from flask import Blueprint, jsonify, request, session
from limits import parse_many
from app.utils.database import DatabaseManager
from app.utils.security import csrf_required, limiter, login_required, generate_verification_code, handle_errors, user_limit
from app.utils.valkey_manager import ValkeyManager

user_profile_verification_bp = Blueprint('/api/user/profile/verification/', __name__)

valkey_manager = ValkeyManager()

# Maximum wrong guesses allowed before a verification code is invalidated.
# This caps brute-force attempts per issued code regardless of source IP;
# requesting a new code is itself rate limited and delivers a fresh code.
MAX_VERIFICATION_ATTEMPTS = 5

# Each code makes the bot message the target account, so cap how often any
# one account can be messaged no matter who asks or from where.
VERIFICATION_TARGET_LIMITS = parse_many("2 per 10 minutes; 6 per day")


def target_may_be_messaged(platform, platform_id):
    """Count one message against the target; False once its cap is reached."""
    if not limiter.enabled:
        return True
    return all(
        limiter.limiter.hit(limit, "verify-target", platform, str(platform_id))
        for limit in VERIFICATION_TARGET_LIMITS
    )

@user_profile_verification_bp.route('/api/user/profile/verification/initiate', methods=['POST'])
@login_required
@csrf_required
@handle_errors
@limiter.limit("3 per 10 minutes")
@user_limit("3 per 10 minutes")
def initiate_verification():
    payload = request.get_json(silent=True) or {}
    platform = payload.get('platform')
    platform_id = payload.get('platform_id')
    steam_id = session.get('steam_id')
    
    if not all([platform, platform_id, steam_id]):
        return jsonify({'error': 'Missing required fields'}), 400
        
    if platform not in ['discord', 'teamspeak']:
        return jsonify({'error': 'Invalid platform'}), 400
    
    online_users = valkey_manager.get_online_users(platform)
    if platform == 'discord':
        if int(platform_id) not in online_users:
            return jsonify({'error': 'User not connected'}), 400
    else:
        if platform_id not in online_users:
            return jsonify({'error': 'User not connected'}), 400
    
    db = DatabaseManager()
    existing = db.execute_query(
        f"SELECT steam_id FROM user WHERE {platform}_id = %s AND steam_id IS NOT NULL",
        (platform_id,)
    )

    if existing:
        return jsonify({
            'error': 'This account is already linked to another Steam profile'
        }), 400

    if not target_may_be_messaged(platform, platform_id):
        db.close()
        return jsonify({'error': 'Zu viele Versuche. Bitte warte kurz und versuche es erneut.'}), 429

    verification_code = generate_verification_code()

    db.execute_query("""
        DELETE FROM verification
        WHERE steam_id = %s OR expires_at < NOW()
    """, (steam_id,))
    
    db.execute_query("""
        INSERT INTO verification 
        (steam_id, platform_id, platform, verification_code, expires_at)
        VALUES (%s, %s, %s, %s, DATE_ADD(NOW(), INTERVAL 10 MINUTE))
    """, (steam_id, platform_id, platform, verification_code))
    
    db.close()

    valkey_manager.publish_command(platform, 'send_verification', platform_id=platform_id, code=verification_code)

    return jsonify({'message': 'Verification code sent'})

@user_profile_verification_bp.route('/api/user/profile/verification/verify', methods=['POST'])
@login_required
@csrf_required
@handle_errors
@limiter.limit("3 per minute")
@user_limit("3 per minute")
def verify_code():
    payload = request.get_json(silent=True) or {}
    code = payload.get('code')
    platform = payload.get('platform')
    steam_id = session.get('steam_id')

    if not all([code, platform, steam_id]):
        return jsonify({'error': 'Missing parameter'}), 400
        
    if platform not in ['discord', 'teamspeak']:
        return jsonify({'error': 'Invalid platform'}), 400
    
    db = DatabaseManager()
    result = db.execute_query("""
        SELECT id, platform_id, verification_code, attempts FROM verification
        WHERE steam_id = %s AND platform = %s
        AND expires_at > NOW()
        LIMIT 1
    """, (steam_id, platform))

    if not result:
        return jsonify({'error': 'Invalid or expired code'}), 400

    verification_id, platform_id, expected_code, attempts = result[0]

    # Already exhausted: invalidate and force a fresh code to be requested.
    if attempts >= MAX_VERIFICATION_ATTEMPTS:
        db.execute_query("DELETE FROM verification WHERE id = %s", (verification_id,))
        db.close()
        return jsonify({'error': 'Too many invalid attempts. Please request a new code.'}), 429

    # Constant-time comparison; both sides coerced to str (stored as VARCHAR).
    if not secrets.compare_digest(str(expected_code), str(code)):
        attempts += 1
        if attempts >= MAX_VERIFICATION_ATTEMPTS:
            db.execute_query("DELETE FROM verification WHERE id = %s", (verification_id,))
        else:
            db.execute_query(
                "UPDATE verification SET attempts = %s WHERE id = %s",
                (attempts, verification_id),
            )
        db.close()
        return jsonify({'error': 'Invalid or expired code'}), 400

    try:
        db.cursor.execute("START TRANSACTION")
        db.cursor.execute("""
            DELETE FROM verification
            WHERE steam_id = %s
        """, (steam_id,))
        
        db.cursor.execute("""
            SELECT id, steam_id, discord_id, teamspeak_id, name, level, division,
                   discord_channel, teamspeak_channel, discord_moveable, teamspeak_moveable,
                   COALESCE(ranking_disabled, 0), ranking_disabled_at, ranking_disabled_reason
            FROM user
            WHERE steam_id = %s
        """, (steam_id,))
        existing_users = db.cursor.fetchall()
        
        if not existing_users:
            db.cursor.execute(f"""
                UPDATE user 
                SET steam_id = %s
                WHERE {platform}_id = %s
            """, (steam_id, platform_id))
        
        else:        
            primary_user = min(existing_users, key=lambda x: x[0])
            primary_id = primary_user[0]
            
            db.cursor.execute(f"""
                SELECT level, division, discord_channel, teamspeak_channel, discord_moveable, teamspeak_moveable,
                       COALESCE(ranking_disabled, 0), ranking_disabled_at, ranking_disabled_reason
                FROM user
                WHERE {platform}_id = %s
            """, (platform_id,))
            user_to_merge = db.cursor.fetchall()
            primary_ranking_disabled = bool(primary_user[11])
            primary_ranking_disabled_at = primary_user[12]
            primary_ranking_disabled_reason = primary_user[13]
            
            if user_to_merge:
                merge_level = user_to_merge[0][0] or 1
                merge_division = user_to_merge[0][1] or 1
                merge_discord_channel = user_to_merge[0][2]
                merge_teamspeak_channel = user_to_merge[0][3]
                merge_discord_moveable = user_to_merge[0][4]
                merge_teamspeak_moveable = user_to_merge[0][5]
                merge_ranking_disabled = bool(user_to_merge[0][6])
                merge_ranking_disabled_at = user_to_merge[0][7]
                merge_ranking_disabled_reason = user_to_merge[0][8]
                
                primary_level = primary_user[5] or 1  
                primary_division = primary_user[6] or 1
                primary_discord_channel = primary_user[7]
                primary_teamspeak_channel = primary_user[8]
                primary_discord_moveable = primary_user[9]
                primary_teamspeak_moveable = primary_user[10]
                
                max_level = max(primary_level, merge_level)
                max_division = max(primary_division, merge_division)
                
                final_discord_channel = merge_discord_channel if merge_discord_channel else primary_discord_channel
                final_teamspeak_channel = merge_teamspeak_channel if merge_teamspeak_channel else primary_teamspeak_channel
                final_discord_moveable = merge_discord_moveable if merge_discord_moveable is True else primary_discord_moveable
                final_teamspeak_moveable = merge_teamspeak_moveable if merge_teamspeak_moveable is True else primary_teamspeak_moveable
            else:
                merge_ranking_disabled = False
                merge_ranking_disabled_at = None
                merge_ranking_disabled_reason = None
                max_level = primary_user[5] or 1
                max_division = primary_user[6] or 1
                final_discord_channel = primary_user[7]
                final_teamspeak_channel = primary_user[8]
                final_discord_moveable = primary_user[9]
                final_teamspeak_moveable = primary_user[10]

            final_ranking_disabled = primary_ranking_disabled or merge_ranking_disabled
            final_ranking_disabled_at = primary_ranking_disabled_at or merge_ranking_disabled_at
            final_ranking_disabled_reason = (
                primary_ranking_disabled_reason
                or merge_ranking_disabled_reason
                or ("Merged with ranking-disabled account" if final_ranking_disabled else None)
            )
            
            db.cursor.execute(f"""
                DELETE FROM user
                WHERE id != %s AND {platform}_id = %s
            """, (primary_id, platform_id))
            
            db.cursor.execute(f"""
                UPDATE user
                SET steam_id = %s,
                    {platform}_id = %s,
                    level = %s,
                    division = %s,
                    discord_channel = %s,
                    teamspeak_channel = %s,
                    discord_moveable = %s,
                    teamspeak_moveable = %s,
                    ranking_disabled = %s,
                    ranking_disabled_at = CASE
                        WHEN %s = 1 THEN COALESCE(%s, ranking_disabled_at, CURRENT_TIMESTAMP)
                        ELSE NULL
                    END,
                    ranking_disabled_reason = %s
                WHERE id = %s
            """, (steam_id, platform_id, max_level, max_division, 
                  final_discord_channel, final_teamspeak_channel, 
                  final_discord_moveable, final_teamspeak_moveable,
                  int(final_ranking_disabled), int(final_ranking_disabled),
                  final_ranking_disabled_at, final_ranking_disabled_reason,
                  primary_id))

        db.conn.commit()
        db.close()

        valkey_manager.publish_command(platform, 'check_ranks', platform_id=platform_id)
        
    except Exception as e:
        db.conn.rollback()
        db.close()
        raise RuntimeError(f"Merge failed: {str(e)}")
    
    return jsonify({'message': 'Verification successful'})
