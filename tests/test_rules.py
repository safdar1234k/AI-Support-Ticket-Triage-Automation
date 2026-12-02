from datetime import timedelta

import pytest

from app.db import DEFAULT_CATEGORIES, utcnow
from app.schemas import ApiError
from app.services import ai_service, policy, routing
from app.services.ticket_service import SYSTEM, TRANSITIONS, apply_transition
from conftest import make_ticket, make_user
from test_ai import _new_ticket, good

NO_OUTAGE = {'verified_outage': False, 'outage_categories': []}


def outcome(category='Billing & Subscription', priority='high', confidence=0.9):
    return {'ok': True, 'error': None, 'analysis': {
        'category': category, 'suggested_priority': priority, 'confidence': confidence,
        'recommended_department': 'Totally Made Up Department', 'short_summary': 's', 'reason': 'r'}}


def decide(out, context=NO_OUTAGE, threshold=0.6):
    return policy.decide_final(out, DEFAULT_CATEGORIES, threshold, context)


# ---------- policy (pure) ----------
def test_department_comes_from_backend_mapping_not_the_ai():
    r = decide(outcome())
    assert (r['category'], r['department'], r['decision_source']) == ('Billing & Subscription', 'Billing Support', 'backend_policy')
    assert r['classification_status'] == 'completed' and r['needs_manual_review'] is False


def test_ai_cannot_grant_urgent_without_verified_outage():
    assert decide(outcome(priority='urgent'))['priority'] == 'high'


def test_verified_outage_allows_and_forces_urgent():
    ctx = {'verified_outage': True, 'outage_categories': ['Technical Support']}
    assert decide(outcome('Technical Support', 'urgent'), ctx)['priority'] == 'urgent'
    assert decide(outcome('Technical Support', 'low'), ctx)['priority'] == 'urgent'
    assert decide(outcome('Billing & Subscription', 'low'), ctx)['priority'] == 'medium'   # other categories unaffected (billing floor)


def test_category_floor_raises_low_priority():
    assert decide(outcome('Account Access', 'low'))['priority'] == 'medium'


def test_invalid_priority_defaults_to_medium():
    assert policy.decide_priority('banana', 'General Inquiry', NO_OUTAGE)[0] == 'medium'


def test_low_confidence_falls_back_and_requires_review():
    r = decide(outcome(confidence=0.3))
    assert (r['category'], r['department']) == ('General Inquiry', 'General Support')
    assert r['needs_manual_review'] is True and r['decision_source'] == 'fallback_low_confidence'


def test_ai_failure_falls_back_and_requires_review():
    r = decide({'ok': False, 'analysis': None, 'error': 'provider: Timeout'})
    assert r['department'] == 'General Support' and r['classification_status'] == 'fallback' and r['needs_manual_review']


# ---------- state machine ----------
def test_allowed_transition_changes_status_and_logs_event(db):
    c = make_user(db, 'customer', 'c@example.test')
    t = make_ticket(db, c, status='new')
    apply_transition(db, t['ticket_id'], 'new', 'open', SYSTEM)
    assert db.tickets.find_one({'ticket_id': t['ticket_id']})['status'] == 'open'
    assert db.ticket_events.count_documents({'ticket_id': t['ticket_id'], 'type': 'status_changed'}) == 1


@pytest.mark.parametrize('src,dst', [('new', 'resolved'), ('open', 'in_progress'), ('closed', 'open'),
                                     ('resolved', 'assigned'), ('pending_customer', 'resolved')])
def test_illegal_transitions_are_rejected(db, src, dst):
    c = make_user(db, 'customer', 'c@example.test')
    t = make_ticket(db, c, status=src)
    with pytest.raises(ApiError) as e:
        apply_transition(db, t['ticket_id'], src, dst, SYSTEM)
    assert e.value.status == 409
    assert db.tickets.find_one({'ticket_id': t['ticket_id']})['status'] == src


def test_closed_is_terminal():
    assert TRANSITIONS['closed'] == set()


def test_stale_expected_status_loses_the_race(db):
    c = make_user(db, 'customer', 'c@example.test')
    t = make_ticket(db, c, status='open')       # the caller believes it is still 'new'
    with pytest.raises(ApiError) as e:
        apply_transition(db, t['ticket_id'], 'new', 'open', SYSTEM)
    assert e.value.status == 409


# ---------- duplicates ----------
def _dups(db, ticket):
    return routing.find_possible_duplicates(db, ticket, 14, 0.6)


def test_similar_open_ticket_of_same_customer_is_flagged(db):
    c = make_user(db, 'customer', 'c@example.test')
    first, second = make_ticket(db, c), make_ticket(db, c)
    assert [m['ticket_id'] for m in _dups(db, second)] == [first['ticket_id']]


def test_other_customer_resolved_old_or_different_tickets_are_not_flagged(db):
    c = make_user(db, 'customer', 'c@example.test')
    d = make_user(db, 'customer', 'd@example.test')
    t = make_ticket(db, c)
    make_ticket(db, d)                                                        # other customer
    make_ticket(db, c, status='resolved')                                     # no longer open
    make_ticket(db, c, created_at=utcnow() - timedelta(days=30))              # outside the window
    make_ticket(db, c, subject='Question about speaker colours', description='Do you sell the blue version of this speaker?')
    other_cat = make_ticket(db, c)
    db.tickets.update_one({'ticket_id': other_cat['ticket_id']}, {'$set': {'final_classification.category': 'Account Access'}})
    assert _dups(db, t) == []


# ---------- pipeline ----------
def test_pipeline_stores_ai_and_final_decisions_separately(client, db, monkeypatch):
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: good(suggested_priority='urgent'))
    t = db.tickets.find_one({'ticket_id': _new_ticket(client, db)})
    assert t['ai_analysis']['suggested_priority'] == 'urgent'          # untouched AI opinion
    assert t['final_classification']['priority'] == 'high'             # backend decision
    assert t['final_classification']['department'] == 'Billing Support'
    assert t['status'] == 'open'
    assert db.ticket_events.count_documents({'ticket_id': t['ticket_id'], 'type': 'classification_decided'}) == 1


def test_pipeline_routes_ai_failure_to_general_support(client, db, monkeypatch):
    def boom(*args):
        raise ai_service.AIProviderError('down')
    monkeypatch.setattr(ai_service, '_call_provider', boom)
    monkeypatch.setattr(ai_service.time, 'sleep', lambda s: None)
    t = db.tickets.find_one({'ticket_id': _new_ticket(client, db)})
    assert t['final_classification']['department'] == 'General Support'
    assert t['needs_manual_review'] is True and t['status'] == 'open'
