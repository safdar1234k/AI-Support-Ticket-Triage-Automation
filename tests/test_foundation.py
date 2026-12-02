from conftest import PASSWORD, login, make_user


def test_health_ok(client):
    r = client.get('/api/health')
    assert r.status_code == 200
    assert r.get_json()['data'] == {'database': 'ok'}


def test_health_does_not_leak_config(client):
    body = client.get('/api/health').get_data(as_text=True)
    assert 'mongodb://' not in body and 'SECRET' not in body


def test_protected_route_needs_login(client):
    assert client.get('/api/auth/me').status_code == 401


def test_login_success_and_me_hides_hash(client, db):
    make_user(db, 'customer', 'c@example.test')
    login(client, 'c@example.test')
    r = client.get('/api/auth/me')
    assert r.status_code == 200
    assert 'password' not in r.get_data(as_text=True)


def test_wrong_password_and_unknown_email_look_identical(client, db):
    make_user(db, 'customer', 'c@example.test')
    a = client.post('/api/auth/login', json={'email': 'c@example.test', 'password': 'wrong-password'})
    b = client.post('/api/auth/login', json={'email': 'nobody@example.test', 'password': 'wrong-password'})
    assert a.status_code == b.status_code == 401
    assert a.get_json()['message'] == b.get_json()['message']


def test_post_without_csrf_is_rejected(client, db):
    make_user(db, 'customer', 'c@example.test')
    login(client, 'c@example.test')
    assert client.post('/api/auth/logout').status_code == 403


def test_disabled_user_cannot_login(client, db):
    make_user(db, 'customer', 'c@example.test', active=False)
    r = client.post('/api/auth/login', json={'email': 'c@example.test', 'password': PASSWORD})
    assert r.status_code == 401


def test_disabling_a_user_ends_the_existing_session(client, db):
    user = make_user(db, 'customer', 'c@example.test')
    login(client, 'c@example.test')
    db.users.update_one({'_id': user['_id']}, {'$set': {'active': False}})
    assert client.get('/api/auth/me').status_code == 401


def test_login_is_rate_limited(client):
    for _ in range(5):
        client.post('/api/auth/login', json={'email': 'x@example.test', 'password': 'bad-password'})
    assert client.post('/api/auth/login', json={'email': 'x@example.test', 'password': 'bad-password'}).status_code == 429
