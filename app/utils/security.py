import ipaddress

from flask import request, session, jsonify
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.exceptions import HTTPException, TooManyRequests
from app.config import Config
import secrets
from functools import wraps

from app.utils.logger import RankingLogger

logging = RankingLogger(__name__).get_logger()

def client_rate_key():
    """Rate-limit key per client: IPv4 address, or the /64 for IPv6.

    One IPv6 customer controls a whole /64, so keying on the full address
    lets them rotate past every limit.
    """
    remote = get_remote_address()
    try:
        address = ipaddress.ip_address(remote)
    except ValueError:
        return remote
    if address.version == 6:
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


def steam_rate_key():
    """Rate-limit key per logged-in Steam account (falls back to the client)."""
    steam_id = session.get('steam_id')
    return f"steam:{steam_id}" if steam_id else client_rate_key()


limiter = Limiter(
    client_rate_key,
    storage_uri=Config.LIMITER_STORAGE_URI,
    storage_options={
        "key_prefix": Config.LIMITER_KEY_PREFIX,
        "socket_connect_timeout": 30,
    },
    strategy='fixed-window',
    default_limits=["60 per minute"]
)

def user_limit(limit_value):
    """Limit per Steam account, on top of the per-client limit."""
    return limiter.limit(limit_value, key_func=steam_rate_key)


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'steam_id' not in session:
            return jsonify({'error': 'Unauthorized'}), 401
        return f(*args, **kwargs)
    return decorated_function

def is_admin():
    return str(session.get('steam_id')) in Config.ADMIN_STEAM_IDS

def is_moderator():
    return not is_admin() and str(session.get('steam_id')) in Config.MODERATOR_STEAM_IDS

def is_protected(steam_id):
    """Moderators change neither their own account nor those of the team."""
    return not is_admin() and str(steam_id) in (*Config.ADMIN_STEAM_IDS, *Config.MODERATOR_STEAM_IDS)

def _role_required(f, allowed):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('steam_id'):
            return jsonify({'error': 'Unauthorized'}), 401
        if not allowed():
            return jsonify({'error': 'Forbidden'}), 403
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    return _role_required(f, is_admin)

def team_required(f):
    """For admins and moderators."""
    return _role_required(f, lambda: is_admin() or is_moderator())

def generate_csrf_token() -> str:
    token = secrets.token_urlsafe(32)
    session['csrf_token'] = token
    return token

def csrf_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        expected_token = session.get('csrf_token')
        provided_token = request.headers.get('X-CSRF-Token')
        if not expected_token or not provided_token:
            return jsonify({'error': 'CSRF token missing'}), 403
        if not secrets.compare_digest(expected_token, provided_token):
            return jsonify({'error': 'CSRF token invalid'}), 403
        return f(*args, **kwargs)
    return decorated_function

def handle_errors(f):
    """
    Decorator to handle exceptions in routes and return appropriate error responses.
    Usage: @handle_errors
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        try:
            return f(*args, **kwargs)
        except TooManyRequests:
            return jsonify({'error': 'Zu viele Versuche. Bitte warte kurz und versuche es erneut.'}), 429
        except HTTPException as e:
            return jsonify({'error': e.description}), e.code
        except Exception as e:
            logging.error(f"Error in {f.__name__}: {e}")
            return jsonify({'error': 'Internal Server Error'}), 500
    return decorated_function

def generate_verification_code():
    """Generate a random 6-digit verification code"""
    return f"{secrets.randbelow(1_000_000):06d}"
