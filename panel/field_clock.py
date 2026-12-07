import json
from dataclasses import dataclass

from contract import fail, integer, text
from panel.receipt import lookup_receipt
from session.scope import BoardTick

_AUTHORIZATION_FIELDS = ('authorization_id', 'session_id', 'base_tick', 'limit_tick', 'policy')
_ACTIONS = ('install', 'open', 'stop')


@dataclass(frozen=True)
class FieldAuthorization:
    authorization_id: str
    session_id: int
    base_tick: int
    limit_tick: int
    policy: str
    bindings: tuple[dict, ...]
    installed: int
    last_tick: int
    stopped: int


def init_field_schema(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS field_authorizations (
            authorization_id TEXT PRIMARY KEY,
            session_id INTEGER NOT NULL UNIQUE,
            base_tick INTEGER NOT NULL,
            limit_tick INTEGER NOT NULL,
            policy TEXT NOT NULL,
            bindings TEXT NOT NULL,
            installed INTEGER NOT NULL DEFAULT 0,
            last_tick INTEGER NOT NULL,
            stopped INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS field_clock_requests (
            session_id INTEGER NOT NULL,
            request_id TEXT NOT NULL,
            action TEXT NOT NULL,
            params TEXT NOT NULL,
            response TEXT NOT NULL,
            PRIMARY KEY (request_id)
        );
    ''')


def _row_to_authorization(row):
    return FieldAuthorization(
        row['authorization_id'], row['session_id'], row['base_tick'], row['limit_tick'],
        row['policy'], tuple(json.loads(row['bindings'])),
        row['installed'], row['last_tick'], row['stopped'],
    )


def read_field_authorization(db, authorization_id):
    row = db.execute('SELECT * FROM field_authorizations WHERE authorization_id = ?',
                     (authorization_id,)).fetchone()
    if row is None:
        fail(404, 'unknown_authorization', 'No installed field authorization uses that identifier')
    return _row_to_authorization(row)


def request_id_taken(db, request_id):
    """现场办理号全局唯一；原收触/封拍请求号仍按场次隔离，不在此判定。"""
    return db.execute('SELECT 1 FROM field_clock_requests WHERE request_id = ? LIMIT 1',
                      (request_id,)).fetchone() is not None


def _request_conflict(db, session_id, request_id):
    if lookup_receipt(db, session_id, request_id) is not None:
        fail(409, 'request_conflict', 'That request identifier already belongs to a panel operation')
    if request_id_taken(db, request_id):
        fail(409, 'request_conflict', 'That request identifier already belongs to another operation')


def decode_authorization(value):
    if not isinstance(value, dict):
        fail(400, 'invalid_authorization', 'Expected the authorization object handed out by /clock')
    if set(value) != set(_AUTHORIZATION_FIELDS):
        fail(400, 'invalid_authorization', 'The authorization object has unexpected fields')
    authorization_id = text(value['authorization_id'], 'authorization_id')
    session_id = integer(value['session_id'], 'session_id')
    base_tick = integer(value['base_tick'], 'base_tick', minimum=0)
    limit_tick = integer(value['limit_tick'], 'limit_tick', minimum=0)
    policy = text(value['policy'], 'policy')
    if limit_tick < base_tick or policy not in ('on_request', 'on_confirmation'):
        fail(400, 'invalid_authorization', 'The authorization boundary or policy is invalid')
    return {
        'authorization_id': authorization_id, 'session_id': session_id,
        'base_tick': base_tick, 'limit_tick': limit_tick, 'policy': policy,
    }


def _receipt(authorization, action, request_id, *, tick=None):
    result = {
        'authorization_id': authorization.authorization_id,
        'session_id': authorization.session_id,
        'action': action,
        'request_id': request_id,
    }
    if action in ('open', 'stop'):
        result['last_tick'] = authorization.last_tick if tick is None else tick
    return result


def _replay(db, authorization, action, request_id, params):
    row = db.execute('''
        SELECT session_id, action, params, response FROM field_clock_requests
        WHERE request_id = ?
    ''', (request_id,)).fetchone()
    if row is None:
        return None
    if row['session_id'] != authorization.session_id:
        fail(409, 'request_conflict', 'That request identifier already belongs to another session')
    if row['action'] != action or json.loads(row['params']) != params:
        fail(409, 'request_conflict', 'That request identifier was used with different parameters')
    return json.loads(row['response'])


def _save_replay(db, authorization, action, request_id, params, response):
    db.execute('''
        INSERT INTO field_clock_requests(session_id, request_id, action, params, response)
        VALUES (?, ?, ?, ?, ?)
    ''', (authorization.session_id, request_id, action,
          json.dumps(params, sort_keys=True), json.dumps(response)))


def field_clock(db, payload, bindings_loader, authorizer=None):
    action = text(payload['action'], 'action')
    if action not in _ACTIONS:
        fail(400, 'invalid_action', 'action must be install, open or stop')
    request_id = text(payload['request_id'], 'request_id')
    authorization_object = decode_authorization(payload['authorization'])
    params = {'action': action, 'request_id': request_id, 'authorization': authorization_object}
    if action == 'open':
        if type(payload['tick']) is not int or not 0 <= payload['tick'] <= 2**63 - 1:
            fail(400, 'invalid_integer', 'tick must be a signed 64-bit integer of at least 0')
        tick = payload['tick']
        params['tick'] = tick
    elif 'tick' in payload:
        fail(400, 'invalid_fields', 'Only the open action names a tick')

    authorization_id = authorization_object['authorization_id']
    session_id = authorization_object['session_id']
    row = db.execute('SELECT * FROM field_authorizations WHERE authorization_id = ?',
                     (authorization_id,)).fetchone()
    if row is None:
        if action == 'open':
            fail(409, 'authorization_not_installed', 'Install the authorization before opening ticks')
        if action == 'stop' and authorization_object['policy'] != 'on_request':
            fail(409, 'authorization_not_installed', 'Install the authorization before stopping')
        _request_conflict(db, session_id, request_id)
        if action == 'install':
            # 装妥须核对馆台已签出的授权件；馆台不可读时按存储故障处理。
            if authorizer is not None:
                authorizer(authorization_object)
        bindings = bindings_loader(session_id)
        db.execute('''
            INSERT INTO field_authorizations(authorization_id, session_id, base_tick, limit_tick,
                                             policy, bindings, last_tick)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (authorization_id, session_id, authorization_object['base_tick'],
              authorization_object['limit_tick'], authorization_object['policy'],
              json.dumps(bindings), authorization_object['base_tick']))
        if action == 'stop':
            # on_request 零进度停表：全未使用，终点就是 base_tick。
            db.execute('UPDATE field_authorizations SET installed = 1, stopped = 1 WHERE authorization_id = ?',
                       (authorization_id,))
        else:
            db.execute('UPDATE field_authorizations SET installed = 1 WHERE authorization_id = ?',
                       (authorization_id,))
        authorization = read_field_authorization(db, authorization_id)
        response = _receipt(authorization, action, request_id)
        _save_replay(db, authorization, action, request_id, params, response)
        return response

    authorization = _row_to_authorization(row)
    replay = _replay(db, authorization, action, request_id, params)
    if replay is not None:
        return replay
    _request_conflict(db, session_id, request_id)
    if (authorization.base_tick, authorization.limit_tick, authorization.policy) != (
        authorization_object['base_tick'], authorization_object['limit_tick'],
        authorization_object['policy'],
    ):
        fail(409, 'authorization_conflict', 'The authorization body differs from the installed one')

    if action == 'install':
        if authorization.stopped:
            fail(409, 'field_clock_stopped', 'A late install cannot resume the extension after stop')
        fail(409, 'authorization_installed', 'The authorization is already installed')
    if authorization.stopped:
        fail(409, 'field_clock_stopped', 'The field clock has stopped and cannot take new operations')
    if action == 'open':
        if not authorization.installed:
            fail(409, 'authorization_not_installed', 'Install the authorization before opening ticks')
        expected = authorization.last_tick + 1
        if tick != expected:
            fail(409, 'tick_out_of_sequence', f'Tick {expected} must open next')
        if tick > authorization.limit_tick:
            fail(409, 'tick_out_of_bounds', 'The extension limit does not cover that tick')
        db.execute('UPDATE field_authorizations SET installed = 1, last_tick = ? WHERE authorization_id = ?',
                   (tick, authorization_id))
    else:
        # on_request 口径受理即须等停表：未装妥也允许零进度停表。
        if not authorization.installed and authorization.policy != 'on_request':
            fail(409, 'authorization_not_installed', 'Install the authorization before stopping')
        db.execute('UPDATE field_authorizations SET installed = 1, stopped = 1 WHERE authorization_id = ?',
                   (authorization_id,))
    authorization = read_field_authorization(db, authorization_id)
    response = _receipt(authorization, action, request_id, tick=params.get('tick'))
    _save_replay(db, authorization, action, request_id, params, response)
    return response


def resolve_field_board_tick(db, session_id, board_id, tick):
    row = db.execute('SELECT * FROM field_authorizations WHERE session_id = ?', (session_id,)).fetchone()
    if row is None:
        return None
    authorization = _row_to_authorization(row)
    if not authorization.base_tick < tick <= authorization.last_tick:
        return None
    binding = next((entry for entry in authorization.bindings if entry['board_id'] == board_id), None)
    if binding is None:
        fail(404, 'unknown_board', f'Board {board_id} is not bound in this session')
    return BoardTick(session_id, board_id, tick, binding['group_id'], binding['position'])
