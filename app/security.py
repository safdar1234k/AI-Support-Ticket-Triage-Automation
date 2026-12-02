import hmac
import threading
import time
from collections import defaultdict
from functools import wraps

from bson import ObjectId
from bson.errors import InvalidId
from flask import request, session
from werkzeug.security import check_password_hash, generate_password_hash

from .db import get_db
from .schemas import ApiError

_DUMMY_HASH = generate_password_hash('not-a-real-password')
_lock = threading.Lock()
_hits = defaultdict(list)


# ---------- passwords ----------
def hash_password(password):
    return generate_password_hash(password)


def verify_password(user, password):
    # Always run one hash check, even for unknown emails, so response time does not reveal
    # which email addresses are registered.
    stored = user['password_hash'] if user else _DUMMY_HASH
    matches = check_password_hash(stored, password)
    return bool(user) and matches


# ---------- rate limiting (in memory, per process: an MVP limitation) ----------
def enforce_rate_limit(key, limit, per=60):
    now = time.time()
    with _lock:
        hits = [t for t in _hits[key] if now - t < per]   # keep only hits inside the window
        if len(hits) >= limit:
            _hits[key] = hits
            raise ApiError(429, 'Too many requests. Please wait and try again.')
        hits.append(now)
        _hits[key] = hits


def reset_rate_limits():
    with _lock:
        _hits.clear()


# ---------- identity ----------
def current_user():
    # Loaded from MongoDB on every request. The result is cached on the REQUEST (not on flask.g):
    # flask.g belongs to the application context, which tests (and some tools) keep open across
    # several requests, and a user cached there would leak from one request into the next.
    # The session stores just an id, so role changes and disabled accounts apply immediately.
    if 'triage.user' in request.environ:
        return request.environ['triage.user']
    user = None
    uid = session.get('user_id')
    if uid:
        try:
            user = get_db().users.find_one({'_id': ObjectId(uid), 'active': True})
        except InvalidId:
            user = None
    request.environ['triage.user'] = user
    return user


def require_role(*roles):
    # Decorator for API routes. With no roles it means 'any signed-in user'.
    # The route function receives the authenticated user as its first argument.
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = current_user()
            if user is None:
                raise ApiError(401, 'Authentication required.')
            if roles and user['role'] not in roles:
                raise ApiError(403, 'You do not have permission for this action.')
            if request.method not in ('GET', 'HEAD', 'OPTIONS'):
                sent = request.headers.get('X-CSRF-Token', '').encode()
                if not hmac.compare_digest(sent, session.get('csrf', '').encode()):
                    raise ApiError(403, 'Invalid or missing CSRF token.')
            return fn(user, *args, **kwargs)
        return wrapper
    return decorator


def public_user(user):
    # The only shape in which a user is ever sent to a browser (never the hash).
    return {'id': str(user['_id']), 'name': user['name'], 'email': user['email'], 'role': user['role'],
            'departments': user.get('departments', []), 'availability': user.get('availability')}


# ---------- object-level permissions (the table in section 4, as code) ----------
def can_view_ticket(user, ticket):
    role = user['role']
    if role == 'customer':
        return ticket['customer_id'] == user['_id']
    if role == 'supervisor':
        return True
    if role == 'agent':
        if ticket.get('assigned_agent_id') == user['_id']:
            return True
        dept = (ticket.get('final_classification') or {}).get('department')
        return ticket.get('assigned_agent_id') is None and dept in user.get('departments', [])
    return False   # admin: no access to ticket content (least privilege)


def can_work_ticket(user, ticket):
    # Notes, staff replies, status changes, corrections.
    if user['role'] == 'supervisor':
        return True
    return user['role'] == 'agent' and ticket.get('assigned_agent_id') == user['_id']
