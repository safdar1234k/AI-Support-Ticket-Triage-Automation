from conftest import login, make_user


def _submit(client, headers, key='key-12345678', **override):
    body = {'subject': 'Payment deducted', 'description': 'I paid yesterday but my subscription is inactive.'}
    body.update(override)
    return client.post('/api/tickets', json=body, headers={**headers, 'Idempotency-Key': key})


def test_customer_creates_and_lists_own_ticket(client, db):
    make_user(db, 'customer', 'a@example.test')
    h = login(client, 'a@example.test')
    r = _submit(client, h)
    assert r.status_code == 201
    ticket_id = r.get_json()['data']['ticket_id']
    assert ticket_id.startswith('TKT-')
    mine = client.get('/api/tickets/my').get_json()['data']
    assert [t['ticket_id'] for t in mine] == [ticket_id]


def test_customer_cannot_read_another_customers_ticket(app, client, db):
    make_user(db, 'customer', 'a@example.test')
    make_user(db, 'customer', 'b@example.test')
    ticket_id = _submit(client, login(client, 'a@example.test')).get_json()['data']['ticket_id']
    other = app.test_client()
    login(other, 'b@example.test')
    assert other.get('/api/tickets/' + ticket_id).status_code == 404
    assert other.get('/api/tickets/my').get_json()['data'] == []


def test_retry_with_same_key_creates_one_ticket(client, db):
    make_user(db, 'customer', 'a@example.test')
    h = login(client, 'a@example.test')
    first, second = _submit(client, h), _submit(client, h)
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.get_json()['data']['ticket_id'] == second.get_json()['data']['ticket_id']
    assert db.tickets.count_documents({}) == 1


def test_identity_and_routing_fields_in_body_are_rejected(client, db):
    make_user(db, 'customer', 'a@example.test')
    h = login(client, 'a@example.test')
    for i, field in enumerate(('customer_id', 'priority', 'status', 'department', 'assigned_agent_id')):
        assert _submit(client, h, key='key-%d-12345678' % i, **{field: 'x'}).status_code == 422
    assert db.tickets.count_documents({}) == 0


def test_short_subject_is_rejected(client, db):
    make_user(db, 'customer', 'a@example.test')
    assert _submit(client, login(client, 'a@example.test'), subject='hi').status_code == 422


def test_customer_view_exposes_no_internal_fields(client, db):
    make_user(db, 'customer', 'a@example.test')
    data = _submit(client, login(client, 'a@example.test')).get_json()['data']
    for hidden in ('ai_analysis', 'notes', 'final_classification', 'assigned_agent_id', 'customer_id', 'idempotency_key'):
        assert hidden not in data


def test_anonymous_cannot_submit(client):
    assert client.post('/api/tickets', json={}).status_code == 401
