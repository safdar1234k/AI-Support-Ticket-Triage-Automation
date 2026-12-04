import importlib
import re

from pymongo.errors import ServerSelectionTimeoutError

from app.services import ai_service
from conftest import PASSWORD, login, make_ticket, make_user
from test_ai import _new_ticket, good


def test_every_api_route_requires_authentication(app):
    # Iterates the real URL map, so a forgotten decorator on any future route fails this test.
    client = app.test_client()
    public = {'/api/health', '/api/auth/login'}
    checked = 0
    for rule in app.url_map.iter_rules():
        if not rule.rule.startswith('/api/') or rule.rule in public:
            continue
        path = re.sub(r'<[^>]+>', 'x', rule.rule)
        for method in rule.methods - {'HEAD', 'OPTIONS'}:
            response = client.open(path, method=method)
            assert response.status_code == 401, (method, rule.rule, response.status_code)
            checked += 1
    assert checked >= 20          # guards against the loop silently testing nothing


def test_customer_cannot_use_any_staff_action(app, db):
    c = make_user(db, 'customer', 'c@example.test')
    other_agent = make_user(db, 'agent', 'a@example.test', departments=['Billing Support'])
    t = make_ticket(db, c, status='in_progress', assigned_agent_id=other_agent['_id'])
    client = app.test_client()
    h = login(client, 'c@example.test')
    base = '/api/tickets/' + t['ticket_id']
    attempts = [
        client.patch(base + '/priority', json={'priority': 'urgent', 'reason': 'please'}, headers=h),
        client.patch(base + '/status', json={'status': 'resolved', 'resolution_summary': 'resolved by me!!'}, headers=h),
        client.patch(base + '/classification', json={'category': 'General Inquiry', 'reason': 'because'}, headers=h),
        client.post(base + '/assign', json={'agent_id': str(other_agent['_id']), 'reason': 'mine'}, headers=h),
        client.post(base + '/notes', json={'body': 'x'}, headers=h),
        client.post(base + '/duplicates', json={'action': 'link', 'other_ticket_id': 'TKT-1'}, headers=h),
        client.get('/api/agent/tickets', headers=h),
        client.get('/api/supervisor/workload', headers=h),
    ]
    assert [r.status_code for r in attempts] == [403] * len(attempts)


def test_passwords_are_hashed_and_never_returned(app, client, db):
    user = make_user(db, 'admin', 'admin@example.test')
    assert user['password_hash'] != PASSWORD and ':' in user['password_hash']        # werkzeug: 'scrypt:...$salt$hash'
    h = login(client, 'admin@example.test')
    for path in ('/api/auth/me', '/api/admin/users', '/api/admin/analytics', '/api/health'):
        text = client.get(path, headers=h).get_data(as_text=True)
        assert PASSWORD not in text and 'password_hash' not in text


def test_secrets_are_not_exposed_by_any_get_endpoint(app, client, db):
    make_user(db, 'admin', 'admin@example.test')
    login(client, 'admin@example.test')
    for path in ('/api/health', '/api/auth/me', '/api/admin/users', '/api/admin/analytics', '/api/admin/operational-context'):
        text = client.get(path).get_data(as_text=True)
        assert 'test-secret-key' not in text and 'mongodb://' not in text and 'GEMINI' not in text


def test_unknown_ticket_and_forbidden_ticket_look_the_same(app, client, db):
    c = make_user(db, 'customer', 'c@example.test')
    make_user(db, 'customer', 'd@example.test')
    t = make_ticket(db, c)
    login(client, 'd@example.test')
    forbidden = client.get('/api/tickets/' + t['ticket_id'])
    missing = client.get('/api/tickets/TKT-99999')
    assert forbidden.status_code == missing.status_code == 404
    assert forbidden.get_json() == missing.get_json()


def test_script_in_ticket_text_is_stored_as_plain_text(client, db):
    make_user(db, 'customer', 'c@example.test')
    h = login(client, 'c@example.test')
    payload = '<script>alert(1)</script> my subscription is broken'
    r = client.post('/api/tickets', json={'subject': payload, 'description': payload}, headers={**h, 'Idempotency-Key': 'key-12345678'})
    assert r.status_code == 201
    assert r.content_type == 'application/json' and r.get_json()['data']['subject'] == payload   # data, not markup


# ---------- failure scenarios from the blueprint ----------
def test_database_outage_gives_a_controlled_503_and_never_claims_success(app, client, db, monkeypatch):
    make_user(db, 'customer', 'c@example.test')
    h = login(client, 'c@example.test')

    def down():
        raise ServerSelectionTimeoutError('mongo is down')
    monkeypatch.setattr('app.routes.tickets.get_db', down)
    r = client.post('/api/tickets', json={'subject': 'Payment problem', 'description': 'My payment failed twice today.'}, headers=h)
    assert r.status_code == 503 and r.get_json()['success'] is False
    assert 'not completed' in r.get_json()['message'] and 'mongo' not in r.get_json()['message'].lower()


def test_health_reports_unavailable_database(client, monkeypatch):
    monkeypatch.setattr(importlib.import_module('app'), 'ping', lambda: False)
    r = client.get('/api/health')
    assert r.status_code == 503 and r.get_json()['data'] == {'database': 'unavailable'}


def test_unexpected_exception_does_not_leak_details(app, client, db, monkeypatch):
    make_user(db, 'customer', 'c@example.test')
    login(client, 'c@example.test')
    monkeypatch.setattr('app.routes.tickets.ts.list_my_tickets', lambda *a: 1 / 0)
    r = client.get('/api/tickets/my')
    assert r.status_code == 500 and 'division' not in r.get_data(as_text=True).lower()


# ---------- AI behaviour ----------
def test_provider_timeout_falls_back_and_keeps_the_ticket(client, db, monkeypatch):
    def timeout(*args):
        raise TimeoutError('slow')
    monkeypatch.setattr(ai_service, '_call_provider', timeout)
    monkeypatch.setattr(ai_service.time, 'sleep', lambda s: None)
    t = db.tickets.find_one({'ticket_id': _new_ticket(client, db)})
    assert t['ai_analysis']['error'] == 'provider: TimeoutError' and t['final_classification']['department'] == 'General Support'


def test_ambiguous_ticket_with_low_confidence_needs_review(client, db, monkeypatch):
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: good(category='General Inquiry', confidence=0.35, suggested_priority='low'))
    t = db.tickets.find_one({'ticket_id': _new_ticket(client, db)})
    assert t['needs_manual_review'] is True and t['final_classification']['decision_source'] == 'fallback_low_confidence'


def test_very_short_description_is_rejected_before_any_ai_call(client, db, monkeypatch):
    calls = []
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: calls.append(1))
    make_user(db, 'customer', 'c@example.test')
    h = login(client, 'c@example.test')
    r = client.post('/api/tickets', json={'subject': 'Help me', 'description': 'broken'}, headers={**h, 'Idempotency-Key': 'key-12345678'})
    assert r.status_code == 422 and calls == []


def test_admin_can_view_workload_and_departments_but_customer_cannot(app, client, db):
    make_user(db, 'admin', 'admin@example.test')
    make_user(db, 'customer', 'c@example.test')
    h = login(client, 'admin@example.test')
    assert client.get('/api/supervisor/workload', headers=h).status_code == 200
    data = client.get('/api/admin/departments', headers=h).get_json()['data']
    assert 'Billing Support' in data['departments'] and data['categories']
    other = app.test_client()
    h2 = login(other, 'c@example.test')
    assert other.get('/api/admin/departments', headers=h2).status_code == 403
