import os
import secrets
import sys
from datetime import timedelta

from app import create_app
from app.db import ensure_indexes, get_db, next_ticket_id, seed_reference_data, utcnow
from app.security import hash_password

# (name, email, role, departments). The .test domain is reserved and can never receive real email.
DEMO_USERS = [
    ('Ada Admin', 'admin@example.test', 'admin', []),
    ('Sam Supervisor', 'supervisor@example.test', 'supervisor', []),
    ('Bella Billing', 'bella@example.test', 'agent', ['Billing Support']),
    ('Omar Orders', 'omar@example.test', 'agent', ['Order Support']),
    ('Rita Refunds', 'rita@example.test', 'agent', ['Refund Support']),
    ('Tariq Tech', 'tariq@example.test', 'agent', ['Technical Support', 'General Support']),
    ('Aisha Access', 'aisha@example.test', 'agent', ['Account Support']),
    ('Gina General', 'gina@example.test', 'agent', ['General Support']),
    ('Cathy Customer', 'cathy@example.test', 'customer', []),
    ('Carl Customer', 'carl@example.test', 'customer', []),
]


# ---------------- sample tickets (python seed.py --with-tickets) ----------------
# (key, customer, subject, description, category, priority, status, agent, days_ago, extras)
DEMO_TICKETS = [
    ('t1', 'cathy', 'Charged twice for my monthly subscription',
     'I was charged 29.99 twice on the 3rd of this month for my subscription. Please refund the duplicate payment.',
     'Billing & Subscription', 'high', 'assigned', 'bella', 5, {}),
    ('t2', 'cathy', 'Double charge on my subscription this month',
     'My card shows two identical subscription charges this month. I only have one account. Can you check?',
     'Billing & Subscription', 'high', 'assigned', 'bella', 1, {'duplicate_of': 't1'}),
    ('t3', 'carl', 'Order 48213 has not arrived after 10 days',
     'I ordered a pair of headphones 10 days ago and tracking has not updated since the 4th. Where is my parcel?',
     'Order & Shipping', 'medium', 'in_progress', 'omar', 4,
     {'agent_reply': 'Thanks for your patience. I have asked the courier for a status update and will reply today.'}),
    ('t4', 'carl', 'I want to return a damaged speaker',
     'The speaker I received has a cracked casing. I would like to return it and get my money back.',
     'Refund & Return', 'medium', 'pending_customer', 'rita', 3,
     {'info_request': 'Sorry about that. Could you attach a photo of the damage and your order number?'}),
    ('t5', 'cathy', 'Cannot log in after resetting my password',
     'I reset my password but the login page keeps saying invalid credentials. I tried three times.',
     'Account Access', 'high', 'assigned', 'aisha', 0, {}),
    ('t6', 'carl', 'App crashes every time I open the reports page',
     'Since yesterday the reports page crashes immediately on open. It worked fine last week. Browser: Chrome.',
     'Technical Support', 'high', 'in_progress', 'tariq', 2,
     {'note': 'Reproduced on Chrome 120. Looks related to the date filter. Checking logs.'}),
    ('t7', 'cathy', 'Do you offer discounts for students?',
     'Hello, I wanted to know if there is any student pricing, and also whether the plan can be paused during holidays.',
     'General Inquiry', 'medium', 'assigned', 'gina', 0, {'low_confidence': True}),
    ('t8', 'carl', 'Invoice PDF shows the wrong company name',
     'The invoice for March has an old company name on it. We need a corrected PDF for our accountant.',
     'Billing & Subscription', 'medium', 'resolved', 'bella', 6,
     {'resolution': 'Company name updated in the billing profile and a corrected invoice was emailed.'}),
    ('t9', 'cathy', 'Where is my refund? Returned items 3 weeks ago',
     'I returned two items three weeks ago and the carrier confirmed delivery to your warehouse. No refund yet.',
     'Refund & Return', 'high', 'escalated', 'rita', 7,
     {'escalation': 'Customer waiting 3 weeks, warehouse confirms receipt. Needs a supervisor decision.'}),
    ('t10', 'carl', 'Need to change the delivery address of my order',
     'I moved last week. Can the delivery address on my open order be changed before it ships?',
     'Order & Shipping', 'medium', 'open', None, 0, {}),
    ('t11', 'cathy', 'Checkout page will not load',
     'When I click pay the page just spins and never completes. Tried two browsers.',
     'General Inquiry', 'medium', 'open', None, 0, {'ai_failed': True}),
    ('t12', 'carl', 'Question about exporting my data',
     'How do I export all my account data as a CSV file? Thanks.',
     'General Inquiry', 'low', 'closed', 'gina', 12, {'resolution': 'Explained the export option under Settings, customer confirmed it worked.'}),
]


