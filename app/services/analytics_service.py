from ..schemas import OPEN_STATUSES

DEFINITIONS = {
    'total_received': 'Tickets created in the period.',
    'ai.accepted_rate': 'Tickets whose AI result was valid and confident enough to use, divided by tickets whose triage finished in the period.',
    'ai.failure_rate': 'Tickets where the AI failed or returned invalid output after all retries, divided by tickets whose triage finished.',
    'ai.fallback_rate': '(AI failures + low-confidence fallbacks) divided by tickets whose triage finished.',
    'classification_correction.rate': 'Reviewed classifications that an authorized agent CHANGED, divided by all reviewed classifications (changed or confirmed) among tickets created in the period. Unreviewed tickets are excluded. This is a disagreement rate, not model accuracy.',
    'priority_override.rate': 'Distinct tickets that had a manual priority change in the period, divided by tickets whose triage finished in the period.',
    'duplicates': 'Counts of events in the period: possible duplicates flagged by the system, and the human decisions on them.',
}


def _group(db, match, field):
    rows = db.tickets.aggregate([{'$match': match}, {'$group': {'_id': '$' + field, 'n': {'$sum': 1}}}])
    return {str(r['_id']): r['n'] for r in rows}


def _rate(part, whole):
    return round(part / whole, 3) if whole else None       # None = undefined (no data), never a fake 0


def build_report(db, start, end):
    match = {'created_at': {'$gte': start, '$lt': end}}
    by_status = _group(db, match, 'status')
    finished = {**match, 'classification_status': {'$in': ['completed', 'fallback']}}
    triaged = db.tickets.count_documents(finished)
    ai_failed = db.tickets.count_documents({**finished, 'ai_analysis.status': 'failed'})
    low_confidence = db.tickets.count_documents({**finished, 'ai_analysis.status': 'ok', 'classification_status': 'fallback'})
    accepted = triaged - ai_failed - low_confidence

    reviewed = db.tickets.count_documents({**match, 'classification_review': {'$ne': None}})
    changed = db.tickets.count_documents({**match, 'classification_review.changed': True})
    per_category = [
        {'ai_category': str(r['_id']), 'reviewed': r['reviewed'], 'changed': r['changed'], 'rate': _rate(r['changed'], r['reviewed'])}
        for r in db.tickets.aggregate([
            {'$match': {**match, 'classification_review': {'$ne': None}}},
            {'$group': {'_id': '$classification_review.ai_category', 'reviewed': {'$sum': 1},
                        'changed': {'$sum': {'$cond': ['$classification_review.changed', 1, 0]}}}}])]

    in_period = {'created_at': {'$gte': start, '$lt': end}}
    overridden = len(db.ticket_events.distinct('ticket_id', {**in_period, 'type': 'priority_changed'}))

    names = {u['_id']: u['name'] for u in db.users.find({'role': 'agent'}, {'name': 1})}
    by_agent = {names.get(r['_id'], str(r['_id'])): r['n'] for r in db.tickets.aggregate([
        {'$match': {**match, 'assigned_agent_id': {'$ne': None}}}, {'$group': {'_id': '$assigned_agent_id', 'n': {'$sum': 1}}}])}

    return {
        'period': {'from': start.isoformat(), 'to': end.isoformat()},
        'total_received': sum(by_status.values()),
        'status_counts': by_status,
        'open': sum(by_status.get(s, 0) for s in OPEN_STATUSES if s != 'pending_customer'),
        'pending_customer': by_status.get('pending_customer', 0),
        'resolved': by_status.get('resolved', 0),
        'closed': by_status.get('closed', 0),
        'by_category': _group(db, match, 'final_classification.category'),
        'by_priority': _group(db, match, 'final_classification.priority'),
        'by_department': _group(db, match, 'final_classification.department'),
        'by_agent': by_agent,
        'unassigned_queue_now': db.tickets.count_documents({'status': 'open', 'assigned_agent_id': None}),
        'ai': {'triaged': triaged, 'accepted': accepted, 'failed': ai_failed, 'low_confidence_fallback': low_confidence,
               'accepted_rate': _rate(accepted, triaged), 'failure_rate': _rate(ai_failed, triaged),
               'fallback_rate': _rate(ai_failed + low_confidence, triaged)},
        'classification_correction': {'reviewed': reviewed, 'changed': changed, 'rate': _rate(changed, reviewed), 'by_ai_category': per_category},
        'priority_override': {'tickets_changed': overridden, 'rate': _rate(overridden, triaged)},
        'duplicates': {'flagged': db.ticket_events.count_documents({**in_period, 'type': 'possible_duplicate_flagged'}),
                       'linked': db.ticket_events.count_documents({**in_period, 'type': 'duplicate_linked'}),
                       'kept_separate': db.ticket_events.count_documents({**in_period, 'type': 'duplicate_dismissed'})},
        'definitions': DEFINITIONS,
    }
