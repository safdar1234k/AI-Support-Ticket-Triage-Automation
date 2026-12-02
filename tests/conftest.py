import pytest

from app import create_app
from app.config import TestingConfig
from app.db import ensure_indexes, get_client, get_db, seed_reference_data, utcnow
from app.security import hash_password, reset_rate_limits

PASSWORD = 'Test-Passw0rd!'


@pytest.fixture()
def app():
    app = create_app(TestingConfig)
    with app.app_context():
        db = get_db()
        assert db.name.endswith('_test')       # safety: never wipe a real database
        get_client().drop_database(db.name)    # every test starts from an empty database
        ensure_indexes(db)
        seed_reference_data(db)
    reset_rate_limits()
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def db(app):
    with app.app_context():
        yield get_db()


def make_user(db, role, email, **extra):
    doc = {'name': email.split('@')[0], 'email': email, 'role': role, 'password_hash': hash_password(PASSWORD),
           'active': True, 'departments': [], 'availability': 'available', 'max_workload': 5, 'created_at': utcnow()}
    doc.update(extra)
    db.users.insert_one(doc)    # insert_one adds '_id' to doc
    return doc


def login(client, email):
    r = client.post('/api/auth/login', json={'email': email, 'password': PASSWORD})
    assert r.status_code == 200, r.get_json()
    return {'X-CSRF-Token': r.get_json()['data']['csrf']}   # send this header on every POST/PATCH


def make_ticket(db, customer, **extra):
    # Builds a ticket directly in the database, bypassing the API and the AI. Override any field via keyword arguments.
    now = utcnow()
    doc = {
        'ticket_id': 'TKT-%d' % (20001 + db.tickets.count_documents({})), 'customer_id': customer['_id'],
        'subject': 'Payment deducted but subscription inactive',
        'description': 'I paid yesterday and the subscription is still inactive.', 'customer_category_hint': None,
        'status': 'open', 'classification_status': 'completed', 'triage_attempts': 1, 'ai_analysis': None,
        'final_classification': {'category': 'Billing & Subscription', 'priority': 'high',
                                 'department': 'Billing Support', 'decision_source': 'backend_policy', 'reason': 'test'},
        'needs_manual_review': False, 'possible_duplicates': [], 'duplicate_decisions': [], 'linked_tickets': [],
        'assigned_agent_id': None, 'classification_review': None, 'replies': [], 'notes': [],
        'resolution_summary': None, 'created_at': now, 'updated_at': now,
    }
    doc.update(extra)
    db.tickets.insert_one(doc)
    return doc
