from datetime import timedelta
 
from app.db import utcnow
from conftest import login, make_ticket, make_user
 
 
def world(db, status='assigned'):
    c = make_user(db, 'customer', 'c@example.test')
    a = make_user(db, 'agent', 'a@example.test', departments=['Billing Support'])
    s = make_user(db, 'supervisor', 's@example.test')
    return c, a, s, make_ticket(db, c, status=status, assigned_agent_id=a['_id'])
 
 
def session_for(app, email):
    client = app.test_client()
    return client, login(client, email)
 
 
def url(ticket, tail=''):
    return '/api/tickets/%s%s' % (ticket['ticket_id'], tail)
 
 
def test_full_ticket_lifecycle(app, db):
    c, a, s, t = world(db)
    agent, ha = session_for(app, 'a@example.test')
    customer, hc = session_for(app, 'c@example.test')
    assert agent.patch(url(t, '/status'), json={'status': 'in_progress'}, headers=ha).status_code == 200
    assert agent.post(url(t, '/notes'), json={'body': 'Checked the billing system'}, headers=ha).status_code == 200
    r = agent.post(url(t, '/reply'), json={'body': 'Please send the payment reference.', 'request_info': True}, headers=ha)
    assert r.status_code == 200
    assert db.tickets.find_one({'ticket_id': t['ticket_id']})['status'] == 'pending_customer'
    assert customer.post(url(t, '/reply'), json={'body': 'Reference ABC123'}, headers=hc).status_code == 200
    assert db.tickets.find_one({'ticket_id': t['ticket_id']})['status'] == 'in_progress'
    assert agent.patch(url(t, '/status'), json={'status': 'resolved'}, headers=ha).status_code == 422       # summary required
    done = agent.patch(url(t, '/status'), json={'status': 'resolved', 'resolution_summary': 'Subscription reactivated manually.'}, headers=ha)
    assert done.status_code == 200
    seen = customer.get(url(t)).get_json()['data']
    assert seen['status'] == 'resolved' and 'reactivated' in seen['resolution_summary'] and len(seen['replies']) == 2
 
 
def test_internal_notes_never_reach_the_customer(app, db):
    c, a, s, t = world(db, status='in_progress')
    agent, ha = session_for(app, 'a@example.test')
    agent.post(url(t, '/notes'), json={'body': 'SECRET-INTERNAL-NOTE'}, headers=ha)
    customer, hc = session_for(app, 'c@example.test')
    assert 'SECRET-INTERNAL-NOTE' not in customer.get(url(t)).get_data(as_text=True)
    assert 'SECRET-INTERNAL-NOTE' not in customer.get('/api/tickets/my').get_data(as_text=True)
 
 
def test_other_agents_cannot_see_or_touch_the_ticket(app, db):
    c, a, s, t = world(db)
    make_user(db, 'agent', 'other@example.test', departments=['Billing Support'])
    other, ho = session_for(app, 'other@example.test')
    assert other.get(url(t)).status_code == 404
    assert other.post(url(t, '/notes'), json={'body': 'x'}, headers=ho).status_code == 404
 
 
def test_agent_can_read_unassigned_ticket_in_department_but_not_work_it(app, db):
    c, a, s, t = world(db)
    free = make_ticket(db, c, status='open')
    agent, ha = session_for(app, 'a@example.test')
    assert agent.get(url(free)).status_code == 200
    assert agent.post(url(free, '/notes'), json={'body': 'x'}, headers=ha).status_code == 403
 
 
def test_only_supervisors_can_set_urgent(app, db):
    c, a, s, t = world(db)
    agent, ha = session_for(app, 'a@example.test')
    sup, hs = session_for(app, 's@example.test')
    body = {'priority': 'urgent', 'reason': 'Customer cannot work at all'}
    assert agent.patch(url(t, '/priority'), json=body, headers=ha).status_code == 403
    assert sup.patch(url(t, '/priority'), json=body, headers=hs).status_code == 200
    event = db.ticket_events.find_one({'ticket_id': t['ticket_id'], 'type': 'priority_changed'})
    assert event['data'] == {'from': 'high', 'to': 'urgent', 'reason': 'Customer cannot work at all'} and event['actor']['role'] == 'supervisor'
 
 
def test_illegal_status_change_is_rejected(app, db):
    c, a, s, t = world(db)
    agent, ha = session_for(app, 'a@example.test')
    assert agent.patch(url(t, '/status'), json={'status': 'closed'}, headers=ha).status_code == 409
    assert agent.patch(url(t, '/status'), json={'status': 'assigned'}, headers=ha).status_code == 422
 
 