def seed_demo_tickets(db):
    if db.tickets.count_documents({'idempotency_key': {'$regex': '^demo-seed-'}}):
        print('Sample tickets already exist; skipping.')
        return 0
    users = {u['email'].split('@')[0]: u for u in db.users.find({})}
    made = {}
    for key, customer, subject, description, category, priority, status, agent, days, extra in DEMO_TICKETS:
        created = utcnow() - timedelta(days=days, minutes=len(made) * 7)
        agent_doc = users.get(agent) if agent else None
        failed = extra.get('ai_failed')
        low = extra.get('low_confidence')
        dept = {'Order & Shipping': 'Order Support', 'Refund & Return': 'Refund Support', 'Billing & Subscription': 'Billing Support',
                'Technical Support': 'Technical Support', 'Account Access': 'Account Support', 'General Inquiry': 'General Support'}[category]
        ai = ({'status': 'failed', 'error': 'provider: TimeoutError', 'model': 'demo', 'attempts': 3, 'processed_at': created}
              if failed else
              {'status': 'ok', 'category': category, 'suggested_priority': priority, 'recommended_department': dept,
               'short_summary': subject, 'reason': 'Sample data.', 'confidence': 0.42 if low else 0.93,
               'model': 'demo', 'attempts': 1, 'processed_at': created})
        source = 'fallback_ai_failure' if failed else ('fallback_low_confidence' if low else 'backend_policy')
        doc = {
            'ticket_id': next_ticket_id(db), 'customer_id': users[customer]['_id'], 'subject': subject, 'description': description,
            'customer_category_hint': None, 'status': status, 'triage_attempts': 1,
            'classification_status': 'fallback' if (failed or low) else 'completed',
            'ai_analysis': ai,
            'final_classification': {'category': category, 'priority': priority, 'department': dept, 'decision_source': source,
                                     'reason': 'Sample data.'},
            'needs_manual_review': bool(failed or low), 'possible_duplicates': [], 'duplicate_decisions': [], 'linked_tickets': [],
            'assigned_agent_id': agent_doc['_id'] if agent_doc else None, 'classification_review': None,
            'replies': [], 'notes': [], 'resolution_summary': None, 'idempotency_key': 'demo-seed-' + key,
            'created_at': created, 'updated_at': created,
        }
        if 'duplicate_of' in extra:
            doc['possible_duplicates'] = [{'ticket_id': made[extra['duplicate_of']], 'score': 0.78}]
        if 'agent_reply' in extra:
            doc['replies'].append({'author_id': agent_doc['_id'], 'author_role': 'agent', 'author_name': agent_doc['name'],
                                   'body': extra['agent_reply'], 'kind': 'reply', 'created_at': created + timedelta(hours=3)})
        if 'info_request' in extra:
            doc['replies'].append({'author_id': agent_doc['_id'], 'author_role': 'agent', 'author_name': agent_doc['name'],
                                   'body': extra['info_request'], 'kind': 'info_request', 'created_at': created + timedelta(hours=3)})
        if 'note' in extra:
            doc['notes'].append({'id': key, 'author_id': agent_doc['_id'], 'author_name': agent_doc['name'],
                                 'body': extra['note'], 'created_at': created + timedelta(hours=2)})
        if 'resolution' in extra:
            doc['resolution_summary'] = extra['resolution']
            doc['resolved_at'] = created + timedelta(days=1)
            if status == 'closed':
                doc['closed_at'] = created + timedelta(days=2)
        if 'escalation' in extra:
            doc['escalation_reason'] = extra['escalation']
        db.tickets.insert_one(doc)
        made[key] = doc['ticket_id']
        db.ticket_events.insert_one({'ticket_id': doc['ticket_id'], 'type': 'ticket_created',
                                     'actor': {'id': doc['customer_id'], 'role': 'customer'}, 'data': {}, 'created_at': created})
        db.ticket_events.insert_one({'ticket_id': doc['ticket_id'], 'type': 'classification_decided',
                                     'actor': {'id': None, 'role': 'system'}, 'data': {'category': category, 'priority': priority,
                                     'department': dept, 'decision_source': source}, 'created_at': created})
        if agent_doc:
            db.ticket_assignments.insert_one({'ticket_id': doc['ticket_id'], 'previous_agent_id': None, 'new_agent_id': agent_doc['_id'],
                                              'actor': {'id': None, 'role': 'system'}, 'reason': 'automatic assignment', 'created_at': created})
            db.ticket_events.insert_one({'ticket_id': doc['ticket_id'], 'type': 'assigned', 'actor': {'id': None, 'role': 'system'},
                                         'data': {'to': str(agent_doc['_id'])}, 'created_at': created})
    return len(made)


def main():
    app = create_app()
    password = os.environ.get('SEED_PASSWORD') or secrets.token_urlsafe(12)
    created = 0
    with app.app_context():
        db = get_db()
        ensure_indexes(db)
        seed_reference_data(db)
        for name, email, role, departments in DEMO_USERS:
            result = db.users.update_one(
                {'email': email},
                {'$setOnInsert': {'name': name, 'email': email, 'role': role, 'departments': departments,
                                  'password_hash': hash_password(password), 'active': True,
                                  'availability': 'available', 'max_workload': 5, 'created_at': utcnow()}},
                upsert=True)
            created += 1 if result.upserted_id else 0
        sample = seed_demo_tickets(db) if '--with-tickets' in sys.argv else None
    print('Seed complete. New users created: %d' % created)
    if created:
        print('Password for the NEW demo users (shown once): %s' % password)
    print('Existing users keep their old passwords.')
    if sample:
        print('Sample tickets created: %d' % sample)
    elif sample is None:
        print('Tip: run "python seed.py --with-tickets" to add realistic sample tickets.')


if __name__ == '__main__':
    main()
