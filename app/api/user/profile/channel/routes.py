from flask import Blueprint, jsonify, request, session
from app.utils.database import DatabaseManager
from app.utils.valkey_manager import ValkeyManager
from app.utils.security import csrf_required, limiter, login_required, handle_errors, user_limit

valkey_manager = ValkeyManager()

user_profile_channel_bp = Blueprint('/api/user/profile/channel', __name__)

@user_profile_channel_bp.route('/api/user/profile/channel', methods=['POST'])
@login_required
@csrf_required
@handle_errors
@limiter.limit("3 per 10 minutes")
@user_limit("3 per 10 minutes")
def create_channel():
    payload = request.get_json(silent=True) or {}
    platform = payload.get('platform')
    steam_id = session.get('steam_id')
    
    if not all([platform, steam_id]):
        return jsonify({'error': 'Missing required fields'}), 400
        
    if platform not in ['discord', 'teamspeak']:
        return jsonify({'error': 'Invalid platform'}), 400
    
    db = DatabaseManager()
    query = f"""SELECT level, name, discord_id, teamspeak_id, {platform}_channel
    FROM user
    WHERE steam_id = %s AND steam_id IS NOT NULL
    """

    db.cursor.execute(query, (steam_id,))
    user_data = db.cursor.fetchone()
    if not user_data:
        return jsonify({'error': 'This account has not yet linked his steamid with an account'}), 404

    level, name, discord_id, teamspeak_id, platform_channel = user_data
    
    if platform_channel:
        return jsonify({'error': 'This account already has a channel on this plattform'}), 400
    if level < 21:
        return jsonify({
            'error': 'This account has not reached level 21'
        }), 400
    if platform == 'discord' and discord_id is None or platform == 'teamspeak' and teamspeak_id is None:
        return jsonify({
            'error': 'This account has not yet linked the needed account'
        }), 400
    
    if platform == 'discord':
        channel_id = valkey_manager.create_owned_channel('discord', discord_id, f"{name}'s Channel")
    else:
        channel_id = valkey_manager.create_owned_channel('teamspeak', teamspeak_id, f"{name}'s Channel")
    if not channel_id:
        return jsonify({'error': 'Error creating channel'}), 500

    db.execute_query(f"""
        UPDATE user
        SET {platform}_channel = %s
        WHERE steam_id = %s
    """, (channel_id, steam_id,))

    db.close()

    return jsonify({'message': 'Channel successfully created'}), 200
