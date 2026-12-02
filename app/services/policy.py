PRIORITY_ORDER = ('low', 'medium', 'high', 'urgent')
FALLBACK_CATEGORY = 'General Inquiry'
FALLBACK_DEPARTMENT = 'General Support'
CATEGORY_FLOORS = {'Billing & Subscription': 'medium', 'Account Access': 'medium'}


def _rank(priority):
    return PRIORITY_ORDER.index(priority)


def load_context(db):
    # Verified operational facts, set by a supervisor/admin. Never derived from ticket text.
    doc = db.settings.find_one({'_id': 'operational_context'}) or {}
    return {'verified_outage': bool(doc.get('verified_outage')), 'outage_categories': doc.get('outage_categories', [])}


def decide_priority(suggested, category, context):
    # Returns (priority, reason). Pure function.
    outage = context.get('verified_outage') and category in context.get('outage_categories', [])
    if suggested not in PRIORITY_ORDER:
        priority, reason = 'medium', 'No valid AI priority; default medium applied.'
    else:
        priority, reason = suggested, 'AI suggestion accepted.'
        if priority == 'urgent' and not outage:
            priority = 'high'
            reason = 'AI suggested urgent; urgent requires verified operational context, so capped at high.'
    floor = CATEGORY_FLOORS.get(category)
    if floor and _rank(priority) < _rank(floor):
        priority, reason = floor, 'Raised to the category minimum (%s).' % floor
    if outage and priority != 'urgent':
        priority, reason = 'urgent', 'A verified outage affects this category.'
    return priority, reason


def _result(category, department, priority, source, reason, review, status):
    return {'category': category, 'department': department, 'priority': priority, 'decision_source': source,
            'reason': reason, 'needs_manual_review': review, 'classification_status': status}


def decide_final(outcome, categories, threshold, context):
    # outcome is what ai_service.classify returned. categories is {category: department}.
    fallback_dept = categories.get(FALLBACK_CATEGORY, FALLBACK_DEPARTMENT)
    if not outcome['ok']:
        priority, why = decide_priority(None, FALLBACK_CATEGORY, context)
        return _result(FALLBACK_CATEGORY, fallback_dept, priority, 'fallback_ai_failure',
                       'AI unavailable or invalid. ' + why, True, 'fallback')
    analysis = outcome['analysis']
    priority, why = decide_priority(analysis['suggested_priority'], analysis['category'], context)
    if analysis['confidence'] < threshold:
        reason = 'Confidence %.2f is below the threshold %.2f. %s' % (analysis['confidence'], threshold, why)
        return _result(FALLBACK_CATEGORY, fallback_dept, priority, 'fallback_low_confidence', reason, True, 'fallback')
    # The department comes from OUR mapping. analysis['recommended_department'] is ignored on purpose.
    return _result(analysis['category'], categories[analysis['category']], priority, 'backend_policy', why, False, 'completed')
