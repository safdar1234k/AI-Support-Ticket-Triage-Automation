import re

from flask import Blueprint, current_app, request

from ..db import get_db, load_categories
from ..schemas import (ApiError, AssignIn, ClassificationIn, DuplicateIn, NoteIn, PriorityIn, ReplyIn, StatusIn,
                       TicketIn, ok, parse, to_object_id)
from ..security import enforce_rate_limit, require_role
from ..services import routing, workflow
from ..services import ticket_service as ts

bp = Blueprint('tickets', __name__, url_prefix='/api')
_KEY = re.compile(r'^[A-Za-z0-9-]{8,64}$')


def _staff(db, user, ticket_id):
    return ok(ts.staff_view(db, ts.get_visible_ticket(db, user, ticket_id)))


@bp.post('/tickets')
@require_role('customer')
def submit_ticket(user):
    enforce_rate_limit('submit:%s' % user['_id'], 10, 3600)      # at most 10 tickets per hour per customer
    key = request.headers.get('Idempotency-Key')
    if key is not None and not _KEY.match(key):
        raise ApiError(400, 'Idempotency-Key must be 8-64 letters, digits or dashes.')
    data = parse(TicketIn, request.get_json(silent=True))
    ticket, created = ts.create_ticket(get_db(), user, data, key)
    if created:
        try:
            workflow.enqueue_triage(ticket['ticket_id'])
        except Exception:
            # The ticket is already saved. A failure to enqueue must never fail the customer's request.
            current_app.logger.exception('Could not enqueue triage for %s', ticket['ticket_id'])
    message = 'Ticket received.' if created else 'Ticket already received.'
    return ok(ts.customer_view(ticket), message, 201 if created else 200)


@bp.get('/tickets/my')
@require_role('customer')
def my_tickets(user):
    return ok(ts.list_my_tickets(get_db(), user))


@bp.get('/tickets/<ticket_id>')
@require_role('customer', 'agent', 'supervisor')
def ticket_detail(user, ticket_id):
    db = get_db()
    ticket = ts.get_visible_ticket(db, user, ticket_id)
    return ok(ts.customer_view(ticket) if user['role'] == 'customer' else ts.staff_view(db, ticket))


@bp.post('/tickets/<ticket_id>/assign')
@require_role('supervisor')
def assign(user, ticket_id):
    body = parse(AssignIn, request.get_json(silent=True))
    agent_id = to_object_id(body.agent_id) if body.agent_id else None
    db = get_db()
    ticket = routing.assign_ticket(db, ticket_id, ts.actor_of(user), agent_id, body.reason)
    if ticket is None:
        raise ApiError(409, 'No eligible agent is available for this ticket.')
    return ok(ts.staff_view(db, ticket), 'Ticket assigned.')


@bp.get('/supervisor/workload')
@require_role('supervisor', 'admin')
def workload(user):
    db = get_db()
    return ok({'agents': routing.workload_report(db), 'unassigned_by_department': routing.unassigned_by_department(db)})


@bp.get('/agent/meta')
@require_role('agent', 'supervisor')
def agent_meta(user):
    db = get_db()
    agents = []
    if user['role'] == 'supervisor':      # the assign dropdown is for supervisors only
        agents = [{'id': str(a['_id']), 'name': a['name'], 'departments': a.get('departments', [])}
                  for a in db.users.find({'role': 'agent', 'active': True}).sort('name', 1)]
    return ok({'categories': sorted(load_categories(db)), 'agents': agents})


@bp.get('/agent/tickets')
@require_role('agent', 'supervisor')
def agent_tickets(user):
    return ok(ts.agent_queue(get_db(), user, request.args.get('view', 'assigned')))


@bp.patch('/tickets/<ticket_id>/classification')
@require_role('agent', 'supervisor')
def correct_classification(user, ticket_id):
    body = parse(ClassificationIn, request.get_json(silent=True))
    changed, rerouted = workflow.correct_classification(get_db(), user, ticket_id, body.category, body.reason)
    # We cannot return the ticket view here: after a re-route the agent may no longer be allowed to see it.
    return ok({'changed': changed, 'rerouted': rerouted}, 'Classification reviewed.')


@bp.patch('/tickets/<ticket_id>/priority')
@require_role('agent', 'supervisor')
def set_priority(user, ticket_id):
    body = parse(PriorityIn, request.get_json(silent=True))
    db = get_db()
    ts.change_priority(db, user, ticket_id, body.priority, body.reason)
    return _staff(db, user, ticket_id)


@bp.patch('/tickets/<ticket_id>/status')
@require_role('agent', 'supervisor')
def set_status(user, ticket_id):
    body = parse(StatusIn, request.get_json(silent=True))
    db = get_db()
    ts.change_status(db, user, ticket_id, body.status, body.resolution_summary, body.reason)
    return _staff(db, user, ticket_id)


@bp.post('/tickets/<ticket_id>/notes')
@require_role('agent', 'supervisor')
def add_note(user, ticket_id):
    body = parse(NoteIn, request.get_json(silent=True))
    db = get_db()
    ts.add_note(db, user, ticket_id, body.body)
    return _staff(db, user, ticket_id)


@bp.post('/tickets/<ticket_id>/reply')
@require_role('customer', 'agent', 'supervisor')
def add_reply(user, ticket_id):
    enforce_rate_limit('reply:%s' % user['_id'], 30, 60)
    body = parse(ReplyIn, request.get_json(silent=True))
    if user['role'] == 'customer' and body.request_info:
        raise ApiError(403, 'Customers cannot request information.')
    db = get_db()
    ts.add_reply(db, user, ticket_id, body.body, body.request_info)
    ticket = ts.get_visible_ticket(db, user, ticket_id)
    return ok(ts.customer_view(ticket) if user['role'] == 'customer' else ts.staff_view(db, ticket), 'Reply sent.')


@bp.post('/tickets/<ticket_id>/duplicates')
@require_role('agent', 'supervisor')
def duplicate_decision(user, ticket_id):
    body = parse(DuplicateIn, request.get_json(silent=True))
    db = get_db()
    ts.decide_duplicate(db, user, ticket_id, body.action, body.other_ticket_id)
    return _staff(db, user, ticket_id)
