from datetime import datetime
from typing import Annotated, Literal, Optional

from bson import ObjectId
from bson.errors import InvalidId
from flask import jsonify
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

PRIORITIES = ('low', 'medium', 'high', 'urgent')
PRIORITY_RANK = {p: i for i, p in enumerate(PRIORITIES)}
ROLES = ('customer', 'agent', 'supervisor', 'admin')
# Statuses that count toward an agent's workload:
ACTIVE_STATUSES = ('assigned', 'in_progress', 'pending_customer', 'escalated')
# Every status except the finished ones:
OPEN_STATUSES = ('new', 'open') + ACTIVE_STATUSES

Email = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=254,
                                         pattern=r'^[^@\s]+@[^@\s]+\.[^@\s]+$')]
Password = Annotated[str, StringConstraints(min_length=10, max_length=128)]


def text(lo, hi):
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=lo, max_length=hi)]


class Strict(BaseModel):
    # extra='forbid': unknown fields are an error, not silently ignored. A customer who sends
    # {'customer_id': ..., 'priority': 'urgent'} gets a 422 instead of a quiet no-op.
    model_config = ConfigDict(extra='forbid')


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def ok(data=None, message='OK', status=200):
    return jsonify({'success': True, 'data': data, 'message': message}), status


def serialize(value):
    # Makes MongoDB documents JSON-safe: ObjectId -> str, datetime -> ISO text, and '_id' is dropped.
    if isinstance(value, dict):
        return {k: serialize(v) for k, v in value.items() if k != '_id'}
    if isinstance(value, (list, tuple)):
        return [serialize(v) for v in value]
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def parse(model, payload):
    # Validates a JSON body against a Pydantic model; raises ApiError so the response is uniform.
    if not isinstance(payload, dict):
        raise ApiError(400, 'Request body must be a JSON object.')
    try:
        return model.model_validate(payload)
    except ValidationError as e:
        problems = '; '.join('%s: %s' % ('.'.join(str(p) for p in x['loc']) or 'body', x['msg']) for x in e.errors())
        raise ApiError(422, problems)   # field names and messages only: never echo the submitted values


def to_object_id(value):
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        raise ApiError(400, 'Invalid identifier.')


class LoginIn(Strict):
    email: Email
    password: Annotated[str, StringConstraints(min_length=1, max_length=128)]


class TicketIn(Strict):
    subject: text(5, 150)
    description: text(10, 4000)
    category_hint: Optional[text(1, 60)] = None


class AssignIn(Strict):
    agent_id: Optional[str] = None      # omitted = let the backend choose
    reason: text(3, 300)


class AvailabilityIn(Strict):
    availability: Literal['available', 'away']


class ClassificationIn(Strict):
    category: text(1, 60)
    reason: text(3, 300)


class PriorityIn(Strict):
    priority: Literal['low', 'medium', 'high', 'urgent']
    reason: text(3, 300)


class StatusIn(Strict):
    status: Literal['in_progress', 'resolved', 'closed', 'escalated']
    resolution_summary: Optional[text(1, 2000)] = None
    reason: Optional[text(1, 300)] = None


class NoteIn(Strict):
    body: text(1, 2000)


class ReplyIn(Strict):
    body: text(1, 4000)
    request_info: bool = False


class DuplicateIn(Strict):
    action: Literal['link', 'dismiss']
    other_ticket_id: text(1, 30)


class UserCreateIn(Strict):
    name: text(1, 80)
    email: Email
    password: Password
    role: Literal['customer', 'agent', 'supervisor', 'admin']
    departments: list[text(1, 60)] = []
    max_workload: int = Field(default=5, ge=1, le=50)


class UserPatchIn(Strict):
    name: Optional[text(1, 80)] = None
    role: Optional[Literal['customer', 'agent', 'supervisor', 'admin']] = None
    active: Optional[bool] = None
    departments: Optional[list[text(1, 60)]] = None
    max_workload: Optional[int] = Field(default=None, ge=1, le=50)
    availability: Optional[Literal['available', 'away']] = None
    password: Optional[Password] = None        # an admin password reset


class OpsContextIn(Strict):
    verified_outage: bool
    outage_categories: list[text(1, 60)] = []
