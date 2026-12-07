from dataclasses import asdict, dataclass

from contract import ServiceError, fail
from session.extension import active_authorization
from session.opening import read_session


@dataclass(frozen=True)
class ClosedRange:
    session_id: int
    last_tick: int

    def ticks(self):
        return range(1, self.last_tick + 1)

    def payload(self):
        return asdict(self)


def _pending(authorization):
    raise ServiceError(
        202, 'extension_pending',
        'The clock extension still waits for its field stop to be verified',
        {'error': 'extension_pending', 'authorization_id': authorization.authorization_id},
    )


def close_session(db, session_id):
    session = read_session(db, session_id)
    if session.closed_tick is not None:
        return ClosedRange(session_id, session.closed_tick)
    authorization = active_authorization(db, session_id)
    if authorization is not None:
        if authorization.phase == 'ready':
            # 续拍资格已成立但现场边界尚未核回：收场须等停表。
            _pending(authorization)
        # on_request：申请受理即须等停表，故 preparing 同样挂起；
        # on_confirmation 口径下准备期收场先成，在途申请永久失格。
        if authorization.policy == 'on_confirmation':
            db.execute('UPDATE clock_authorizations SET phase = ? WHERE authorization_id = ?',
                       ('void', authorization.authorization_id))
        else:
            _pending(authorization)
    db.execute('UPDATE sessions SET closed_tick = last_tick WHERE session_id = ?', (session_id,))
    return ClosedRange(session_id, session.last_tick)


def read_closed_range(db, session_id):
    session = read_session(db, session_id)
    if session.closed_tick is None:
        fail(409, 'session_not_closed', 'Close the session before publishing its report')
    return ClosedRange(session_id, session.closed_tick)
