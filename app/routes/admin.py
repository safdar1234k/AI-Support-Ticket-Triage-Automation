from datetime import datetime, timedelta, timezone

from flask import Blueprint, request
from pymongo.errors import DuplicateKeyError

from ..db import get_db, load_categories, utcnow
from ..schemas import ApiError, OpsContextIn, UserCreateIn, UserPatchIn, ok, parse, serialize, to_object_id
from ..security import hash_password, require_role
from ..services import analytics_service, workflow
from ..services import ticket_service as ts

bp = Blueprint('admin', __name__, url_prefix='/api/admin')
USER_FIELDS = ('name', 'email', 'role', 'active', 'departments', 'availability', 'max_workload')


def _day(value, default):
    if not value:
        return default
    try:
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
    except ValueError:
        raise ApiError(400, 'Dates must look like 2026-11-30.')


def _user_view(u):
    return serialize({'id': u['_id'], **{k: u.get(k) for k in USER_FIELDS}})     # never the password hash


def _check_departments(db, names):
    known = {d['name'] for d in db.departments.find({'active': True})}
    if not set(names) <= known:
        raise ApiError(422, 'Unknown department.')


@bp.get('/analytics')
@require_role('admin', 'supervisor')
def analytics(user):
    end = _day(request.args.get('to'), utcnow() + timedelta(days=1))     # 'to' is exclusive
    start = _day(request.args.get('from'), end - timedelta(days=30))
    if start >= end or end - start > timedelta(days=366):
        raise ApiError(400, 'Choose a period between 1 and 366 days.')
    return ok(analytics_service.build_report(get_db(), start, end))


@bp.get('/departments')
@require_role('admin', 'supervisor')
def list_departments(user):
    db = get_db()
    return ok({'departments': sorted(d['name'] for d in db.departments.find({'active': True})),
               'categories': sorted(load_categories(db))})


@bp.get('/users')
@require_role('admin')
def list_users(user):
    return ok([_user_view(u) for u in get_db().users.find({}, {'password_hash': 0}).sort('email', 1).limit(500)])


@bp.post('/users')
@require_role('admin')
def create_user(user):
    body = parse(UserCreateIn, request.get_json(silent=True))
    db = get_db()
    _check_departments(db, body.departments)
    doc = {'name': body.name, 'email': body.email, 'role': body.role, 'departments': body.departments,
           'password_hash': hash_password(body.password), 'active': True, 'availability': 'available',
           'max_workload': body.max_workload, 'created_at': utcnow()}
    try:
        db.users.insert_one(doc)
    except DuplicateKeyError:
        raise ApiError(409, 'That email address is already in use.')
    ts.log_admin_action(db, user, 'user_created', {'user_id': str(doc['_id']), 'role': body.role})
    return ok(_user_view(doc), 'User created.', 201)


@bp.patch('/users/<user_id>')
@require_role('admin')
def update_user(user, user_id):
    body = parse(UserPatchIn, request.get_json(silent=True))
    changes = body.model_dump(exclude_none=True)
    target = to_object_id(user_id)
    if target == user['_id'] and (changes.get('active') is False or changes.get('role', user['role']) != user['role']):
        raise ApiError(409, 'You cannot disable or demote your own account.')     # protects against locking everyone out
    db = get_db()
    if 'departments' in changes:
        _check_departments(db, changes['departments'])
    if 'password' in changes:
        changes['password_hash'] = hash_password(changes.pop('password'))
    if not changes:
        raise ApiError(422, 'Nothing to update.')
    if db.users.update_one({'_id': target}, {'$set': changes}).matched_count == 0:
        raise ApiError(404, 'User not found.')
    ts.log_admin_action(db, user, 'user_updated', {'user_id': user_id, 'fields': sorted(k for k in changes if k != 'password_hash')})
    return ok(message='User updated.')


@bp.get('/operational-context')
@require_role('admin', 'supervisor')
def get_context(user):
    doc = get_db().settings.find_one({'_id': 'operational_context'}) or {}
    return ok({'verified_outage': bool(doc.get('verified_outage')), 'outage_categories': doc.get('outage_categories', [])})


@bp.put('/operational-context')
@require_role('admin', 'supervisor')
def set_context(user):
    body = parse(OpsContextIn, request.get_json(silent=True))
    db = get_db()
    if set(body.outage_categories) - set(load_categories(db)):
        raise ApiError(422, 'Unknown category.')
    db.settings.update_one({'_id': 'operational_context'}, {'$set': {
        'verified_outage': body.verified_outage, 'outage_categories': body.outage_categories,
        'updated_by': user['_id'], 'updated_at': utcnow()}}, upsert=True)
    ts.log_admin_action(db, user, 'operational_context_updated', {'verified_outage': body.verified_outage, 'categories': body.outage_categories})
    return ok(message='Operational context updated.')


@bp.post('/maintenance')
@require_role('admin', 'supervisor')
def maintenance(user):
    db = get_db()
    result = workflow.run_maintenance(db)
    ts.log_admin_action(db, user, 'maintenance_run', result)
    return ok(result, 'Maintenance completed.')
