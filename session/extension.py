import json
import secrets
from dataclasses import dataclass

from contract import fail, integer, text
from session.opening import read_session

# 全馆统一的准备期口径：受理即须等停表（on_request）。
POLICY = 'on_request'


@dataclass(frozen=True)
class ClockAuthorization:
    authorization_id: str
    session_id: int
    request_id: str
    extra_ticks: int
    base_tick: int
    limit_tick: int
    phase: str
    policy: str

    def authorization_object(self):
        if self.phase != 'ready':
            return None
        return {
            'authorization_id': self.authorization_id,
            'session_id': self.session_id,
            'base_tick': self.base_tick,
            'limit_tick': self.limit_tick,
            'policy': self.policy,
        }

    def payload(self):
        return {
            'authorization_id': self.authorization_id,
            'session_id': self.session_id,
            'base_tick': self.base_tick,
            'limit_tick': self.limit_tick,
            'phase': self.phase,
            'policy': self.policy,
            'authorization': self.authorization_object(),
        }


def init_clock_schema(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS clock_authorizations (
            authorization_id TEXT PRIMARY KEY,
            session_id INTEGER NOT NULL UNIQUE,
            request_id TEXT NOT NULL,
            extra_ticks INTEGER NOT NULL,
            base_tick INTEGER NOT NULL,
            limit_tick INTEGER NOT NULL,
            phase TEXT NOT NULL CHECK (phase IN ('preparing', 'ready', 'synced', 'void')),
            policy TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS clock_requests (
            session_id INTEGER NOT NULL,
            request_id TEXT NOT NULL,
            operation TEXT NOT NULL,
            params TEXT NOT NULL,
            status INTEGER NOT NULL,
            response TEXT NOT NULL,
            PRIMARY KEY (session_id, request_id)
        );
    ''')


def _row_to_authorization(row):
    return ClockAuthorization(
        row['authorization_id'], row['session_id'], row['request_id'], row['extra_ticks'],
        row['base_tick'], row['limit_tick'], row['phase'], row['policy'],
    )


def read_authorization(db, authorization_id):
    row = db.execute('SELECT * FROM clock_authorizations WHERE authorization_id = ?',
                     (authorization_id,)).fetchone()
    if row is None:
        fail(404, 'unknown_authorization', 'No clock extension uses that authorization identifier')
    return _row_to_authorization(row)


def find_session_authorization(db, session_id):
    row = db.execute('SELECT * FROM clock_authorizations WHERE session_id = ?',
                     (session_id,)).fetchone()
    return _row_to_authorization(row) if row is not None else None


def active_authorization(db, session_id):
    authorization = find_session_authorization(db, session_id)
    if authorization is not None and authorization.phase in ('preparing', 'ready'):
        return authorization
    return None


def _replay_ledger(db, session_id, request_id, operation, params):
    row = db.execute('''
        SELECT operation, params, status, response FROM clock_requests
        WHERE session_id = ? AND request_id = ?
    ''', (session_id, request_id)).fetchone()
    if row is None:
        return None
    if row['operation'] != operation or json.loads(row['params']) != params:
        fail(409, 'request_conflict', 'That request identifier was used with different parameters')
    return row['status'], json.loads(row['response'])


def _save_ledger(db, session_id, request_id, operation, params, status, response):
    db.execute('''
        INSERT INTO clock_requests(session_id, request_id, operation, params, status, response)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', (session_id, request_id, operation, json.dumps(params, sort_keys=True),
          status, json.dumps(response)))


def _new_authorization_id():
    return 'auth-' + secrets.token_hex(12)


def apply_clock(db, payload):
    session_id = integer(payload['session_id'], 'session_id')
    raw_extra = payload['extra_ticks']
    if type(raw_extra) is not int or not 1 <= raw_extra <= 3:
        fail(400, 'invalid_extra_ticks', 'extra_ticks must be an integer between 1 and 3')
    extra_ticks = raw_extra
    request_id = text(payload['request_id'], 'request_id')
    params = {'session_id': session_id, 'extra_ticks': extra_ticks, 'request_id': request_id}

    replay = _replay_ledger(db, session_id, request_id, 'clock-apply', params)
    if replay is not None:
        return replay
    session = read_session(db, session_id)
    if session.closed_tick is not None:
        fail(409, 'session_closed', 'A closed session cannot apply for extra ticks')
    existing = find_session_authorization(db, session_id)
    if existing is not None:
        if existing.phase == 'void':
            fail(409, 'authorization_void', 'The earlier clock application for this session is void')
        fail(409, 'authorization_exists', 'This session already has a clock extension application')
    base_tick = session.last_tick
    authorization = ClockAuthorization(
        _new_authorization_id(), session_id, request_id, extra_ticks, base_tick,
        base_tick + extra_ticks, 'preparing', POLICY,
    )
    db.execute('''
        INSERT INTO clock_authorizations(authorization_id, session_id, request_id, extra_ticks,
                                         base_tick, limit_tick, phase, policy)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    ''', (authorization.authorization_id, session_id, request_id, extra_ticks,
          base_tick, authorization.limit_tick, authorization.phase, POLICY))
    response = authorization.payload()
    _save_ledger(db, session_id, request_id, 'clock-apply', params, 200, response)
    return 200, response


def confirm_clock(db, payload):
    authorization_id = text(payload['authorization_id'], 'authorization_id')
    request_id = text(payload['request_id'], 'request_id')
    params = {'authorization_id': authorization_id, 'request_id': request_id}

    authorization = read_authorization(db, authorization_id)
    replay = _replay_ledger(db, authorization.session_id, request_id, 'clock-confirm', params)
    if replay is not None:
        return replay
    if authorization.phase == 'void':
        fail(409, 'authorization_void', 'The clock application for this session is void')
    if authorization.phase == 'synced':
        fail(409, 'authorization_synced', 'The clock extension has already been verified')
    if authorization.phase == 'preparing':
        db.execute('UPDATE clock_authorizations SET phase = ? WHERE authorization_id = ?',
                   ('ready', authorization_id))
        authorization = read_authorization(db, authorization_id)
    response = authorization.payload()
    _save_ledger(db, authorization.session_id, request_id, 'clock-confirm', params, 200, response)
    return 200, response


def clock_status(db, payload):
    if set(payload) != {'session_id'} and set(payload) != {'authorization_id'}:
        fail(400, 'invalid_fields', 'Supply exactly one of session_id or authorization_id')
    if 'authorization_id' in payload:
        return read_authorization(db, text(payload['authorization_id'], 'authorization_id')).payload()
    session_id = integer(payload['session_id'], 'session_id')
    read_session(db, session_id)
    authorization = find_session_authorization(db, session_id)
    if authorization is None:
        fail(404, 'unknown_authorization', 'This session has no clock extension application')
    return authorization.payload()


def mark_synced(db, authorization):
    db.execute('UPDATE clock_authorizations SET phase = ? WHERE authorization_id = ?',
               ('synced', authorization.authorization_id))


def save_sync_ledger(db, session_id, request_id, params, response):
    _save_ledger(db, session_id, request_id, 'clock-sync', params, 200, response)


def replay_sync(db, session_id, request_id, params):
    return _replay_ledger(db, session_id, request_id, 'clock-sync', params)
