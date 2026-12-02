import pytest

from app.schemas import ApiError
from app.services import ai_service, routing
from app.services.ticket_service import SYSTEM
from conftest import login, make_ticket, make_user
from test_ai import _new_ticket, good


def agent(db, email, departments=('Billing Support',), **extra):
    return make_user(db, 'agent', email, departments=list(departments), **extra)


def test_picks_the_agent_with_the_lowest_workload(db):
    c = make_user(db, 'customer', 'c@example.test')
    busy, free = agent(db, 'busy@example.test'), agent(db, 'free@example.test')
    for _ in range(2):
        make_ticket(db, c, status='in_progress', assigned_agent_id=busy['_id'])
    t = make_ticket(db, c)
    got = routing.assign_ticket(db, t['ticket_id'], SYSTEM)
    assert got['assigned_agent_id'] == free['_id'] and got['status'] == 'assigned'


def test_ties_are_broken_deterministically_by_email(db):
    c = make_user(db, 'customer', 'c@example.test')
    agent(db, 'b@example.test'), agent(db, 'a@example.test')
    t = make_ticket(db, c)
    got = routing.assign_ticket(db, t['ticket_id'], SYSTEM)
    assert db.users.find_one({'_id': got['assigned_agent_id']})['email'] == 'a@example.test'


def test_ineligible_agents_are_never_chosen(db):
    c = make_user(db, 'customer', 'c@example.test')
    agent(db, 'away@example.test', availability='away')
    agent(db, 'off@example.test', active=False)
    agent(db, 'wrongdept@example.test', departments=('Order Support',))
    full = agent(db, 'full@example.test', max_workload=1)
    make_ticket(db, c, status='in_progress', assigned_agent_id=full['_id'])
    t = make_ticket(db, c)
    assert routing.assign_ticket(db, t['ticket_id'], SYSTEM) is None
    stored = db.tickets.find_one({'ticket_id': t['ticket_id']})
    assert stored['status'] == 'open' and stored['assigned_agent_id'] is None
    assert db.ticket_events.count_documents({'ticket_id': t['ticket_id'], 'type': 'assignment_deferred'}) == 1


def test_resolved_tickets_do_not_count_toward_workload(db):
    c = make_user(db, 'customer', 'c@example.test')
    a = agent(db, 'a@example.test', max_workload=1)
    make_ticket(db, c, status='resolved', assigned_agent_id=a['_id'])
    t = make_ticket(db, c)
    assert routing.assign_ticket(db, t['ticket_id'], SYSTEM)['assigned_agent_id'] == a['_id']


def test_assignment_history_is_recorded(db):
    c = make_user(db, 'customer', 'c@example.test')
    a = agent(db, 'a@example.test')
    t = make_ticket(db, c)
    routing.assign_ticket(db, t['ticket_id'], SYSTEM)
    row = db.ticket_assignments.find_one({'ticket_id': t['ticket_id']})
    assert row['previous_agent_id'] is None and row['new_agent_id'] == a['_id'] and row['reason']


def test_manual_assignment_rules(db):
    c = make_user(db, 'customer', 'c@example.test')
    a, other_dept = agent(db, 'a@example.test'), agent(db, 'o@example.test', departments=('Order Support',))
    t = make_ticket(db, c)
    with pytest.raises(ApiError) as e:
        routing.assign_ticket(db, t['ticket_id'], SYSTEM, other_dept['_id'], 'test')
    assert e.value.status == 422
    routing.assign_ticket(db, t['ticket_id'], SYSTEM, a['_id'], 'test')
    with pytest.raises(ApiError) as e:
        routing.assign_ticket(db, t['ticket_id'], SYSTEM, a['_id'], 'test')
    assert e.value.status == 409


def test_supervisor_can_reassign_but_agent_cannot(app, client, db):
    c = make_user(db, 'customer', 'c@example.test')
    first, second = agent(db, 'a1@example.test'), agent(db, 'a2@example.test')
    make_user(db, 'supervisor', 's@example.test')
    t = make_ticket(db, c, status='assigned', assigned_agent_id=first['_id'])
    body = {'agent_id': str(second['_id']), 'reason': 'rebalancing workload'}
    agent_client = app.test_client()
    assert agent_client.post('/api/tickets/%s/assign' % t['ticket_id'], json=body, headers=login(agent_client, 'a1@example.test')).status_code == 403
    r = client.post('/api/tickets/%s/assign' % t['ticket_id'], json=body, headers=login(client, 's@example.test'))
    assert r.status_code == 200
    row = db.ticket_assignments.find_one({'ticket_id': t['ticket_id']})
    assert row['previous_agent_id'] == first['_id'] and row['new_agent_id'] == second['_id'] and row['reason'] == 'rebalancing workload'


def test_pipeline_assigns_automatically(client, db, monkeypatch):
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: good())
    billing = agent(db, 'billing@example.test')
    t = db.tickets.find_one({'ticket_id': _new_ticket(client, db)})
    assert t['status'] == 'assigned' and t['assigned_agent_id'] == billing['_id']


def test_no_agent_leaves_ticket_open_and_maintenance_assigns_later(client, db, monkeypatch):
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: good())
    ticket_id = _new_ticket(client, db)
    assert db.tickets.find_one({'ticket_id': ticket_id})['status'] == 'open'
    agent(db, 'late@example.test')
    assert routing.assign_unassigned(db) == 1
    assert db.tickets.find_one({'ticket_id': ticket_id})['status'] == 'assigned'
