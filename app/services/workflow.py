import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from flask import current_app
from pymongo import ReturnDocument

from ..db import get_db, load_categories, utcnow
from ..schemas import ApiError
from . import ai_service, notification_service, policy, routing
from . import ticket_service as ts
from .ticket_service import SYSTEM, actor_of, apply_transition, log_event

MAX_TRIAGE_ATTEMPTS = 3
STALE_AFTER = timedelta(minutes=5)       # a 'processing' ticket older than this is presumed abandoned
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='triage')


def enqueue_triage(ticket_id):
    app = current_app._get_current_object()
    if app.config['TRIAGE_INLINE']:           # tests: run synchronously so assertions can follow
        process_ticket(get_db(), ticket_id)
        return
    _executor.submit(_run_in_context, app, ticket_id)


def _run_in_context(app, ticket_id):
    # Worker threads have no request, so they must open their own application context.
    with app.app_context():
        try:
            process_ticket(get_db(), ticket_id)
        except Exception:
            app.logger.exception('Triage failed for %s', ticket_id)   # sweeper will retry


def _claim(db, ticket_id):
    # Atomic compare-and-set: succeeds for exactly one caller. Returns the claimed ticket or None.
    now = utcnow()
    return db.tickets.find_one_and_update(
        {'ticket_id': ticket_id,
         'triage_attempts': {'$lt': MAX_TRIAGE_ATTEMPTS},
         '$or': [{'classification_status': 'pending'},
                 {'classification_status': 'processing', 'processing_started_at': {'$lt': now - STALE_AFTER}}]},
        {'$set': {'classification_status': 'processing', 'processing_started_at': now},
         '$inc': {'triage_attempts': 1}},
        return_document=ReturnDocument.AFTER)


def _step_classify(db, ticket, categories):
    outcome = ai_service.classify(ticket['subject'], ticket['description'], list(categories))
    if outcome['ok']:
        record = {'status': 'ok', **outcome['analysis']}
        event, detail = 'ai_classified', {'category': record['category'], 'confidence': record['confidence']}
    else:
        record = {'status': 'failed', 'error': outcome['error']}
        event, detail = 'ai_failed', {'error': outcome['error']}
    record.update({'model': outcome['model'], 'attempts': outcome['attempts'], 'processed_at': utcnow()})
    db.tickets.update_one({'ticket_id': ticket['ticket_id']}, {'$set': {'ai_analysis': record, 'updated_at': utcnow()}})
    log_event(db, ticket['ticket_id'], event, SYSTEM, detail)
    return outcome


def _step_policy(db, ticket, outcome, categories):
    final = policy.decide_final(outcome, categories, current_app.config['CONFIDENCE_THRESHOLD'], policy.load_context(db))
    ticket_id = ticket['ticket_id']
    db.tickets.update_one({'ticket_id': ticket_id}, {'$set': {
        'final_classification': {k: final[k] for k in ('category', 'priority', 'department', 'decision_source', 'reason')},
        'needs_manual_review': final['needs_manual_review'],
        'classification_status': final['classification_status'],
        'updated_at': utcnow()}})
    log_event(db, ticket_id, 'classification_decided', SYSTEM, {
        'category': final['category'], 'priority': final['priority'], 'department': final['department'],
        'decision_source': final['decision_source'], 'needs_manual_review': final['needs_manual_review']})
    if ticket['status'] == 'new':              # a re-run of an abandoned ticket may already be 'open'
        apply_transition(db, ticket_id, 'new', 'open', SYSTEM)
    return final


def _step_duplicates(db, ticket_id):
    ticket = db.tickets.find_one({'ticket_id': ticket_id})
    found = routing.find_possible_duplicates(db, ticket, current_app.config['DUPLICATE_WINDOW_DAYS'],
                                             current_app.config['DUPLICATE_MIN_SCORE'])
    if found:
        db.tickets.update_one({'ticket_id': ticket_id}, {'$set': {'possible_duplicates': found}})
        log_event(db, ticket_id, 'possible_duplicate_flagged', SYSTEM, {'matches': [m['ticket_id'] for m in found]})


def _step_assign(db, ticket_id):
    try:
        routing.assign_ticket(db, ticket_id, SYSTEM, None, 'automatic assignment')
    except ApiError as e:
        # Assignment problems must not undo classification. The maintenance sweep will retry.
        current_app.logger.warning('Auto-assign skipped for %s: %s', ticket_id, e.message)


def process_ticket(db, ticket_id):
    ticket = _claim(db, ticket_id)
    if ticket is None:
        return None                         # someone else has it, or it is already finished
    categories = load_categories(db)
    outcome = _step_classify(db, ticket, categories)
    _step_policy(db, ticket, outcome, categories)
    _step_duplicates(db, ticket_id)
    _step_assign(db, ticket_id)
    return outcome


def sweep_pending(db):
    # Re-queue tickets whose triage never finished (crash, restart, transient database error).
    now = utcnow()
    cursor = db.tickets.find(
        {'triage_attempts': {'$lt': MAX_TRIAGE_ATTEMPTS},
         '$or': [{'classification_status': 'pending', 'created_at': {'$lt': now - timedelta(seconds=30)}},
                 {'classification_status': 'processing', 'processing_started_at': {'$lt': now - STALE_AFTER}}]},
        {'ticket_id': 1}).limit(50)
    ids = [t['ticket_id'] for t in cursor]
    for ticket_id in ids:
        enqueue_triage(ticket_id)
    return len(ids)


def correct_classification(db, user, ticket_id, category, reason):
    # Orchestrates two services: record the review, then re-route if the department changed.
    changed, department_changed = ts.correct_classification(db, user, ticket_id, category, reason)
    rerouted = False
    if department_changed:
        try:
            rerouted = routing.assign_ticket(db, ticket_id, actor_of(user), None, 'department changed by classification correction') is not None
        except ApiError as e:
            current_app.logger.warning('Re-route skipped for %s: %s', ticket_id, e.message)
    return changed, rerouted


def run_maintenance(db):
    # Everything here is safe to run repeatedly and from several processes: each step is claim-based or idempotent.
    return {'triage_requeued': sweep_pending(db), 'assigned': routing.assign_unassigned(db),
            'notifications_retried': notification_service.retry_due(db)}


def start_maintenance_loop(app, interval=60):
    def loop():
        while True:
            time.sleep(interval)
            with app.app_context():
                try:
                    run_maintenance(get_db())
                except Exception:
                    app.logger.exception('Maintenance run failed')
    threading.Thread(target=loop, daemon=True, name='maintenance').start()
