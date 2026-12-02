import re
from datetime import timedelta
from difflib import SequenceMatcher

from ..db import utcnow
from ..schemas import ACTIVE_STATUSES, OPEN_STATUSES, ApiError
from . import notification_service
from .ticket_service import SYSTEM, TRANSITIONS, log_event

_PUNCT = re.compile(r'[^\w\s]')
_SPACE = re.compile(r'\s+')


# ---------------- duplicate detection ----------------
def normalize(text):
    return _SPACE.sub(' ', _PUNCT.sub(' ', text.lower())).strip()


def similarity(a, b):
    a, b = normalize(a)[:500], normalize(b)[:500]     # cap length: SequenceMatcher is slow on long text
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()        # 0.0 (nothing alike) .. 1.0 (identical)


def find_possible_duplicates(db, ticket, window_days, min_score):
    since = utcnow() - timedelta(days=window_days)
    category = (ticket.get('final_classification') or {}).get('category')
    candidates = db.tickets.find({
        'customer_id': ticket['customer_id'],               # same authenticated customer only
        'ticket_id': {'$ne': ticket['ticket_id']},
        'status': {'$in': list(OPEN_STATUSES)},             # the other ticket must still be open
        'created_at': {'$gte': since},
    }).sort('created_at', -1).limit(50)
    matches = []
    for other in candidates:
        other_category = (other.get('final_classification') or {}).get('category')
        if category and other_category and other_category != category:
            continue                                         # related category required
        score = 0.6 * similarity(ticket['subject'], other['subject']) + 0.4 * similarity(ticket['description'], other['description'])
        if score >= min_score:
            matches.append({'ticket_id': other['ticket_id'], 'score': round(score, 2)})
    matches.sort(key=lambda m: -m['score'])
    return matches[:5]


# ---------------- assignment ----------------
def _active_counts(db, agent_ids):
    rows = db.tickets.aggregate([
        {'$match': {'assigned_agent_id': {'$in': agent_ids}, 'status': {'$in': list(ACTIVE_STATUSES)}}},
        {'$group': {'_id': '$assigned_agent_id', 'n': {'$sum': 1}}}])
    return {r['_id']: r['n'] for r in rows}


def eligible_agents(db, department):
    # Returns eligible agents, best candidate first.
    agents = list(db.users.find({'role': 'agent', 'active': True, 'availability': 'available', 'departments': department}))
    if not agents:
        return []
    counts = _active_counts(db, [a['_id'] for a in agents])
    ranked = []
    for agent in agents:
        load = counts.get(agent['_id'], 0)
        if load < agent.get('max_workload', 0):               # over-capacity agents are excluded
            ranked.append((load, agent['email'], agent))
    ranked.sort(key=lambda row: (row[0], row[1]))             # lowest load, then email (unique, so dicts are never compared)
    return [row[2] for row in ranked]


def assign_ticket(db, ticket_id, actor, agent_id=None, reason='automatic assignment', quiet=False):
    # agent_id=None: backend picks. Returns the updated ticket, or None if no eligible agent exists.
    ticket = db.tickets.find_one({'ticket_id': ticket_id})
    if ticket is None:
        raise ApiError(404, 'Ticket not found.')
    old_status = ticket['status']
    classification = ticket.get('final_classification')
    if not classification or old_status not in ('open', 'assigned', 'in_progress', 'pending_customer', 'escalated'):
        raise ApiError(409, 'This ticket cannot be assigned in its current status.')
    department = classification['department']
    previous = ticket.get('assigned_agent_id')

    if agent_id is None:
        candidates = eligible_agents(db, department)
        if not candidates:
            if not quiet:
                event_id = log_event(db, ticket_id, 'assignment_deferred', actor, {'department': department, 'reason': 'no eligible agent'})
                notification_service.notify(db, 'no_agent_available', ticket_id, notification_service.supervisors(db),
                                            'No agent available for %s' % ticket_id,
                                            'Ticket %s (%s) has no eligible agent and is waiting in the queue.' % (ticket_id, department), event_id)
            return None
        agent = candidates[0]
        if agent['_id'] == previous:
            return ticket                                     # already with the best agent: nothing to do
    else:
        agent = db.users.find_one({'_id': agent_id, 'role': 'agent', 'active': True})
        if agent is None or department not in agent.get('departments', []):
            raise ApiError(422, "That agent is not eligible for this ticket's department.")
        if agent['_id'] == previous:
            raise ApiError(409, 'The ticket is already assigned to that agent.')

    new_status = old_status if old_status == 'pending_customer' else 'assigned'
    if new_status != old_status and new_status not in TRANSITIONS[old_status]:
        raise ApiError(409, 'Cannot assign a ticket that is %s.' % old_status)
    now = utcnow()
    result = db.tickets.update_one(
        {'ticket_id': ticket_id, 'status': old_status, 'assigned_agent_id': previous},     # compare-and-set
        {'$set': {'assigned_agent_id': agent['_id'], 'status': new_status, 'updated_at': now}})
    if result.matched_count == 0:
        raise ApiError(409, 'The ticket changed while it was being assigned. Try again.')
    db.ticket_assignments.insert_one({'ticket_id': ticket_id, 'previous_agent_id': previous, 'new_agent_id': agent['_id'],
                                      'actor': actor, 'reason': reason, 'created_at': now})
    event_id = log_event(db, ticket_id, 'assigned' if previous is None else 'reassigned', actor,
                         {'to': str(agent['_id']), 'from': str(previous) if previous else None, 'reason': reason})
    recipients = [agent]
    if previous is not None:
        old_agent = db.users.find_one({'_id': previous})
        recipients += ([old_agent] if old_agent else []) + notification_service.supervisors(db)
    notification_service.notify(db, 'assigned' if previous is None else 'reassigned', ticket_id, recipients,
                                'Ticket %s assignment update' % ticket_id,
                                'Ticket %s is now assigned to %s.' % (ticket_id, agent['name']), event_id)
    return db.tickets.find_one({'ticket_id': ticket_id})


def assign_unassigned(db, limit=50):
    # Maintenance retry for tickets that found no agent earlier. quiet=True avoids an event every minute.
    rows = db.tickets.find({'status': 'open', 'assigned_agent_id': None, 'final_classification': {'$ne': None}},
                           {'ticket_id': 1}).sort('created_at', 1).limit(limit)
    assigned = 0
    for row in list(rows):
        try:
            if assign_ticket(db, row['ticket_id'], SYSTEM, None, 'maintenance retry', quiet=True):
                assigned += 1
        except ApiError:
            pass
    return assigned


def workload_report(db):
    agents = list(db.users.find({'role': 'agent'}).sort('email', 1))
    counts = _active_counts(db, [a['_id'] for a in agents])
    return [{'id': str(a['_id']), 'name': a['name'], 'departments': a.get('departments', []),
             'availability': a.get('availability'), 'active': a.get('active', False),
             'active_tickets': counts.get(a['_id'], 0), 'max_workload': a.get('max_workload', 0)} for a in agents]


def unassigned_by_department(db):
    rows = db.tickets.aggregate([
        {'$match': {'status': 'open', 'assigned_agent_id': None, 'final_classification': {'$ne': None}}},
        {'$group': {'_id': '$final_classification.department', 'n': {'$sum': 1}}}])
    return {r['_id']: r['n'] for r in rows}
