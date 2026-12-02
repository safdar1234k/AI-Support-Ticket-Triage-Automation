import logging
import uuid

from flask import Flask, g, has_request_context, jsonify, request
from pymongo.errors import PyMongoError
from werkzeug.exceptions import HTTPException

from .config import Config
from .db import ensure_indexes, get_db, ping
from .schemas import ApiError, ok


class _RequestIdFilter(logging.Filter):
    def filter(self, record):
        record.request_id = g.get('request_id', '-') if has_request_context() else '-'
        return True


def _configure_logging(app):
    handler = logging.StreamHandler()
    handler.addFilter(_RequestIdFilter())
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s [%(request_id)s] %(message)s'))
    app.logger.handlers = [handler]
    app.logger.setLevel(logging.INFO)


def _register_hooks(app):
    @app.before_request
    def _assign_request_id():
        g.request_id = uuid.uuid4().hex[:12]   # lets you match a user's error to a log line

    @app.after_request
    def _secure_headers(response):
        response.headers['X-Request-ID'] = g.get('request_id', '-')
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'same-origin'
        if request.path.startswith('/api/'):
            response.headers['Cache-Control'] = 'no-store'
        return response


def _register_errors(app):
    def envelope(message, status):
        return jsonify({'success': False, 'data': None, 'message': message}), status

    @app.errorhandler(ApiError)
    def _api_error(e):
        return envelope(e.message, e.status)

    @app.errorhandler(PyMongoError)
    def _db_error(e):
        app.logger.error('Database error: %s', type(e).__name__)
        return envelope('The database is unavailable. Your request was not completed.', 503)

    @app.errorhandler(HTTPException)
    def _http_error(e):
        return envelope(e.name, e.code)

    @app.errorhandler(Exception)
    def _unexpected(e):
        app.logger.exception('Unhandled error')   # full detail goes to the log only
        return envelope('Unexpected server error.', 500)


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)
    if not app.config.get('SECRET_KEY'):
        raise RuntimeError('SECRET_KEY is not set. Copy .env.example to .env and fill it in.')

    _configure_logging(app)
    _register_hooks(app)
    _register_errors(app)

    from .routes.admin import bp as admin_bp
    from .routes.auth import api_bp as auth_api, pages_bp
    from .routes.tickets import bp as tickets_bp
    app.register_blueprint(auth_api)
    app.register_blueprint(pages_bp)
    app.register_blueprint(tickets_bp)
    app.register_blueprint(admin_bp)

    @app.get('/api/health')
    def health():
        if ping():
            return ok({'database': 'ok'}, 'Healthy')
        return jsonify({'success': False, 'data': {'database': 'unavailable'}, 'message': 'Database unavailable'}), 503

    if not app.config.get('TESTING'):
        with app.app_context():
            try:
                ensure_indexes(get_db())
            except PyMongoError:
                app.logger.warning('MongoDB unreachable at startup; indexes were not ensured.')
            try:
                from .services import workflow
                workflow.sweep_pending(get_db())
                workflow.start_maintenance_loop(app)
            except PyMongoError:
                app.logger.warning('Could not sweep pending tickets at startup.')
    return app
