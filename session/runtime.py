import argparse
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from contract import ServiceError, fail, fields, integer, text
from narration.decide import settle_group_tick
from narration.facts import init_narration_facts_schema
from narration.intake import receive
from narration.lookup import inspect
from narration.playback import init_playback_schema, read_started_plays
from panel.accept import touch
from panel.delivery import init_delivery_schema, read_delivery
from panel.evidence import decode_evidence
from panel.field_clock import (
    field_clock, init_field_schema, request_id_taken, resolve_field_board_tick,
)
from panel.receipt import init_receipt_schema, lookup_receipt
from panel.seal import seal
from panel.ticks import init_panel_schema
from program.release import init_program_schema, issue, load_show
from review.lookup import report
from review.publish import init_review_schema
from session.clock import open_tick
from session.closing import close_session
from session.extension import (
    apply_clock, clock_status, confirm_clock, find_session_authorization,
    init_clock_schema, mark_synced, read_authorization, replay_sync, save_sync_ledger,
)
from session.opening import init_session_schema, open_session, read_session
from session.scope import GroupTick, resolve_board_tick


@dataclass(frozen=True)
class Stores:
    venue: Path
    panels: Path


_VENUE_SCHEMA = (init_program_schema, init_session_schema, init_narration_facts_schema,
                 init_playback_schema, init_review_schema, init_clock_schema)
_PANEL_SCHEMA = (init_delivery_schema, init_panel_schema, init_receipt_schema, init_field_schema)
_MAX_BODY = 1_048_576
_POST = frozenset(('issue', 'open', 'tick', 'touch', 'seal', 'receive', 'close', 'report',
                   'clock', 'field-clock', 'clock-sync'))
_GET = frozenset(('show', 'session', 'receipt', 'delivery', 'inspect', 'plays', 'clock'))
_NUMERIC = frozenset(('show_id', 'session_id', 'report_id', 'tick'))


def _connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    return db


def initialize(database):
    venue = Path(database).resolve()
    stores = Stores(venue, venue.with_name(venue.name + '.panels'))
    for path, schemas in ((stores.venue, _VENUE_SCHEMA), (stores.panels, _PANEL_SCHEMA)):
        with closing(_connect(path)) as db, db:
            for init_schema in schemas:
                init_schema(db)
    return stores


