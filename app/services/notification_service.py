import smtplib
from datetime import timedelta
from email.message import EmailMessage

from flask import current_app
from pymongo.errors import DuplicateKeyError

from ..db import utcnow


def supervisors(db):
    return list(db.users.find({'role': 'supervisor', 'active': True}))


def notify(db, event, ticket_id, recipients, subject, body, event_id=''):
    # Best effort: this function NEVER raises.
    for user in recipients:
        try:
            note = _enqueue(db, event, ticket_id, user, subject, body, event_id)
            if note:
                deliver(db, note)
        except Exception:
            current_app.logger.exception('Notification failed for event %s on %s', event, ticket_id)


def _enqueue(db, event, ticket_id, user, subject, body, event_id):
    now = utcnow()
    note = {'dedupe_key': '%s:%s:%s:%s' % (event, ticket_id, user['_id'], event_id), 'event': event, 'ticket_id': ticket_id,
            'recipient_id': user['_id'], 'recipient_email': user['email'], 'subject': subject, 'body': body,
            'status': 'pending', 'attempts': 0, 'last_error': None, 'created_at': now, 'next_attempt_at': now, 'sent_at': None}
    try:
        db.notifications.insert_one(note)       # the unique dedupe_key index makes a repeat impossible
    except DuplicateKeyError:
        return None
    return note


def _send(to, subject, body):
    cfg = current_app.config
    if cfg['EMAIL_MODE'] != 'smtp':
        current_app.logger.info('EMAIL (console mode) to=%s subject=%s', to, subject)    # the body is deliberately not logged
        return
    message = EmailMessage()
    message['From'], message['To'], message['Subject'] = cfg['EMAIL_FROM'], to, subject
    message.set_content(body)
    with smtplib.SMTP(cfg['SMTP_HOST'], cfg['SMTP_PORT'], timeout=15) as smtp:
        smtp.starttls()
        if cfg.get('SMTP_USER'):
            smtp.login(cfg['SMTP_USER'], cfg['SMTP_PASSWORD'])
        smtp.send_message(message)


def deliver(db, note):
    attempts = note['attempts'] + 1
    try:
        _send(note['recipient_email'], note['subject'], note['body'])
    except Exception as e:
        final = attempts >= current_app.config['NOTIFY_MAX_ATTEMPTS']
        db.notifications.update_one({'_id': note['_id']}, {'$set': {
            'attempts': attempts, 'status': 'failed' if final else 'pending', 'last_error': type(e).__name__,
            'next_attempt_at': utcnow() + timedelta(seconds=30 * 2 ** attempts)}})
        return False
    db.notifications.update_one({'_id': note['_id']}, {'$set': {
        'attempts': attempts, 'status': 'sent', 'sent_at': utcnow(), 'last_error': None}})
    return True


def retry_due(db, limit=50):
    retried, now = 0, utcnow()
    for _ in range(limit):
        note = db.notifications.find_one_and_update(
            {'status': 'pending', 'next_attempt_at': {'$lte': now}},
            {'$set': {'next_attempt_at': now + timedelta(minutes=2)}})     # claim it so no other worker sends it too
        if note is None:
            break
        deliver(db, note)
        retried += 1
    return retried
