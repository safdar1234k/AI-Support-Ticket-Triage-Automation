from app.services import ai_service
from conftest import login, make_user
from test_ai import _new_ticket, good
 
 
def test_complete_ticket_journey(app, client, db, monkeypatch):
    monkeypatch.setattr(ai_service, '_call_provider', lambda *a: good())
    agent = make_user(db, 'agent', 'billing@example.test', departments=['Billing Support'])
    ticket_id = _new_ticket(client, db)                                   # customer submits; AI, policy, duplicates, assignment run
    ticket = db.tickets.find_one({'ticket_id': ticket_id})
    assert (ticket['status'], ticket['assigned_agent_id']) == ('assigned', agent['_id'])
 
    staff = app.test_client()
    h = login(staff, 'billing@example.test')
    url = '/api/tickets/' + ticket_id
    assert staff.patch(url + '/status', json={'status': 'in_progress'}, headers=h).status_code == 200
    assert staff.post(url + '/reply', json={'body': 'We found the failed renewal and fixed it.'}, headers=h).status_code == 200
    done = staff.patch(url + '/status', json={'status': 'resolved', 'resolution_summary': 'Renewal re-run, subscription active.'}, headers=h)
    assert done.status_code == 200
 
    view = client.get(url).get_json()['data']                             # the customer's own session
    assert view['status'] == 'resolved' and view['replies'][0]['from'] == 'support'
    kinds = [e['type'] for e in db.ticket_events.find({'ticket_id': ticket_id}).sort('created_at', 1)]
    for expected in ('ticket_created', 'ai_classified', 'classification_decided', 'assigned', 'reply_added', 'status_changed'):
        assert expected in kinds
    assert db.notifications.count_documents({'ticket_id': ticket_id, 'event': 'ticket_resolved'}) == 1
 