import secrets

from flask import Blueprint, redirect, render_template, request, session

from ..db import get_db
from ..schemas import ApiError, AvailabilityIn, LoginIn, ok, parse
from ..security import current_user, enforce_rate_limit, public_user, require_role, verify_password

api_bp = Blueprint('auth_api', __name__, url_prefix='/api/auth')
pages_bp = Blueprint('pages', __name__)

HOME = {'customer': '/portal', 'agent': '/agent', 'supervisor': '/agent', 'admin': '/admin'}


@api_bp.post('/login')
def login():
    body = parse(LoginIn, request.get_json(silent=True))
    enforce_rate_limit('login:%s:%s' % (request.remote_addr, body.email), 5, 60)
    user = get_db().users.find_one({'email': body.email, 'active': True})
    if not verify_password(user, body.password):
        raise ApiError(401, 'Invalid email or password.')   # same message for unknown email and wrong password
    session.clear()                                         # drops any pre-login session (prevents session fixation)
    session['user_id'] = str(user['_id'])
    session['csrf'] = secrets.token_hex(16)
    return ok({'user': public_user(user), 'csrf': session['csrf'], 'home': HOME[user['role']]}, 'Logged in.')


@api_bp.post('/logout')
@require_role()
def logout(user):
    session.clear()
    return ok(message='Logged out.')


@api_bp.get('/me')
@require_role()
def me(user):
    return ok({'user': public_user(user), 'csrf': session.get('csrf')})


@api_bp.patch('/availability')
@require_role('agent')
def set_availability(user):
    body = parse(AvailabilityIn, request.get_json(silent=True))
    get_db().users.update_one({'_id': user['_id']}, {'$set': {'availability': body.availability}})
    return ok({'availability': body.availability}, 'Availability updated.')


# ---------- HTML pages ----------
@pages_bp.get('/')
def index():
    user = current_user()
    return redirect(HOME[user['role']] if user else '/login')


@pages_bp.get('/login')
def login_page():
    return render_template('login.html')


def _page(template, *roles):
    # Builds a page route that redirects to /login (not signed in) or / (wrong role).
    def view():
        user = current_user()
        if user is None:
            return redirect('/login')
        if user['role'] not in roles:
            return redirect('/')
        return render_template(template, user=public_user(user), csrf=session['csrf'])
    view.__name__ = 'page_' + template.split('.')[0]
    return view


pages_bp.add_url_rule('/portal', view_func=_page('customer.html', 'customer'))
pages_bp.add_url_rule('/agent', view_func=_page('agent.html', 'agent', 'supervisor'))
pages_bp.add_url_rule('/admin', view_func=_page('admin.html', 'admin', 'supervisor'))
