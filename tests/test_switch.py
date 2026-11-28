import unittest

from tests.switch_fixture import SwitchRig, expect_lost_reply


class SwitchTests(unittest.TestCase):
    def setUp(self):
        self.rig = self.enterContext(SwitchRig(enable_switch=True))
        self.original = self.rig.relays['original']
        self.spare = self.rig.relays['spare']

    def stage_to_beat_ten(self):
        copy = self.rig.stage()
        loss = self.original.intercept('/tick', 'after')
        expect_lost_reply(self.original, '/tick', programme='R', beat=10)
        self.assertTrue(loss.response['state'] == 'advanced')
        return copy

    def test_full_switch_takes_over_clock_promises_and_history(self):
        copy = self.stage_to_beat_ten()
        switched = self.rig.switch()
        self.assertEqual(switched, {
            'state': 'switched', 'programme': 'R', 'switch_id': 'night-swap',
            'target': 'spare', 'last_beat': 10, 'next_beat': 11,
        })

        # The spare continues from the next beat and still holds B and the C withdrawal.
        self.assertEqual(self.spare.call('/lineup', programme='R')['current'], 10)
        self.assertEqual(self.spare.call('/lookup', programme='R', request_id='B')['state'], 'accepted')
        self.assertEqual(self.spare.call('/lookup', programme='R', request_id='C')['state'], 'withdrawn')
        a = self.original.call('/lookup', programme='R', request_id='A')
        self.assertEqual((a['state'], a['receipt']['receipt_id']), ('aired', 'R/air/1'))

        # The spare walks the remaining beats; B airs with the continuous second sequence.
        for beat in range(11, 21):
            answer = self.rig.playout('/tick', node='spare', programme='R', beat=beat)
            self.assertEqual(answer['state'], 'advanced')
        b = self.spare.call('/lookup', programme='R', request_id='B')['receipt']
        self.assertEqual((b['receipt_id'], b['sequence'], b['beat']), ('R/air/2', 2, 15))
        self.assertEqual(b['text'], copy['text'])

        # Desk routes read-backs and sealing to the spare; the report keeps original identities.
        self.assertEqual(self.rig.desk('/status', programme='R', request_id='A')['receipt'], a['receipt'])
        sealed = self.rig.desk('/seal', programme='R', report_id='night-end')
        self.assertEqual(sealed['state'], 'sealed')
        rows = sealed['report']['airings']
        self.assertEqual([row['receipt']['receipt_id'] for row in rows], ['R/air/1', 'R/air/2'])
        self.assertEqual(self.rig.desk('/read_report', report_id='night-end'), sealed)

    def test_original_cannot_write_after_yielding_even_after_restart(self):
        self.stage_to_beat_ten()
        self.assertEqual(self.rig.switch()['state'], 'switched')
        for answer in (
            self.rig.playout('/tick', programme='R', beat=11),
            self.rig.playout('/withdraw-known', programme='R', request_id='B'),
        ):
            self.assertEqual((answer['state'], answer['reason']),
                             ('rejected', 'promotion_yielded'))
        old = self.original.call('/lookup', programme='R', request_id='B')['command']
        self.assertEqual(self.original.call('/receive', command=old)['reason'], 'promotion_yielded')
        # Reads still work.
        self.assertEqual(self.original.call('/lookup', programme='R', request_id='A')['state'], 'aired')

        self.rig.restart_playout()
        self.assertEqual(
            self.rig.playout('/tick', programme='R', beat=11)['reason'], 'promotion_yielded',
        )

    def test_spare_cannot_advance_before_taking_over(self):
        self.rig.stage()
        answer = self.rig.playout('/tick', node='spare', programme='R', beat=1)
        self.assertEqual(answer, {'state': 'not_found'})

    def test_switch_rejections(self):
        self.rig.stage()
        self.assertEqual(
            self.rig.switch(target='unconfigured')['reason'], 'unknown_target',
        )
        self.assertEqual(
            self.rig.switch(programme='missing', switch_id='m')['reason'], 'unknown_programme',
        )
        # The spare already runs its own programme R -> target_has_programme.
        self.rig.playout('/open', node='spare', programme='R',
                         lineup=self.rig.playout('/lineup', programme='R')['lineup'])
        self.assertEqual(self.rig.switch()['reason'], 'target_has_programme')

    def test_second_switch_after_success_is_refused_but_same_id_reads_back(self):
        self.stage_to_beat_ten()
        switched = self.rig.switch()
        self.assertEqual(self.rig.switch(), switched)
        self.assertEqual(self.rig.switch(switch_id='again')['reason'], 'switch_in_progress')
        self.assertEqual(self.rig.switch(target='other')['reason'], 'identity_mismatch')

    def test_unconfirmed_requests_block_switch_and_keep_entry_points_open(self):
        self.rig.stage()
        self.original.intercept('/receive', 'before')
        self.assertEqual(self.rig.admit('D', 20)['state'], 'pending')
        answer = self.rig.switch()
        self.assertEqual(answer, {'state': 'pending', 'reason': 'unconfirmed_requests'})
        # No switching row yet: admission and withdrawal remain available.
        self.assertIn(
            self.rig.desk('/withdraw', programme='R', request_id='D')['state'],
            {'pending', 'withdrawn'},
        )

    def test_admission_and_withdrawal_pause_during_handover(self):
        self.rig.stage()
        # Hold the yield so the switching row exists while the handover is in flight.
        held = self.original.intercept('/yield', 'after', hold=True)
        from threading import Thread
        result = {}
        thread = Thread(target=lambda: result.update(self.rig.switch()))
        thread.start()
        self.assertTrue(held.reached.wait(2))
        self.assertEqual(
            self.rig.admit('D', 20)['reason'], 'switch_in_progress',
        )
        self.assertEqual(
            self.rig.desk('/withdraw', programme='R', request_id='B')['reason'],
            'switch_in_progress',
        )
        # Releasing drops the reply (simulating packet loss); the same id resumes.
        held.resume.set()
        thread.join(2)
        self.assertEqual(result.get('state'), 'pending')
        switched = self.rig.switch()
        self.assertEqual(switched['state'], 'switched')
        # After takeover the programme accepts requests again via the spare.
        self.assertEqual(self.rig.desk('/status', programme='R', request_id='B')['state'],
                         'accepted')

    def test_lost_yield_reply_resumes_with_same_switch_id(self):
        self.stage_to_beat_ten()
        self.original.intercept('/yield', 'after')
        first = self.rig.switch()
        self.assertEqual(first, {'state': 'pending', 'reason': 'original_unavailable'})
        switched = self.rig.switch()
        self.assertEqual(switched['state'], 'switched')
        # The fixed boundary never changes as playback continues.
        self.rig.playout('/tick', node='spare', programme='R', beat=11)
        self.assertEqual(self.rig.switch(), switched)

    def test_lost_takeover_reply_resumes_without_double_import(self):
        self.stage_to_beat_ten()
        self.spare.intercept('/takeover', 'after')
        first = self.rig.switch()
        self.assertEqual(first['state'], 'pending')
        switched = self.rig.switch()
        self.assertEqual((switched['state'], switched['last_beat']), ('switched', 10))
        # No duplicate commands or receipts after the replay.
        commands = self.spare.call('/lineup', programme='R')
        self.assertEqual(commands['current'], 10)
        self.assertEqual(
            self.spare.call('/lookup', programme='R', request_id='B')['state'], 'accepted',
        )

    def test_desk_restart_mid_handover_resumes(self):
        self.stage_to_beat_ten()
        self.original.intercept('/yield', 'after')
        self.assertEqual(self.rig.switch()['state'], 'pending')
        self.rig.restart_desk()
        switched = self.rig.switch()
        self.assertEqual(switched['state'], 'switched')
        self.assertEqual(self.rig.switch(), switched)

    def test_desk_offline_spare_still_airs_and_withdrawn_redelivery_stays_dead(self):
        self.stage_to_beat_ten()
        self.rig.switch()
        c_command = self.original.call('/lookup', programme='R', request_id='C')['command']
        self.rig.stop_desk()
        for beat in range(11, 16):
            self.assertEqual(
                self.rig.playout('/tick', node='spare', programme='R', beat=beat)['state'],
                'advanced',
            )
        # The withdrawn C redelivered with its original parameters cannot air.
        self.assertEqual(
            self.spare.call('/receive', command=c_command)['state'], 'withdrawn',
        )
        b = self.spare.call('/lookup', programme='R', request_id='B')
        self.assertEqual(b['state'], 'aired')
        self.rig.restart_desk()
        self.assertEqual(
            self.rig.desk('/status', programme='R', request_id='A')['receipt']['receipt_id'],
            'R/air/1',
        )

    def test_beat_boundary_uses_last_committed_beat(self):
        self.rig.stage()
        self.original.intercept('/tick', 'after')
        expect_lost_reply(self.original, '/tick', programme='R', beat=10)
        self.assertEqual(
            self.rig.playout('/tick', programme='R', beat=11)['state'], 'advanced',
        )
        switched = self.rig.switch()
        self.assertEqual((switched['last_beat'], switched['next_beat']), (11, 12))
        self.assertEqual(
            self.rig.playout('/tick', programme='R', beat=12)['reason'], 'promotion_yielded',
        )
        self.assertEqual(
            self.rig.playout('/tick', node='spare', programme='R', beat=12)['state'], 'advanced',
        )

    def test_switch_before_any_tick_uses_null_last_beat(self):
        # The programme is open but no beat has been committed yet.
        self.rig.prepare()
        switched = self.rig.switch()
        self.assertEqual(switched['state'], 'switched')
        self.assertIsNone(switched['last_beat'])
        self.assertEqual(switched['next_beat'], 1)
        # The spare starts from the lineup's first beat.
        first = self.rig.playout('/tick', node='spare', programme='R', beat=1)
        self.assertEqual(first['state'], 'advanced')
        self.assertEqual(self.spare.call('/lineup', programme='R')['current'], 1)
        # The fixed switch result never changes after playback continues.
        self.assertEqual(self.rig.switch(), switched)

    def test_finished_programme_cannot_switch(self):
        self.rig.stage()
        self.rig.walk(10, 20)
        answer = self.rig.switch()
        self.assertEqual(answer, {'state': 'rejected', 'reason': 'shift_finished'})

    def test_other_programmes_keep_using_original(self):
        self.stage_to_beat_ten()
        self.rig.prepare('S', 'PS')
        self.rig.switch()
        # Programme S is still served by the original playout.
        self.assertEqual(self.rig.admit('A', 10, 'PS', 'S')['state'], 'accepted')
        for beat in range(1, 11):
            tick = self.rig.playout('/tick', programme='S', beat=beat)
            self.assertEqual(tick['state'], 'advanced')
        self.assertEqual(tick['aired'][0]['programme'], 'S')
        # The demoted original still refuses writes for the switched R only via guards;
        # S is unaffected and keeps its own clock.
        self.assertEqual(self.rig.playout('/lineup', programme='S')['current'], 10)


if __name__ == '__main__':
    unittest.main()