@contextmanager
def _transaction(path, *, write=False):
    with closing(_connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        yield db


def _panel_operation(stores, action, payload):
    fields(payload, ('session_id', 'board_id', 'tick', 'request_id'))
    session_id = integer(payload['session_id'], 'session_id')
    board_id = text(payload['board_id'], 'board_id')
    tick = integer(payload['tick'], 'tick')
    request_id = text(payload['request_id'], 'request_id')

    def resolve(session_id, board_id, tick):
        with _transaction(stores.panels) as db:
            scope = resolve_field_board_tick(db, session_id, board_id, tick)
            if scope is not None:
                return scope
        with _transaction(stores.venue) as db:
            return resolve_board_tick(db, session_id, board_id, tick)

    operation = touch if action == 'touch' else seal
    with _transaction(stores.panels, write=True) as db:
        # 现场办理号与本场收触/封拍号共用请求号空间，冲突优先于板拍解析。
        if request_id_taken(db, request_id):
            fail(409, 'request_conflict',
                 'That request identifier already belongs to a field operation')
        return operation(db, session_id, board_id, tick, request_id, resolve).payload()


def _panel_query(stores, action, payload):
    with _transaction(stores.panels) as db:
        if action == 'delivery':
            fields(payload, ('delivery_id',))
            return read_delivery(db, text(payload['delivery_id'], 'delivery_id'))
        fields(payload, ('session_id', 'request_id'))
        session_id = integer(payload['session_id'], 'session_id')
        receipt = lookup_receipt(db, session_id, text(payload['request_id'], 'request_id'))
        if receipt is None:
            fail(404, 'unknown_receipt', 'No receipt exists for that request in the session')
        return receipt.payload()


def _verified_delivery(stores, payload):
    fields(payload, ('evidence',))
    evidence = decode_evidence(payload['evidence'])
    with _transaction(stores.panels) as db:
        try:
            issued = read_delivery(db, evidence.event_id)
        except ServiceError as error:
            if error.code != 'unknown_delivery':
                raise
            fail(409, 'evidence_conflict', 'The delivery identifier was never issued')
    if issued != evidence.payload():
        fail(409, 'evidence_conflict', 'The body differs from the issued delivery')
    return evidence


def _extension_receipt_pending(stores, evidence):
    """续拍交件早到、边界未核回时挂起，允许原件重投。"""
    session_id = evidence.session_id
    tick = evidence.tick
    with _transaction(stores.panels) as db:
        field_row = db.execute(
            'SELECT authorization_id, base_tick, limit_tick FROM field_authorizations WHERE session_id = ?',
            (session_id,)).fetchone()
    if field_row is None or not field_row['base_tick'] < tick <= field_row['limit_tick']:
        return None
    with _transaction(stores.venue) as db:
        authorization = find_session_authorization(db, session_id)
        if authorization is None or authorization.phase != 'ready':
            return None
        if tick > authorization.limit_tick:
            fail(409, 'tick_out_of_bounds', 'That tick is outside the authorized extension')
        raise ServiceError(
            202, 'extension_pending',
            'The extension boundary is awaiting verification; re-send the same body later',
            {'error': 'extension_pending', 'authorization_id': authorization.authorization_id},
        )


def _load_field_bindings(stores):
    def loader(session_id):
        with _transaction(stores.venue) as db:
            return [asdict(binding) for binding in read_session(db, session_id).bindings.values()]
    return loader


def _verify_field_authorization(stores):
    def authorizer(authorization_object):
        with _transaction(stores.venue) as db:
            authorization = read_authorization(db, authorization_object['authorization_id'])
            if authorization.phase != 'ready':
                fail(409, 'authorization_not_ready',
                     'The authorization has no ready extension qualification')
            issued = authorization.authorization_object()
            if issued != authorization_object:
                fail(409, 'authorization_conflict',
                     'The authorization body differs from the one issued by /clock')
    return authorizer


def _field_clock_operation(stores, payload):
    required = ('authorization', 'action', 'request_id')
    if set(payload) == set(required) or set(payload) == {*required, 'tick'}:
        with _transaction(stores.panels, write=True) as db:
            return field_clock(db, payload, _load_field_bindings(stores),
                               _verify_field_authorization(stores))
    fail(400, 'invalid_fields', 'field-clock needs authorization, action and request_id')


def _clock_operation(db, payload):
    if set(payload) == {'session_id', 'extra_ticks', 'request_id'}:
        return apply_clock(db, payload)
    if set(payload) == {'authorization_id', 'request_id'}:
        return confirm_clock(db, payload)
    fail(400, 'invalid_fields',
         'Send either session_id, extra_ticks and request_id, or authorization_id and request_id')


def _clock_sync(db, payload):
    fields(payload, ('authorization_id', 'stop_receipt', 'request_id'))
    authorization_id = text(payload['authorization_id'], 'authorization_id')
    request_id = text(payload['request_id'], 'request_id')
    stop_receipt = payload['stop_receipt']
    params = {'authorization_id': authorization_id, 'request_id': request_id,
              'stop_receipt': stop_receipt}
    if not isinstance(stop_receipt, dict):
        fail(400, 'invalid_stop_receipt', 'stop_receipt must be the complete field stop response')

    authorization = read_authorization(db, authorization_id)
    replay = replay_sync(db, authorization.session_id, request_id, params)
    if replay is not None:
        return replay
    if authorization.phase in ('preparing', 'void'):
        fail(409, 'authorization_not_ready', 'The extension has no ready qualification to verify')
    if authorization.phase == 'synced':
        fail(409, 'authorization_synced', 'The stop receipt has already been verified')
    expected_keys = {'authorization_id', 'session_id', 'action', 'request_id', 'last_tick'}
    if set(stop_receipt) != expected_keys:
        fail(400, 'invalid_stop_receipt', 'The stop receipt is missing required fields')
    if stop_receipt['action'] != 'stop':
        fail(409, 'invalid_stop_receipt', 'The receipt does not record a stop action')
    if stop_receipt['authorization_id'] != authorization_id:
        fail(409, 'authorization_conflict', 'The stop receipt belongs to another authorization')
    if stop_receipt['session_id'] != authorization.session_id:
        fail(409, 'request_conflict', 'The stop receipt belongs to another session')
    last_tick = stop_receipt['last_tick']
    if type(last_tick) is not int or not authorization.base_tick <= last_tick <= authorization.limit_tick:
        fail(409, 'tick_out_of_bounds', 'The stop endpoint is outside the authorized extension')

    session = read_session(db, authorization.session_id)
    db.execute('UPDATE sessions SET last_tick = ?, closed_tick = ? WHERE session_id = ?',
               (last_tick, last_tick, authorization.session_id))
    mark_synced(db, authorization)
    if last_tick > authorization.base_tick:
        show = load_show(db, session.show_id)
        synced_session = read_session(db, authorization.session_id)
        for tick in range(authorization.base_tick + 1, last_tick + 1):
            for group in show.draft.groups.values():
                settle_group_tick(db, GroupTick(synced_session, show, group, tick))
    response = {'authorization_id': authorization_id,
                'session_id': authorization.session_id, 'last_tick': last_tick}
    save_sync_ledger(db, authorization.session_id, request_id, params, response)
    return 200, response


def _venue_operation(db, action, payload):
    if action == 'issue':
        return issue(db, payload).payload()
    if action == 'open':
        fields(payload, ('show_id', 'bindings'))
        return open_session(db, integer(payload['show_id'], 'show_id'), payload['bindings']).payload()
    if action == 'show':
        fields(payload, ('show_id',))
        return load_show(db, integer(payload['show_id'], 'show_id')).payload()
    if action == 'report':
        return report(db, payload)
    required = {'tick': ('tick',), 'inspect': ('group_id', 'tick')}.get(action, ())
    fields(payload, ('session_id', *required))
    session_id = integer(payload['session_id'], 'session_id')
    if action == 'session':
        return read_session(db, session_id).payload()
    if action == 'close':
        return close_session(db, session_id).payload()
    if action == 'plays':
        read_session(db, session_id)
        return {'session_id': session_id, 'starts': [play.payload() for play in read_started_plays(db, session_id)]}
    tick = integer(payload['tick'], 'tick')
    if action == 'inspect':
        return inspect(db, session_id, text(payload['group_id'], 'group_id'), tick)
    session = open_tick(db, session_id, tick)
    show = load_show(db, session.show_id)
    for group in show.draft.groups.values():
        settle_group_tick(db, GroupTick(session, show, group, tick))
    return {'session_id': session_id, 'tick': tick}


def handle_request(stores: Stores, action: str, payload, method: str):
    if action not in _GET and action not in _POST:
        fail(404, 'unknown_route', 'Unknown gallery operation')
    if not isinstance(payload, dict):
        fail(400, 'invalid_shape', 'Expected a JSON object')
    if action in ('touch', 'seal'):
        return _panel_operation(stores, action, payload)
    if action == 'field-clock':
        return _field_clock_operation(stores, payload)
    if action in ('receipt', 'delivery'):
        return _panel_query(stores, action, payload)
    if action == 'receive':
        evidence = _verified_delivery(stores, payload)
        _extension_receipt_pending(stores, evidence)
        with _transaction(stores.venue, write=True) as db:
            return receive(db, evidence)
    if action == 'clock' and method == 'GET':
        with _transaction(stores.venue) as db:
            return clock_status(db, payload)
    if action == 'clock':
        with _transaction(stores.venue, write=True) as db:
            status, response = _clock_operation(db, payload)
            return status, response
    if action == 'clock-sync':
        with _transaction(stores.venue, write=True) as db:
            return _clock_sync(db, payload)
    with _transaction(stores.venue, write=action in _POST) as db:
        return _venue_operation(db, action, payload)


def _query_payload(query):
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, errors='strict', max_num_fields=12)
    except (ValueError, UnicodeError):
        fail(400, 'invalid_query', 'Malformed query parameters')
    result = {}
    for key, value in pairs:
        if key in result:
            fail(400, 'invalid_query', f'Repeated query parameter {key}')
        if key in _NUMERIC:
            if not value or len(value) > 19 or not value.isascii() or not value.isdecimal():
                fail(400, 'invalid_query', f'{key} must be a decimal integer')
            value = int(value)
        result[key] = value
    return result


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            fail(400, 'invalid_json', f'Duplicate JSON key {key}')
        result[key] = value
    return result


