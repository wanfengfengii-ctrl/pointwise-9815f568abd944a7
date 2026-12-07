from clock_fixture import venue_unavailable
from tests.support import GalleryTest, RejectedRequest, gallery_input, open_gallery


class ClockTests(GalleryTest):
    def apply(self, session, extra_ticks, request_id):
        result = self.client.post('clock', session_id=session, extra_ticks=extra_ticks,
                                  request_id=request_id)
        self.assertEqual(result['session_id'], session)
        self.assertEqual(result['phase'], 'preparing')
        self.assertEqual(result['policy'], 'on_request')
        self.assertIsNone(result['authorization'])
        return result

    def confirm(self, authorization_id, request_id):
        result = self.client.post('clock', authorization_id=authorization_id, request_id=request_id)
        self.assertEqual(result['phase'], 'ready')
        self.assertEqual(result['authorization']['authorization_id'], authorization_id)
        return result

    def field(self, authorization, action_name, request_id, **extra):
        body = {'authorization': authorization, 'action': action_name,
                'request_id': request_id, **extra}
        return self.client.raw_post('field-clock', body)

    def reject_field(self, code, authorization, action_name, request_id, *, status=409, **extra):
        body = {'authorization': authorization, 'action': action_name,
                'request_id': request_id, **extra}
        try:
            self.client.raw_post('field-clock', body)
        except RejectedRequest as error:
            self.assertEqual((error.status, error.code), (status, code))
        else:
            raise AssertionError(f'expected {status} {code}')

    def expect_202(self, action, authorization_id, **payload):
        try:
            self.client.post(action, **payload)
        except RejectedRequest as error:
            self.assertEqual((error.status, error.code), (202, 'extension_pending'))
            return error
        raise AssertionError('expected 202 extension_pending')

    def test_apply_query_and_idempotent_replay(self):
        session = self.open_gallery('atlas')
        self.tick(session, 1)
        application = self.apply(session, 2, 'extend-1')
        self.assertEqual((application['base_tick'], application['limit_tick']), (1, 3))
        # 同号同参重投返回相同首执。
        again = self.client.post('clock', session_id=session, extra_ticks=2, request_id='extend-1')
        self.assertEqual(again, application)
        # GET /clock 查询不改变进度。
        queried = self.client.get('clock', authorization_id=application['authorization_id'])
        self.assertEqual(queried, application)
        self.assertEqual(self.client.get('clock', session_id=session), application)
        # 每个未闭场次只受理一次；同号改参为 409。
        self.rejected('request_conflict', 'clock', session_id=session, extra_ticks=3,
                      request_id='extend-1')
        self.rejected('authorization_exists', 'clock', session_id=session, extra_ticks=1,
                      request_id='extend-other')
        self.rejected('unknown_authorization', 'clock', method='get', status=404,
                      authorization_id='auth-unknown')
        self.rejected('unknown_authorization', 'clock', method='get', status=404,
                      session_id=self.open_gallery('atlas'))
        for bad_ticks in (0, 4):
            self.rejected('invalid_extra_ticks', 'clock', status=400,
                          session_id=session, extra_ticks=bad_ticks, request_id='bad')
        self.rejected('invalid_extra_ticks', 'clock', status=400,
                      session_id=session, extra_ticks=True, request_id='bad-bool')
        self.rejected('invalid_extra_ticks', 'clock', status=400,
                      session_id=session, extra_ticks='2', request_id='bad-text')

    def test_offline_extension_story_with_press_and_report(self):
        session = open_gallery(self.client, gallery_input('atlas'))['session_id']
        self.tick(session, 1)
        # 第 1 拍先按原规则核结，复通后场报便只体现续开范围。
        self.client.deliver(self.client.post('seal', session_id=session, board_id='L', tick=1,
                                             request_id='L-empty-1'))
        self.client.deliver(self.client.post('seal', session_id=session, board_id='R', tick=1,
                                             request_id='R-empty-1'))
        application = self.apply(session, 2, 'extend-1')
        authorization_id = application['authorization_id']
        ready = self.confirm(authorization_id, 'ready-1')
        authorization = ready['authorization']

        # 续拍待核时馆台开拍等候，收场也等停表。
        tick_pending = self.expect_202('tick', authorization_id, session_id=session, tick=2)
        self.assertEqual(tick_pending.status, 202)
        self.expect_202('close', authorization_id, session_id=session)

        install = self.field(authorization, 'install', 'install-1')
        self.assertEqual(install, {'authorization_id': authorization_id, 'session_id': session,
                                   'action': 'install', 'request_id': 'install-1'})
        opened = self.field(authorization, 'open', 'open-2', tick=2)
        self.assertEqual(opened, {'authorization_id': authorization_id, 'session_id': session,
                                  'action': 'open', 'request_id': 'open-2', 'last_tick': 2})

        # 馆台不可读：现场仍可收触、封拍、停表。
        with venue_unavailable(self.gallery):
            self.assertEqual(self._silent_503(session), 503)
            press = self.client.post('touch', session_id=session, board_id='L', tick=2,
                                     request_id='L-press-2')
            sealed = self.client.post('seal', session_id=session, board_id='R', tick=2,
                                      request_id='R-seal-2')
            stop = self.field(authorization, 'stop', 'stop-1')
        self.assertEqual(press['status'], 'accepted')
        self.assertEqual(sealed['status'], 'sealed')
        self.assertEqual(stop, {'authorization_id': authorization_id, 'session_id': session,
                                'action': 'stop', 'request_id': 'stop-1', 'last_tick': 2})

        # 停表后迟到的安装或开拍不能恢复资格。
        self.reject_field('field_clock_stopped', authorization, 'install', 'late-install')
        self.reject_field('field_clock_stopped', authorization, 'open', 'late-open', tick=3)

        self.gallery.restart()
        # 馆台在核回停表前收到 L 的原交件：202，可原件重投。
        press_delivery = self.client.get('delivery', delivery_id=press['delivery_id'])
        self.expect_202('receive', authorization_id, evidence=press_delivery)
        try:
            self.client.post('receive', evidence=press_delivery)
        except RejectedRequest as error:
            self.assertEqual((error.status, error.code), (202, 'extension_pending'))
        else:
            raise AssertionError('re-sending the held delivery must stay pending')

        synced = self.client.post('clock-sync', authorization_id=authorization_id,
                                  stop_receipt=stop, request_id='sync-1')
        self.assertEqual(synced, {'authorization_id': authorization_id,
                                  'session_id': session, 'last_tick': 2})
        # 核回后馆台按现场实开终点收场，不再开放新拍。
        self.rejected('session_closed', 'tick', session_id=session, tick=3)
        closed = self.client.post('close', session_id=session)
        self.assertEqual(closed, {'session_id': session, 'last_tick': 2})

        # 原件重投在核回后走原实收规则；补齐封件。
        received = self.client.post('receive', evidence=press_delivery)
        self.assertEqual(received['status'], 'received')
        self.client.deliver(sealed)
        result = self.client.get('inspect', session_id=session, group_id='atlas', tick=2)
        self.assertEqual((result['status'], result['rule_id'], result['clip']['audio_id']),
                         ('started', 'ridge-alone', 'ridge'))
        self.assert_sources(result, press)

        report = self.client.post('report', session_id=session)
        self.assertEqual((report['status'], report['last_tick']), ('published', 2))
        self.assertEqual([(entry['tick'], entry['group_id'], entry['status']) for entry in report['entries']],
                         [(1, 'atlas', 'silent'), (2, 'atlas', 'started')])
        entry = report['entries'][1]
        self.assertEqual(entry['clip']['audio_id'], 'ridge')
        self.assertEqual([source['event_id'] for source in entry['sources']],
                         [press['delivery_id']])
        # 未开的授权拍（第 3 拍）不入册、无欠件。
        self.assertEqual([item['tick'] for item in report['entries']], [1, 2])

    def _silent_503(self, session):
        try:
            self.client.get('session', session_id=session)
        except RejectedRequest as error:
            return error.status
        raise AssertionError('venue stayed readable')

    def test_zero_progress_stop_keeps_base_tick(self):
        session = self.open_gallery('atlas')
        self.tick(session, 1)
        application = self.apply(session, 2, 'extend-1')
        ready = self.confirm(application['authorization_id'], 'ready-1')
        # on_request 口径：未装妥也能办理零进度停表。
        stop = self.field(ready['authorization'], 'stop', 'stop-1')
        self.assertEqual(stop['last_tick'], 1)
        synced = self.client.post('clock-sync', authorization_id=application['authorization_id'],
                                  stop_receipt=stop, request_id='sync-1')
        self.assertEqual(synced['last_tick'], 1)
        self.client.post('close', session_id=session)
        # 未续开新拍：场报仍止于第 1 拍；第 1 拍无证据时按原规则待结。
        report = self.client.post('report', session_id=session)
        self.assertEqual((report['status'], report['last_tick']), ('pending', 1))
        self.assertEqual(report['pending'], [{'tick': 1, 'group_id': 'atlas'}])

    def test_open_bounds_and_other_sessions_continue(self):
        session = self.open_gallery('atlas')
        other = self.open_gallery('atlas')
        self.tick(session, 1)
        self.tick(other, 1)
        application = self.apply(session, 1, 'extend-1')
        ready = self.confirm(application['authorization_id'], 'ready-1')
        authorization = ready['authorization']
        self.field(authorization, 'install', 'install-1')
        self.reject_field('tick_out_of_sequence', authorization, 'open', 'bad-seq', tick=3)
        opened = self.field(authorization, 'open', 'open-2', tick=2)
        self.assertEqual(opened['last_tick'], 2)
        self.reject_field('tick_out_of_bounds', authorization, 'open', 'over-limit', tick=3)
        # 其他场次照常。
        self.tick(other, 2)
        self.assertEqual(self.client.get('session', session_id=other)['last_tick'], 2)

    def test_replay_conflict_and_unknown_references(self):
        session = self.open_gallery('atlas')
        self.tick(session, 1)
        application = self.apply(session, 2, 'extend-1')
        ready = self.confirm(application['authorization_id'], 'ready-1')
        authorization = ready['authorization']
        install = self.field(authorization, 'install', 'install-1')
        # 同号同参复领相同首执。
        self.assertEqual(self.field(authorization, 'install', 'install-1'), install)
        # 成功号改参、串件、越界请求。
        self.reject_field('request_conflict', authorization, 'open', 'install-1', tick=2)
        foreign = dict(authorization)
        foreign['limit_tick'] = 99
        self.reject_field('authorization_conflict', foreign, 'stop', 'stop-x')
        self.reject_field('unknown_authorization', {**authorization, 'authorization_id': 'auth-missing'},
                          'install', 'install-x', status=404)
        self.rejected('unknown_authorization', 'clock', status=404,
                      authorization_id='auth-missing', request_id='ready-x')
        # 未装妥不能开拍。
        second_session = self.open_gallery('atlas')
        self.tick(second_session, 1)
        second = self.apply(second_session, 1, 'extend-2')
        second_ready = self.confirm(second['authorization_id'], 'ready-2')
        self.reject_field('authorization_not_installed', second_ready['authorization'],
                          'open', 'open-x', tick=2)

    def test_sync_validation_codes(self):
        session = self.open_gallery('atlas')
        self.tick(session, 1)
        application = self.apply(session, 2, 'extend-1')
        ready = self.confirm(application['authorization_id'], 'ready-1')
        authorization = ready['authorization']
        self.field(authorization, 'install', 'install-1')
        self.field(authorization, 'open', 'open-2', tick=2)
        stop = self.field(authorization, 'stop', 'stop-1')
        # 字段无效 400。
        self.rejected('invalid_stop_receipt', 'clock-sync', status=400,
                      authorization_id=application['authorization_id'],
                      stop_receipt={'action': 'stop'}, request_id='sync-bad')
        # 异参：指向他场。
        wrong = {**stop, 'session_id': session + 100}
        self.rejected('request_conflict', 'clock-sync',
                      authorization_id=application['authorization_id'],
                      stop_receipt=wrong, request_id='sync-wrong')
        # 越界：终点超出授权。
        over = {**stop, 'last_tick': 9}
        self.rejected('tick_out_of_bounds', 'clock-sync',
                      authorization_id=application['authorization_id'],
                      stop_receipt=over, request_id='sync-over')
        # 正常核回，同号同参复领。
        synced = self.client.post('clock-sync', authorization_id=application['authorization_id'],
                                  stop_receipt=stop, request_id='sync-1')
        replay = self.client.post('clock-sync', authorization_id=application['authorization_id'],
                                  stop_receipt=stop, request_id='sync-1')
        self.assertEqual(replay, synced)
        self.rejected('authorization_synced', 'clock-sync',
                      authorization_id=application['authorization_id'],
                      stop_receipt=stop, request_id='sync-again')
        self.assertEqual(self.client.get('clock', session_id=session)['phase'], 'synced')

    def test_emptily_opened_extension_tick_settles_on_sync(self):
        session = self.open_gallery('atlas')
        self.tick(session, 1)
        self.client.deliver(self.client.post('seal', session_id=session, board_id='L', tick=1,
                                             request_id='L-empty-1'))
        self.client.deliver(self.client.post('seal', session_id=session, board_id='R', tick=1,
                                             request_id='R-empty-1'))
        application = self.apply(session, 2, 'extend-1')
        ready = self.confirm(application['authorization_id'], 'ready-1')
        authorization = ready['authorization']
        self.field(authorization, 'install', 'install-1')
        self.field(authorization, 'open', 'open-2', tick=2)
        # 第 2 拍无人触摸，两块板均封空；核回后按原规则实收封件。
        left_seal = self.client.post('seal', session_id=session, board_id='L', tick=2,
                                     request_id='L-empty')
        right_seal = self.client.post('seal', session_id=session, board_id='R', tick=2,
                                      request_id='R-empty')
        stop = self.field(authorization, 'stop', 'stop-1')
        self.client.post('clock-sync', authorization_id=application['authorization_id'],
                         stop_receipt=stop, request_id='sync-1')
        # 核回时封件尚未实收：已实际开过的空拍按原规则待结。
        self.client.post('close', session_id=session)
        pending = self.client.post('report', session_id=session)
        self.assertEqual(pending['status'], 'pending')
        self.assertEqual(pending['pending'], [{'tick': 2, 'group_id': 'atlas'}])
        self.client.deliver(left_seal)
        self.client.deliver(right_seal)
        report = self.client.post('report', session_id=session)
        self.assertEqual(report['status'], 'published')
        self.assertEqual([entry['tick'] for entry in report['entries']], [1, 2])
        self.assertEqual(report['entries'][1]['status'], 'silent')
        self.assertEqual(report['entries'][1], {'group_id': 'atlas', 'tick': 2, 'status': 'silent'})

    def test_opened_tick_waits_for_seal_evidence_after_sync(self):
        session = self.open_gallery('atlas')
        self.tick(session, 1)
        # 第 1 拍先核结，只剩续开的第 2 拍待结。
        self.client.deliver(self.client.post('seal', session_id=session, board_id='L', tick=1,
                                             request_id='L-empty-1'))
        self.client.deliver(self.client.post('seal', session_id=session, board_id='R', tick=1,
                                             request_id='R-empty-1'))
        application = self.apply(session, 2, 'extend-1')
        ready = self.confirm(application['authorization_id'], 'ready-1')
        authorization = ready['authorization']
        self.field(authorization, 'install', 'install-1')
        self.field(authorization, 'open', 'open-2', tick=2)
        press = self.client.post('touch', session_id=session, board_id='L', tick=2,
                                 request_id='L-press')
        stop = self.field(authorization, 'stop', 'stop-1')
        self.client.post('clock-sync', authorization_id=application['authorization_id'],
                         stop_receipt=stop, request_id='sync-1')
        self.client.post('close', session_id=session)
        # 已实际开过的空拍仍须核结：缺封件时待结。
        pending = self.client.post('report', session_id=session)
        self.assertEqual(pending['status'], 'pending')
        self.assertEqual(pending['pending'], [{'tick': 2, 'group_id': 'atlas'}])
        self.client.deliver(press)
        self.client.deliver(self.client.post('seal', session_id=session, board_id='L', tick=2,
                                             request_id='L-seal'))
        self.client.deliver(self.client.post('seal', session_id=session, board_id='R', tick=2,
                                             request_id='R-empty'))
        report = self.client.post('report', session_id=session)
        self.assertEqual(report['status'], 'published')
        ridge_entry = next(entry for entry in report['entries'] if entry['tick'] == 2)
        self.assertEqual(ridge_entry['clip']['audio_id'], 'ridge')
        self.assertEqual([source['request_id'] for source in ridge_entry['sources']],
                         ['L-press'])

    def test_lost_confirmation_reply_can_reclaim(self):
        session = self.open_gallery('atlas')
        self.tick(session, 1)
        application = self.apply(session, 2, 'extend-1')
        args = {'authorization_id': application['authorization_id'], 'request_id': 'ready-1'}
        committed = self.gallery.lose_reply('clock', **args)
        self.assertEqual(committed['phase'], 'ready')
        self.gallery.restart()
        self.assertEqual(self.client.post('clock', **args), committed)
        self.assertEqual(self.client.get('clock', authorization_id=args['authorization_id']),
                         committed)
