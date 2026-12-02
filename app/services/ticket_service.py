from datetime import timedelta

from bson import ObjectId
from flask import current_app
from pymongo.errors import DuplicateKeyError

from ..db import load_categories, next_ticket_id, utcnow
from ..schemas import ACTIVE_STATUSES, OPEN_STATUSES, PRIORITY_RANK, ApiError, serialize
from ..security import can_view_ticket, can_work_ticket
from . import notification_service

SYSTEM = {'id': None, 'role': 'system'}     # the actor recorded when the backend itself acts

# Internal status -> what a customer is shown.
CUSTOMER_STATUS = {
    'new': 'received', 'open': 'received', 'assigned': 'received',
    'in_progress': 'in_progress', 'escalated': 'in_progress',
    'pending_customer': 'waiting_for_you', 'resolved': 'resolved', 'closed': 'closed',
}

# Allowed status changes. Anything not listed is illegal. 'closed' is terminal.
TRANSITIONS = {
    'new': {'open', 'escalated'},
    'open': {'assigned', 'escalated'},
    'assigned': {'in_progress', 'escalated'},
    'in_progress': {'pending_customer', 'resolved', 'escalated', 'assigned'},   # 'assigned' = reassignment
    'pending_customer': {'in_progress', 'escalated'},
    'resolved': {'closed', 'in_progress'},                                      # in_progress = reopen
    'escalated': {'in_progress', 'assigned'},
    'closed': set(),
}

USER_TARGETS = {'in_progress', 'resolved', 'closed', 'escalated'}

VIEWS = {   # queue name -> extra filter. Visibility scope is added separately.
    'assigned': lambda u: {'assigned_agent_id': u['_id'] if u['role'] == 'agent' else {'$ne': None}, 'status': {'$in': list(ACTIVE_STATUSES)}},
    'unassigned': lambda u: {'assigned_agent_id': None, 'status': 'open'},
    'high': lambda u: {'final_classification.priority': 'high', 'status': {'$in': list(OPEN_STATUSES)}},
    'urgent': lambda u: {'final_classification.priority': 'urgent', 'status': {'$in': list(OPEN_STATUSES)}},
    'pending': lambda u: {'status': 'pending_customer'},
    'resolved': lambda u: {'status': {'$in': ['resolved', 'closed']}},
    'review': lambda u: {'needs_manual_review': True, 'status': {'$in': list(OPEN_STATUSES)}},
}


def actor_of(user):
    return {'id': user['_id'], 'role': user['role']}


def log_event(db, ticket_id, event_type, actor, data=None):
    # Append-only audit trail. Returns the new event's id (notifications use it for de-duplication).
    result = db.ticket_events.insert_one({'ticket_id': ticket_id, 'type': event_type, 'actor': actor,
                                          'data': data or {}, 'created_at': utcnow()})
    return str(result.inserted_id)


def log_admin_action(db, user, action, data=None):
    db.audit_log.insert_one({'action': action, 'actor': actor_of(user), 'data': data or {}, 'created_at': utcnow()})


def _customer_of(db, ticket):
    return db.users.find_one({'_id': ticket['customer_id']})


def create_ticket(db, customer, data, idempotency_key=None):
    # Returns (ticket, created). created=False means this was a retry of an already-saved ticket.
    key_filter = {'customer_id': customer['_id'], 'idempotency_key': idempotency_key}
    if idempotency_key:
        existing = db.tickets.find_one(key_filter)
        if existing:
            return existing, False
    now = utcnow()
    doc = {
        'ticket_id': next_ticket_id(db),
        'customer_id': customer['_id'],                  # from the session, never from the request
        'subject': data.subject,
        'description': data.description,
        'customer_category_hint': data.category_hint,
        'status': 'new',
        'classification_status': 'pending',
        'triage_attempts': 0,
        'ai_analysis': None,
        'final_classification': None,
        'needs_manual_review': False,
        'possible_duplicates': [],
        'duplicate_decisions': [],
        'linked_tickets': [],
        'assigned_agent_id': None,
        'classification_review': None,
        'replies': [],
        'notes': [],
        'resolution_summary': None,
        'created_at': now,
        'updated_at': now,
    }
    if idempotency_key:
        doc['idempotency_key'] = idempotency_key
    try:
        db.tickets.insert_one(doc)
    except DuplicateKeyError:
        # Two simultaneous retries: the unique index let exactly one win. Return the winner.
        return db.tickets.find_one(key_filter), False
    event_id = log_event(db, doc['ticket_id'], 'ticket_created', actor_of(customer))
    notification_service.notify(db, 'ticket_received', doc['ticket_id'], [customer],
                                'We received your ticket %s' % doc['ticket_id'],
                                'Thanks. Your ticket number is %s. We will email you when there is an update.' % doc['ticket_id'],
                                event_id)
    return doc, True


