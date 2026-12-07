"""通过真实 HTTP 请求演示 /clock 限拍续办：申请、授权、断联现场续拍、停表核回与场报。"""
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from clock_fixture import venue_unavailable
from tests.support import LocalGallery, RejectedRequest, gallery_input, open_gallery


def _wait_ready(client, session_id, attempts=50):
    for _ in range(attempts):
        try:
            client.get('session', session_id=session_id)
            return
        except (ConnectionError, OSError):
            time.sleep(0.05)
    raise RuntimeError('gallery did not come back after restart')


def main():
    with TemporaryDirectory() as directory, LocalGallery(Path(directory) / 'gallery.sqlite3') as gallery:
        client = gallery.client
        session = open_gallery(client, gallery_input('atlas'))['session_id']
        client.post('tick', session_id=session, tick=1)
        client.deliver(client.post('seal', session_id=session, board_id='L', tick=1,
                                   request_id='base-left'))
        client.deliver(client.post('seal', session_id=session, board_id='R', tick=1,
                                   request_id='base-right'))

        application = client.post('clock', session_id=session, extra_ticks=2, request_id='apply-1')
        authorization_id = application['authorization_id']
        ready = client.post('clock', authorization_id=authorization_id, request_id='confirm-1')
        authorization = ready['authorization']
        client.raw_post('field-clock', {'authorization': authorization, 'action': 'install',
                                        'request_id': 'install-1'})
        client.raw_post('field-clock', {'authorization': authorization, 'action': 'open',
                                        'request_id': 'open-2', 'tick': 2})

        # 馆台断联后，触板台仍沿原入口收触、封拍并停表。
        with venue_unavailable(gallery):
            press = client.post('touch', session_id=session, board_id='L', tick=2,
                                request_id='press-2')
            sealed = client.post('seal', session_id=session, board_id='R', tick=2,
                                 request_id='seal-2')
            stop = client.raw_post('field-clock', {'authorization': authorization,
                                                   'action': 'stop', 'request_id': 'stop-1'})
        gallery.restart()
        client = gallery.client
        _wait_ready(client, session)

        held_delivery = client.get('delivery', delivery_id=press['delivery_id'])
        try:
            client.post('receive', evidence=held_delivery)
            raise AssertionError('early delivery should be held with 202')
        except RejectedRequest as error:
            held = {'status': error.status, 'error': error.code}

        synced = client.post('clock-sync', authorization_id=authorization_id,
                             stop_receipt=stop, request_id='sync-1')
        client.post('receive', evidence=held_delivery)
        client.deliver(sealed)
        client.post('close', session_id=session)
        report = client.post('report', session_id=session)
        result = {
            'application': {key: application[key] for key in
                            ('base_tick', 'limit_tick', 'phase', 'policy')},
            'field_stop': stop,
            'early_delivery': held,
            'synced': synced,
            'report_last_tick': report['last_tick'],
            'report_entries': [(entry['tick'], entry['group_id'], entry['status'],
                                entry.get('clip', {}).get('audio_id'))
                               for entry in report['entries']],
        }
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == '__main__':
    main()