class _Handler(BaseHTTPRequestHandler):
    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=True).encode('ascii')
        try:
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _body(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            fail(400, 'invalid_length', 'Invalid Content-Length')
        if not 0 < length <= _MAX_BODY:
            fail(400, 'invalid_length', 'Send a JSON body of at most 1 MiB')
        try:
            return json.loads(self.rfile.read(length).decode('utf-8'), object_pairs_hook=_unique_object)
        except (ValueError, UnicodeError, RecursionError):
            fail(400, 'invalid_json', 'Malformed UTF-8 JSON body')

    def _dispatch(self, method):
        try:
            try:
                target = urlsplit(self.path)
            except ValueError:
                fail(400, 'invalid_query', 'Malformed request target')
            action = target.path.removeprefix('/')
            allowed = _GET if method == 'GET' else _POST
            if action not in allowed:
                if action in _GET or action in _POST:
                    self.send_header_for_method_error(action)
                    return
                fail(404, 'unknown_route', 'Unknown gallery operation')
            if method == 'POST' and target.query:
                fail(400, 'invalid_query', 'POST arguments belong in the JSON body')
            payload = _query_payload(target.query) if method == 'GET' else self._body()
            outcome = handle_request(self.server.stores, action, payload, method)
        except ServiceError as error:
            body = {'error': error.code, 'message': str(error)}
            if error.details:
                body.update(error.details)
            self._send(error.status, body)
        except sqlite3.Error:
            self.log_error('SQLite failed while handling %s', self.path)
            self._send(503, {'error': 'storage_failure', 'message': 'The storage operation could not complete'})
        else:
            if isinstance(outcome, tuple):
                status, response = outcome
            else:
                status, response = 200, outcome
            self._send(status, response)

    def send_header_for_method_error(self, action):
        method = 'GET' if action in _GET else 'POST'
        self._send(405, {'error': 'method_not_allowed', 'message': f'Use {method} for this operation'})

    def do_GET(self):
        self._dispatch('GET')

    def do_POST(self):
        self._dispatch('POST')

    def log_message(self, format, *args):
        pass


class _GalleryServer(ThreadingHTTPServer):
    def __init__(self, address, stores):
        self.stores = stores
        super().__init__(address, _Handler)


def create_server(database, port=0):
    return _GalleryServer(('127.0.0.1', port), initialize(database))


def main():
    parser = argparse.ArgumentParser(description='Run the local touch gallery JSON service')
    parser.add_argument('--db', required=True, help='SQLite path for the venue')
    parser.add_argument('--port', type=int, default=8080)
    args = parser.parse_args()
    with create_server(args.db, args.port) as server:
        print(f'Listening on http://127.0.0.1:{server.server_port}', flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return


if __name__ == '__main__':
    main()