def get_visible_ticket(db, user, ticket_id):
    ticket = db.tickets.find_one({'ticket_id': ticket_id})
    if ticket is None or not can_view_ticket(user, ticket):
        raise ApiError(404, 'Ticket not found.')        # identical answer for 'missing' and 'not yours'
    return ticket


def customer_view(t):
    # ALLOWLIST: only these fields can ever reach a customer.
    return serialize({
        'ticket_id': t['ticket_id'],
        'subject': t['subject'],
        'description': t['description'],
        'status': CUSTOMER_STATUS[t['status']],
        'category': (t.get('final_classification') or {}).get('category'),
        'resolution_summary': t.get('resolution_summary'),
        'replies': [{'from': 'you' if r['author_role'] == 'customer' else 'support',
                     'body': r['body'], 'created_at': r['created_at']} for r in t.get('replies', [])],
        'created_at': t['created_at'],
        'updated_at': t['updated_at'],
    })


def staff_view(db, t):
    # Staff see everything except the idempotency key, plus the people involved and the history.
    data = {k: v for k, v in t.items() if k not in ('_id', 'idempotency_key')}
    customer = db.users.find_one({'_id': t['customer_id']}, {'name': 1, 'email': 1})
    data['customer'] = {'name': customer['name'], 'email': customer['email']} if customer else None
    data['possible_duplicate'] = bool(t.get('possible_duplicates'))
    data['history'] = list(db.ticket_events.find({'ticket_id': t['ticket_id']}).sort('created_at', 1).limit(200))
    data['assignment_history'] = list(db.ticket_assignments.find({'ticket_id': t['ticket_id']}).sort('created_at', 1))
    return serialize(data)


def list_my_tickets(db, customer):
    cursor = db.tickets.find({'customer_id': customer['_id']}).sort('created_at', -1).limit(100)
    return [customer_view(t) for t in cursor]


def apply_transition(db, ticket_id, expected_from, to_status, actor, extra_set=None, event_data=None):
    # The ONLY low-level way a ticket's status changes. Two checks:
    # 1) is expected_from -> to_status a legal move?  2) is the ticket STILL in expected_from? (compare-and-set)
    if to_status not in TRANSITIONS.get(expected_from, ()):
        raise ApiError(409, 'Changing status from %s to %s is not allowed.' % (expected_from, to_status))
    fields = {'status': to_status, 'updated_at': utcnow(), **(extra_set or {})}
    result = db.tickets.update_one({'ticket_id': ticket_id, 'status': expected_from}, {'$set': fields})
    if result.matched_count == 0:
        raise ApiError(409, 'The ticket changed while you were working on it. Reload and try again.')
    return log_event(db, ticket_id, 'status_changed', actor, {'from': expected_from, 'to': to_status, **(event_data or {})})


def _require_work(user, ticket):
    if not can_work_ticket(user, ticket):
        raise ApiError(403, 'This ticket is not assigned to you.')


def _within_reopen_window(ticket):
    resolved_at = ticket.get('resolved_at')
    return bool(resolved_at) and utcnow() - resolved_at <= timedelta(days=current_app.config['REOPEN_WINDOW_DAYS'])


def _scope_filter(user):
    if user['role'] == 'supervisor':
        return {}
    return {'$or': [{'assigned_agent_id': user['_id']},
                    {'assigned_agent_id': None, 'final_classification.department': {'$in': user.get('departments', [])}}]}


def queue_row(t):
    fc = t.get('final_classification') or {}
    return serialize({'ticket_id': t['ticket_id'], 'subject': t['subject'], 'status': t['status'],
                      'priority': fc.get('priority'), 'category': fc.get('category'), 'department': fc.get('department'),
                      'assigned_agent_id': t.get('assigned_agent_id'), 'needs_manual_review': t.get('needs_manual_review', False),
                      'possible_duplicate': bool(t.get('possible_duplicates')), 'created_at': t['created_at']})


def agent_queue(db, user, view):
    if view not in VIEWS:
        raise ApiError(422, 'view must be one of: ' + ', '.join(sorted(VIEWS)))
    clauses = [c for c in (_scope_filter(user), VIEWS[view](user)) if c]
    rows = list(db.tickets.find({'$and': clauses}).sort('created_at', 1).limit(200))
    # Python's sort is stable, so within one priority the oldest ticket stays first.
    rows.sort(key=lambda t: -PRIORITY_RANK.get((t.get('final_classification') or {}).get('priority'), 1))
    return [queue_row(t) for t in rows]


