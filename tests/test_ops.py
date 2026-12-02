from datetime import timedelta

from app.db import utcnow
from app.services import ai_service, analytics_service, notification_service
from conftest import PASSWORD, login, make_ticket, make_user
from test_ai import _new_ticket, good


def _failing_send(*args):
    raise RuntimeError('smtp down')


# ---------- notifications ----------
def test_submission_and_assignment_create_notifications(client, db, monkeypatch):
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: good())
    make_user(db, 'agent', 'billing@example.test', departments=['Billing Support'])
    ticket_id = _new_ticket(client, db)
    events = {n['event']: n for n in db.notifications.find({'ticket_id': ticket_id})}
    assert set(events) == {'ticket_received', 'assigned'}
    assert events['ticket_received']['recipient_email'] == 'a@example.test' and events['assigned']['recipient_email'] == 'billing@example.test'
    assert all(n['status'] == 'sent' for n in events.values())
    assert 'subscription' not in events['ticket_received']['body']          # no ticket content in email


def test_notification_failure_does_not_undo_the_ticket(client, db, monkeypatch):
    monkeypatch.setattr(notification_service, '_send', _failing_send)
    ticket_id = _new_ticket(client, db)                                      # AI is not configured either: both failures at once
    assert db.tickets.find_one({'ticket_id': ticket_id}) is not None
    note = db.notifications.find_one({'ticket_id': ticket_id, 'event': 'ticket_received'})
    assert note['status'] == 'pending' and note['attempts'] == 1 and note['last_error'] == 'RuntimeError'


def test_retries_are_bounded(client, db, monkeypatch):
    monkeypatch.setattr(notification_service, '_send', _failing_send)
    ticket_id = _new_ticket(client, db)
    for _ in range(5):
        db.notifications.update_many({'status': 'pending'}, {'$set': {'next_attempt_at': utcnow() - timedelta(seconds=1)}})
        notification_service.retry_due(db)
    note = db.notifications.find_one({'ticket_id': ticket_id, 'event': 'ticket_received'})
    assert note['status'] == 'failed' and note['attempts'] == 3             # NOTIFY_MAX_ATTEMPTS


def test_same_event_never_notifies_twice(db):
    user = make_user(db, 'agent', 'x@example.test')
    for _ in range(2):
        notification_service.notify(db, 'assigned', 'TKT-1', [user], 's', 'b', 'event-1')
    assert db.notifications.count_documents({}) == 1


# ---------- analytics ----------
def test_correction_rate_counts_only_reviewed_tickets(db):
    c = make_user(db, 'customer', 'c@example.test')
    review = lambda changed: {'changed': changed, 'ai_category': 'Billing & Subscription'}
    make_ticket(db, c, classification_review=review(True))
    make_ticket(db, c, classification_review=review(False))
    make_ticket(db, c, classification_review=review(False))
    make_ticket(db, c)                                                      # never reviewed: excluded
    report = analytics_service.build_report(db, utcnow() - timedelta(days=1), utcnow() + timedelta(days=1))
    assert report['classification_correction']['reviewed'] == 3
    assert report['classification_correction']['rate'] == 0.333


def test_ai_rates_and_empty_period(db):
    c = make_user(db, 'customer', 'c@example.test')
    make_ticket(db, c, ai_analysis={'status': 'ok'}, classification_status='completed')
    make_ticket(db, c, ai_analysis={'status': 'failed'}, classification_status='fallback')
    make_ticket(db, c, ai_analysis={'status': 'ok'}, classification_status='fallback')
    now = utcnow()
    report = analytics_service.build_report(db, now - timedelta(days=1), now + timedelta(days=1))
    assert (report['ai']['accepted'], report['ai']['failed'], report['ai']['low_confidence_fallback']) == (1, 1, 1)
    assert report['ai']['fallback_rate'] == 0.667
    empty = analytics_service.build_report(db, now - timedelta(days=90), now - timedelta(days=80))
    assert empty['classification_correction']['rate'] is None and empty['ai']['accepted_rate'] is None


# ---------- admin area ----------
def test_analytics_and_user_admin_are_role_restricted(app, db):
    for role in ('customer', 'agent', 'supervisor', 'admin'):
        make_user(db, role, '%s@example.test' % role)
    codes = {}
    for role in ('customer', 'agent', 'supervisor', 'admin'):
        client = app.test_client()
        login(client, '%s@example.test' % role)
        codes[role] = (client.get('/api/admin/analytics').status_code, client.get('/api/admin/users').status_code)
    assert codes == {'customer': (403, 403), 'agent': (403, 403), 'supervisor': (200, 403), 'admin': (200, 200)}


def test_admin_cannot_read_ticket_content(app, db):
    c = make_user(db, 'customer', 'c@example.test')
    make_user(db, 'admin', 'admin@example.test')
    t = make_ticket(db, c)
    client = app.test_client()
    login(client, 'admin@example.test')
    assert client.get('/api/tickets/' + t['ticket_id']).status_code == 403


def test_admin_user_management_rules(client, db):
    admin = make_user(db, 'admin', 'admin@example.test')
    h = login(client, 'admin@example.test')
    body = {'name': 'New Agent', 'email': 'new@example.test', 'password': 'a-long-password', 'role': 'agent', 'departments': ['Billing Support']}
    assert client.post('/api/admin/users', json=body, headers=h).status_code == 201
    assert db.users.find_one({'email': 'new@example.test'})['password_hash'] != 'a-long-password'
    assert client.post('/api/admin/users', json=body, headers=h).status_code == 409             # duplicate email
    assert client.post('/api/admin/users', json={**body, 'email': 'x@example.test', 'password': 'short'}, headers=h).status_code == 422
    assert client.post('/api/admin/users', json={**body, 'email': 'y@example.test', 'departments': ['Nope']}, headers=h).status_code == 422
    assert client.patch('/api/admin/users/%s' % admin['_id'], json={'active': False}, headers=h).status_code == 409
    assert 'password' not in client.get('/api/admin/users').get_data(as_text=True)
    assert db.audit_log.count_documents({'action': 'user_created'}) == 1


def test_verified_outage_makes_new_tickets_urgent(app, client, db, monkeypatch):
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: good(suggested_priority='high'))
    make_user(db, 'supervisor', 's@example.test')
    sup = app.test_client()
    h = login(sup, 's@example.test')
    r = sup.put('/api/admin/operational-context', json={'verified_outage': True, 'outage_categories': ['Billing & Subscription']}, headers=h)
    assert r.status_code == 200
    t = db.tickets.find_one({'ticket_id': _new_ticket(client, db)})
    assert t['final_classification']['priority'] == 'urgent'
