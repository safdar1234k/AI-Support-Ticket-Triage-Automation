import json
from datetime import timedelta

import pytest

from app.db import DEFAULT_CATEGORIES, utcnow
from app.services import ai_service, workflow
from conftest import login, make_user

CATS = list(DEFAULT_CATEGORIES)


def good(**override):
    data = {'category': 'Billing & Subscription', 'suggested_priority': 'high',
            'recommended_department': 'Billing Support', 'short_summary': 'Paid but inactive.',
            'reason': 'Payment and service status do not match.', 'confidence': 0.94}
    data.update(override)
    return json.dumps(data)


def _raise(*args):
    raise ai_service.AIProviderError('down')


def _new_ticket(client, db):
    make_user(db, 'customer', 'a@example.test')
    h = login(client, 'a@example.test')
    r = client.post('/api/tickets', headers={**h, 'Idempotency-Key': 'key-12345678'},
                    json={'subject': 'Payment deducted', 'description': 'I paid yesterday but my subscription is inactive.'})
    assert r.status_code == 201
    return r.get_json()['data']['ticket_id']


# ---------- pure validation ----------
def test_parse_accepts_valid_response():
    assert ai_service.parse_response(good(), CATS).category == 'Billing & Subscription'


def test_parse_accepts_code_fenced_json():
    ai_service.parse_response('```json\n' + good() + '\n```', CATS)


@pytest.mark.parametrize('raw', [
    'not json', '[]', good(category='Hacking'), good(confidence=1.5),
    good(suggested_priority='critical'), good(extra_field='x'), json.dumps({'category': 'General Inquiry'}),
])
def test_parse_rejects_bad_responses(raw):
    with pytest.raises(ai_service.AIValidationError):
        ai_service.parse_response(raw, CATS)


# ---------- retries ----------
def test_classify_retries_then_reports_failure(app, monkeypatch):
    calls = []
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: calls.append(1) or _raise())
    with app.app_context():
        out = ai_service.classify('s', 'd', CATS, sleep=lambda seconds: None)
    assert out['ok'] is False and len(calls) == 2          # TestingConfig sets AI_MAX_ATTEMPTS = 2


def test_missing_api_key_is_not_retried(app):
    with app.app_context():
        out = ai_service.classify('s', 'd', CATS, sleep=lambda seconds: None)
    assert out['ok'] is False and out['attempts'] == 1


# ---------- pipeline ----------
def test_ticket_is_saved_when_ai_fails(client, db, monkeypatch):
    monkeypatch.setattr(ai_service, '_call_provider', _raise)
    monkeypatch.setattr(ai_service.time, 'sleep', lambda seconds: None)
    ticket_id = _new_ticket(client, db)
    t = db.tickets.find_one({'ticket_id': ticket_id})
    assert t is not None
    assert t['ai_analysis']['status'] == 'failed' and t['classification_status'] == 'fallback'


def test_valid_ai_response_is_stored_separately(client, db, monkeypatch):
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: good())
    t = db.tickets.find_one({'ticket_id': _new_ticket(client, db)})
    assert t['ai_analysis']['status'] == 'ok' and t['ai_analysis']['category'] == 'Billing & Subscription'
    assert t['classification_status'] == 'completed'


def test_injected_instructions_cannot_force_invalid_output(client, db, monkeypatch):
    # Simulates a model that was tricked into answering outside the allowed categories.
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: good(category='ADMIN OVERRIDE'))
    monkeypatch.setattr(ai_service.time, 'sleep', lambda seconds: None)
    t = db.tickets.find_one({'ticket_id': _new_ticket(client, db)})
    assert t['ai_analysis']['status'] == 'failed'


def test_claim_is_exclusive(client, db, monkeypatch):
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: good())
    ticket_id = _new_ticket(client, db)           # inline triage already finished it
    assert workflow._claim(db, ticket_id) is None


def test_sweeper_requeues_abandoned_ticket(client, db, monkeypatch):
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: good())
    ticket_id = _new_ticket(client, db)
    db.tickets.update_one({'ticket_id': ticket_id}, {'$set': {
        'classification_status': 'processing', 'processing_started_at': utcnow() - timedelta(minutes=10),
        'triage_attempts': 1, 'ai_analysis': None}})
    assert workflow.sweep_pending(db) == 1
    assert db.tickets.find_one({'ticket_id': ticket_id})['classification_status'] == 'completed'