def add_note(db, user, ticket_id, body):
    ticket = get_visible_ticket(db, user, ticket_id)
    _require_work(user, ticket)
    note = {'id': str(ObjectId()), 'author_id': user['_id'], 'author_name': user['name'], 'body': body, 'created_at': utcnow()}
    db.tickets.update_one({'ticket_id': ticket_id}, {'$push': {'notes': note}, '$set': {'updated_at': note['created_at']}})
    log_event(db, ticket_id, 'note_added', actor_of(user), {'note_id': note['id']})   # the note text is not copied into the audit log


def add_reply(db, user, ticket_id, body, request_info=False):
    ticket = get_visible_ticket(db, user, ticket_id)
    status, now, new_status = ticket['status'], utcnow(), None
    reply = {'author_id': user['_id'], 'author_role': user['role'], 'author_name': user['name'], 'body': body,
             'kind': 'reply', 'created_at': now}
    if user['role'] == 'customer':
        if status == 'closed':
            raise ApiError(409, 'This ticket is closed. Please open a new ticket.')
        if status == 'resolved':
            if not _within_reopen_window(ticket):
                raise ApiError(409, 'This ticket can no longer be reopened. Please open a new ticket.')
            new_status = 'in_progress'
        elif status == 'pending_customer':
            new_status = 'in_progress'
    else:
        _require_work(user, ticket)
        if status not in ('in_progress', 'pending_customer'):
            raise ApiError(409, 'Start work on the ticket before replying to the customer.')
        if request_info:
            if status != 'in_progress':
                raise ApiError(409, 'More information can only be requested while the ticket is in progress.')
            reply['kind'], new_status = 'info_request', 'pending_customer'
    update = {'$push': {'replies': reply}, '$set': {'updated_at': now}}
    if new_status:
        update['$set']['status'] = new_status
    result = db.tickets.update_one({'ticket_id': ticket_id, 'status': status}, update)      # compare-and-set
    if result.matched_count == 0:
        raise ApiError(409, 'The ticket changed while you were working on it. Reload and try again.')
    event_id = log_event(db, ticket_id, 'reply_added', actor_of(user), {'kind': reply['kind']})
    if new_status:
        log_event(db, ticket_id, 'status_changed', actor_of(user), {'from': status, 'to': new_status, 'via': 'reply'})
    if user['role'] == 'customer':
        agent = db.users.find_one({'_id': ticket['assigned_agent_id']}) if ticket.get('assigned_agent_id') else None
        notification_service.notify(db, 'customer_replied', ticket_id, [agent] if agent else [],
                                    'Customer replied on %s' % ticket_id, 'The customer replied on ticket %s.' % ticket_id, event_id)
    else:
        kind = 'info_requested' if reply['kind'] == 'info_request' else 'agent_reply'
        message = ('We need more information on ticket %s. Please sign in to reply.' % ticket_id if kind == 'info_requested'
                   else 'There is a new reply on ticket %s. Please sign in to read it.' % ticket_id)
        notification_service.notify(db, kind, ticket_id, [_customer_of(db, ticket)],
                                    'Update on your ticket %s' % ticket_id, message, event_id)


def change_status(db, user, ticket_id, target, resolution_summary=None, reason=None):
    if target not in USER_TARGETS:
        raise ApiError(422, 'Status can only be set to: ' + ', '.join(sorted(USER_TARGETS)))
    ticket = get_visible_ticket(db, user, ticket_id)
    _require_work(user, ticket)
    current, now, extra, detail = ticket['status'], utcnow(), {}, {}
    if target == 'in_progress':
        if current == 'escalated' and user['role'] != 'supervisor':
            raise ApiError(403, 'Only a supervisor can take a ticket out of escalation.')
        if current == 'resolved':
            if not _within_reopen_window(ticket):
                raise ApiError(409, 'The reopen window has passed.')
            extra['reopened_at'] = now
    elif target == 'resolved':
        if not resolution_summary or len(resolution_summary.strip()) < 10:
            raise ApiError(422, 'A resolution summary of at least 10 characters is required.')
        extra = {'resolution_summary': resolution_summary.strip(), 'resolved_at': now}
    elif target == 'escalated':
        if not reason:
            raise ApiError(422, 'A reason is required to escalate a ticket.')
        extra, detail = {'escalation_reason': reason}, {'reason': reason}
    elif target == 'closed':
        extra = {'closed_at': now}
    event_id = apply_transition(db, ticket_id, current, target, actor_of(user), extra, detail)
    if target in ('resolved', 'closed'):
        notification_service.notify(db, 'ticket_' + target, ticket_id, [_customer_of(db, ticket)],
                                    'Your ticket %s is %s' % (ticket_id, target),
                                    'Ticket %s is now %s. Sign in to see the details.' % (ticket_id, target), event_id)
    elif target == 'escalated':
        notification_service.notify(db, 'ticket_escalated', ticket_id, notification_service.supervisors(db),
                                    'Escalated: %s' % ticket_id, 'Ticket %s was escalated.' % ticket_id, event_id)