def test_correction_records_review_and_reroutes_department(app, db):
    c, a, s, t = world(db)
    tech = make_user(db, 'agent', 'tech@example.test', departments=['Technical Support'])
    agent, ha = session_for(app, 'a@example.test')
    r = agent.patch(url(t, '/classification'), json={'category': 'Technical Support', 'reason': 'It is a login bug'}, headers=ha)
    assert r.get_json()['data'] == {'changed': True, 'rerouted': True}
    stored = db.tickets.find_one({'ticket_id': t['ticket_id']})
    assert stored['final_classification']['department'] == 'Technical Support'
    assert stored['final_classification']['decision_source'] == 'agent_correction'
    assert stored['classification_review']['changed'] is True and stored['assigned_agent_id'] == tech['_id']
 
 
def test_confirming_a_classification_is_a_review_without_change(app, db):
    c, a, s, t = world(db)
    agent, ha = session_for(app, 'a@example.test')
    r = agent.patch(url(t, '/classification'), json={'category': 'Billing & Subscription', 'reason': 'Looks right'}, headers=ha)
    assert r.get_json()['data']['changed'] is False
    assert db.tickets.find_one({'ticket_id': t['ticket_id']})['classification_review']['changed'] is False
    assert agent.patch(url(t, '/classification'), json={'category': 'Nope', 'reason': 'bad'}, headers=ha).status_code == 422
 
 
def test_escalation_needs_a_reason_and_only_a_supervisor_can_release_it(app, db):
    c, a, s, t = world(db, status='in_progress')
    agent, ha = session_for(app, 'a@example.test')
    sup, hs = session_for(app, 's@example.test')
    assert agent.patch(url(t, '/status'), json={'status': 'escalated'}, headers=ha).status_code == 422
    assert agent.patch(url(t, '/status'), json={'status': 'escalated', 'reason': 'Legal threat'}, headers=ha).status_code == 200
    assert agent.patch(url(t, '/status'), json={'status': 'in_progress'}, headers=ha).status_code == 403
    assert sup.patch(url(t, '/status'), json={'status': 'in_progress'}, headers=hs).status_code == 200
 
 
def test_duplicate_link_and_unflagged_ids(app, db):
    c, a, s, t = world(db, status='in_progress')
    other = make_ticket(db, c)
    db.tickets.update_one({'ticket_id': t['ticket_id']}, {'$set': {'possible_duplicates': [{'ticket_id': other['ticket_id'], 'score': 0.9}]}})
    agent, ha = session_for(app, 'a@example.test')
    assert agent.post(url(t, '/duplicates'), json={'action': 'link', 'other_ticket_id': 'TKT-99999'}, headers=ha).status_code == 404
    assert agent.post(url(t, '/duplicates'), json={'action': 'link', 'other_ticket_id': other['ticket_id']}, headers=ha).status_code == 200
    mine = db.tickets.find_one({'ticket_id': t['ticket_id']})
    assert mine['possible_duplicates'] == [] and mine['linked_tickets'] == [other['ticket_id']]
    assert db.tickets.find_one({'ticket_id': other['ticket_id']})['linked_tickets'] == [t['ticket_id']]
 
 
def test_customer_reply_rules_for_closed_and_expired_tickets(app, db):
    c, a, s, t = world(db, status='closed')
    customer, hc = session_for(app, 'c@example.test')
    assert customer.post(url(t, '/reply'), json={'body': 'hello'}, headers=hc).status_code == 409
    old = make_ticket(db, c, status='resolved', resolved_at=utcnow() - timedelta(days=30))
    assert customer.post(url(old, '/reply'), json={'body': 'hello'}, headers=hc).status_code == 409
    fresh = make_ticket(db, c, status='resolved', resolved_at=utcnow() - timedelta(days=1))
    assert customer.post(url(fresh, '/reply'), json={'body': 'still broken'}, headers=hc).status_code == 200
    assert db.tickets.find_one({'ticket_id': fresh['ticket_id']})['status'] == 'in_progress'
 
 
def test_queue_views_are_scoped_to_the_role(app, db):
    c, a, s, t = world(db)
    mine_free = make_ticket(db, c, status='open')
    other_dept = make_ticket(db, c, status='open', final_classification={
        'category': 'Order & Shipping', 'priority': 'low', 'department': 'Order Support', 'decision_source': 'backend_policy', 'reason': 't'})
    agent, ha = session_for(app, 'a@example.test')
    sup, hs = session_for(app, 's@example.test')
    ids = lambda r: sorted(x['ticket_id'] for x in r.get_json()['data'])
    assert ids(agent.get('/api/agent/tickets?view=assigned')) == [t['ticket_id']]
    assert ids(agent.get('/api/agent/tickets?view=unassigned')) == [mine_free['ticket_id']]
    assert ids(sup.get('/api/agent/tickets?view=unassigned')) == sorted([mine_free['ticket_id'], other_dept['ticket_id']])
    assert agent.get('/api/agent/tickets?view=bogus').status_code == 422
 