def correct_classification(db, user, ticket_id, category, reason):
    # Returns (changed, department_changed). Saying the same category again is a *confirmation*.
    ticket = get_visible_ticket(db, user, ticket_id)
    _require_work(user, ticket)
    current = ticket.get('final_classification')
    if not current:
        raise ApiError(409, 'This ticket is still being processed.')
    categories = load_categories(db)
    if category not in categories:
        raise ApiError(422, 'Unknown category.')
    changed = category != current['category']
    department = categories[category]
    now = utcnow()
    fields = {'classification_review': {'by': user['_id'], 'at': now, 'changed': changed, 'from_category': current['category'],
                                        'to_category': category, 'ai_category': (ticket.get('ai_analysis') or {}).get('category')},
              'needs_manual_review': False, 'updated_at': now}
    if changed:
        fields['final_classification'] = {**current, 'category': category, 'department': department,
                                          'decision_source': 'agent_correction', 'reason': reason}
    db.tickets.update_one({'ticket_id': ticket_id}, {'$set': fields})
    log_event(db, ticket_id, 'classification_reviewed', actor_of(user),
              {'from': current['category'], 'to': category, 'changed': changed, 'reason': reason})
    return changed, department != current['department']


def change_priority(db, user, ticket_id, priority, reason):
    ticket = get_visible_ticket(db, user, ticket_id)
    _require_work(user, ticket)
    if priority == 'urgent' and user['role'] != 'supervisor':
        raise ApiError(403, 'Only a supervisor can set urgent priority.')
    current = ticket.get('final_classification')
    if not current:
        raise ApiError(409, 'This ticket is still being processed.')
    if current['priority'] == priority:
        raise ApiError(409, 'The priority is already %s.' % priority)
    db.tickets.update_one({'ticket_id': ticket_id}, {'$set': {
        'final_classification.priority': priority, 'final_classification.priority_reason': reason,
        'final_classification.priority_changed_by': user['_id'], 'updated_at': utcnow()}})
    event_id = log_event(db, ticket_id, 'priority_changed', actor_of(user), {'from': current['priority'], 'to': priority, 'reason': reason})
    agent_id = ticket.get('assigned_agent_id')
    recipients = []
    if agent_id and agent_id != user['_id']:
        recipients.append(db.users.find_one({'_id': agent_id}))
    if user['role'] == 'agent':
        recipients += notification_service.supervisors(db)
    notification_service.notify(db, 'priority_changed', ticket_id, [r for r in recipients if r],
                                'Priority changed on %s' % ticket_id, 'Ticket %s priority is now %s.' % (ticket_id, priority), event_id)


def decide_duplicate(db, user, ticket_id, action, other_id):
    ticket = get_visible_ticket(db, user, ticket_id)
    _require_work(user, ticket)
    if not any(m['ticket_id'] == other_id for m in ticket.get('possible_duplicates', [])):
        raise ApiError(404, 'That ticket is not a flagged possible duplicate.')   # you cannot link arbitrary tickets
    now = utcnow()
    update = {'$pull': {'possible_duplicates': {'ticket_id': other_id}},
              '$push': {'duplicate_decisions': {'ticket_id': other_id, 'action': action, 'by': user['_id'], 'at': now}},
              '$set': {'updated_at': now}}
    if action == 'link':
        update['$addToSet'] = {'linked_tickets': other_id}
    db.tickets.update_one({'ticket_id': ticket_id}, update)
    if action == 'link':
        db.tickets.update_one({'ticket_id': other_id}, {'$addToSet': {'linked_tickets': ticket_id}})
    log_event(db, ticket_id, 'duplicate_linked' if action == 'link' else 'duplicate_dismissed', actor_of(user), {'other': other_id})
