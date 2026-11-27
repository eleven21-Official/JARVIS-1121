"""Pipeline/fault-injection regressions; these are not Windows send acceptance.

Only temporary cooldown databases and injected send functions are used here.
"""
import hashlib
from contextlib import closing
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import whatsapp_auto_reply as away
from core import whatsapp_notifications as notifications
from plugins import _whatsapp_name_search as search


def preview(number=1, name='Example', text='Private test body', ambiguous=False):
    return notifications.Preview(('app', str(number), str(number)), name, text, ambiguous)


class LedgerSettlementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'cooldown.sqlite3'
        self.ledger = away.Cooldown(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_confirmed_pre_send_failure_releases_owned_claim(self):
        self.assertTrue(self.ledger.claim('Example'))
        self.ledger.settle('Example', 'pre_send_failed')
        self.assertTrue(away.Cooldown(self.path).claim('example'))

    def test_invoked_and_uncertain_outcomes_remain_persistently_fenced(self):
        for outcome in ('invoked', 'uncertain'):
            with self.subTest(outcome=outcome):
                self.assertTrue(self.ledger.claim(outcome))
                self.ledger.settle(outcome, outcome)
                self.assertFalse(away.Cooldown(self.path).claim(outcome))

    def test_another_ledger_cannot_release_an_owned_pending_claim(self):
        self.assertTrue(self.ledger.claim('Example'))
        other = away.Cooldown(self.path)
        other.settle('Example', 'pre_send_failed')
        self.assertFalse(other.claim('Example'))
        self.ledger.settle('Example', 'pre_send_failed')
        self.assertTrue(other.claim('Example'))

    def test_legacy_row_is_preserved_as_unknown(self):
        key = hashlib.sha256(b'example').hexdigest()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE attempts (contact TEXT PRIMARY KEY, at REAL NOT NULL)')
            db.execute('INSERT INTO attempts VALUES (?, ?)', (key, time.time()))
        self.assertFalse(self.ledger.claim('Example'))
        self.ledger.settle('Example', 'pre_send_failed')
        self.assertFalse(away.Cooldown(self.path).claim('Example'))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT contact FROM attempts').fetchall(), [(key,)])


class AutoReplyPipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.monitor = notifications.Monitor()
        self.monitor.state = 'running'
        self.flags = Mock(return_value=True)
        self.send = Mock(return_value='status=unverified send_invoked=true sent=unknown')
        self.auto = away.AutoReply(lambda: self.monitor, self.flags, self.send,
                                  away.Cooldown(Path(self.tmp.name) / 'ledger.sqlite3'))
        self.auto._log = Mock()
        self.gate = Mock(return_value='[CONFIRMATION_PENDING] Review HUD')

    def tearDown(self):
        self.auto.disable()
        if self.auto.thread:
            self.auto.thread.join(2)
            self.assertFalse(self.auto.thread.is_alive(), 'away worker did not stop')
        self.tmp.cleanup()

    def enable(self):
        self.assertIn('[CONFIRMATION_PENDING]', self.auto.request_global(self.gate))
        self.assertIn('ON', self.gate.call_args.args[3]())

    def wait(self, predicate):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.005)
        self.fail('pipeline did not reach expected state')

    def events(self, name):
        return [call for call in self.auto._log.call_args_list
                if call.args and call.args[0] == name]

    def finished(self, attempts=1):
        self.wait(lambda: self.auto.attempted >= attempts and not self.auto.active)

    def test_monitor_bridge_baseline_and_identical_notifications_never_dispatch(self):
        self.enable()
        with patch.object(notifications, 'MONITOR', self.monitor), patch.object(away, 'AUTO', self.auto):
            self.assertEqual(self.monitor._remember([preview(0)], baseline=True), 0)
            self.assertEqual(self.monitor._remember([preview(0)]), 0)
            self.send.assert_not_called()
            self.assertEqual(self.monitor._remember([preview(1), preview(1)]), 1)
            self.finished()
            self.assertEqual(self.monitor._remember([preview(1)]), 0)
            self.assertEqual(self.monitor._remember([preview(2)]), 1)
            self.assertEqual(self.send.call_count, 1)
            self.assertTrue(self.events('queue_admitted'))
            self.assertTrue(self.events('dispatch'))
            self.assertTrue(self.events('completion'))

    def test_pre_send_failure_allows_only_a_fresh_event(self):
        self.send.side_effect = ['status=failed sent=false busy=true',
                                 'status=unverified send_invoked=true sent=unknown']
        self.enable()
        self.auto.offer([preview(1)])
        self.finished()
        self.auto.offer([preview(1)])
        self.assertEqual(self.send.call_count, 1)
        self.auto.offer([preview(2)])
        self.finished(2)
        self.assertEqual(self.send.call_count, 2)
        self.assertTrue(self.events('failure'))

    def test_unverified_result_with_explicit_no_send_is_pre_send_failure(self):
        self.send.return_value = 'status=unverified sent=false reason=stale_query'
        self.enable()
        self.auto.offer([preview(1)])
        self.finished()
        self.auto.offer([preview(2)])
        self.finished(2)
        self.assertEqual(self.send.call_count, 2)

    def test_send_invoked_takes_priority_over_contradictory_no_send_flag(self):
        self.send.return_value = 'status=unverified sent=false send_invoked=true'
        self.enable()
        self.auto.offer([preview(1)])
        self.finished()
        self.auto.offer([preview(2)])
        self.assertEqual(self.send.call_count, 1)
        self.assertFalse(self.auto.ledger.claim('Example'))

    def test_global_diagnostics_correlate_queue_dispatch_completion_and_skip(self):
        self.enable()
        self.auto.offer([preview(1)])
        self.finished()
        self.auto.offer([preview(1)])
        event_ids = [self.events(stage)[0].kwargs.get('event_id')
                     for stage in ('queue_admitted', 'dispatch', 'completion', 'skip')]
        self.assertTrue(event_ids[0])
        self.assertEqual(len(set(event_ids)), 1)
        self.assertTrue(self.events('skip')[0].kwargs.get('reason'))
        self.assertGreaterEqual(self.events('dispatch')[0].kwargs['queue_wait_seconds'], 0)
        self.assertGreaterEqual(self.events('completion')[0].kwargs['elapsed_seconds'], 0)

    def test_cancellation_after_claim_releases_only_confirmed_unsent_attempt(self):
        self.enable()
        original_claim = self.auto.ledger.claim
        def cancelled_claim(name):
            result = original_claim(name)
            self.auto.cancel.set()
            return result
        with patch.object(self.auto.ledger, 'claim', side_effect=cancelled_claim):
            self.auto.offer([preview(1)])
            self.wait(lambda: self.auto.skipped >= 1 and not self.auto.active)
        self.send.assert_not_called()
        self.assertTrue(self.auto.ledger.claim('Example'))

    def test_failed_settlement_preserves_pending_cooldown(self):
        self.send.return_value = 'status=failed sent=false'
        self.enable()
        with patch.object(self.auto.ledger, 'settle', side_effect=OSError('disk unavailable')):
            self.auto.offer([preview(1)])
            self.finished()
        self.auto.offer([preview(2)])
        self.wait(lambda: self.auto.skipped >= 1 and not self.auto.active)
        self.assertEqual(self.send.call_count, 1)
        self.assertFalse(self.auto.ledger.claim('Example'))

    def test_unknown_malformed_and_exception_results_never_retry(self):
        for number, result in enumerate(('status=unverified sent=unknown', 'unexpected output',
                                         RuntimeError('private provider failure')), 10):
            with self.subTest(result=type(result).__name__):
                self.send.side_effect = result if isinstance(result, Exception) else None
                self.send.return_value = result
                if not self.auto.global_on:
                    self.enable()
                before = self.send.call_count
                name = 'Example ' + str(number)
                self.auto.offer([preview(number, name)])
                self.wait(lambda: self.send.call_count == before + 1 and not self.auto.active)
                self.auto.offer([preview(number + 100, name)])
                self.assertEqual(self.send.call_count, before + 1)
                self.assertFalse(self.auto.ledger.claim(name))

    def test_off_cancels_active_operation_and_discards_queued_contact(self):
        entered = threading.Event()
        def slow(name, cancel):
            entered.set()
            cancel.wait(2)
            return 'status=failed sent=false cancelled=true'
        self.send.side_effect = slow
        self.enable()
        self.auto.offer([preview(1), preview(2, 'Queued Contact')])
        self.assertTrue(entered.wait(1))
        player = Mock()
        report = self.auto.report(player, stop=True)
        self.assertIn('OFF', report)
        self.finished()
        self.assertTrue(self.send.call_args.args[1].is_set())
        self.assertEqual(self.send.call_count, 1)
        self.assertFalse(self.auto.queue)
        final = self.auto.report(player)
        self.assertIn('Example', final)
        self.assertIn('Queued Contact', final)
        self.assertNotIn('Private test body', final)
        self.assertIn('cancel', final.lower())
        self.assertTrue(self.events('disabled'))
        self.auto.offer([preview(3, 'After OFF')])
        self.assertEqual(self.send.call_count, 1)

    def test_queued_and_inflight_same_contact_do_not_overlap(self):
        entered = threading.Event()
        release = threading.Event()
        def slow(name, cancel):
            entered.set()
            release.wait(1)
            return 'status=unverified send_invoked=true sent=unknown'
        self.send.side_effect = slow
        self.enable()
        self.auto.offer([preview(1)])
        self.assertTrue(entered.wait(1))
        self.auto.offer([preview(2), preview(3)])
        self.assertFalse(self.auto.queue)
        self.assertEqual(self.send.call_count, 1)
        release.set()
        self.finished()
        self.assertEqual(self.send.call_count, 1)
        self.assertTrue(self.events('skip'))

    def test_expired_event_does_not_consume_cooldown(self):
        self.enable()
        observed_at = time.monotonic() - away.MAX_AGE - 1
        # This event belongs to the active session but expired while waiting.
        with self.auto.cv:
            self.auto.started_at = observed_at - 1
        self.auto.offer([preview(1)], observed_at=observed_at)
        self.wait(lambda: self.auto.skipped >= 1 and not self.auto.active)
        self.send.assert_not_called()
        self.assertTrue(self.auto.ledger.claim('Example'))

    def test_report_records_ambiguous_contact_without_exposing_body(self):
        self.enable()
        self.auto.offer([preview(1, 'Group title', ambiguous=True)])
        player = Mock()
        report = self.auto.report(player, stop=True)
        self.assertIn('Group title', report)
        self.assertIn('ambiguous', report)
        self.assertNotIn('Private test body', report)
        self.send.assert_not_called()


class ConcreteAwayHeaderTests(unittest.TestCase):
    def match(self, label):
        rect = (500, 20, 1100, 80)
        header = SimpleNamespace(Name=label, ControlTypeName='ButtonControl',
                                 GetChildren=lambda: [], GetLegacyIAccessiblePattern=lambda: None)
        window = SimpleNamespace(BoundingRectangle=SimpleNamespace(left=0, top=0,
                                                                   right=1366, bottom=720))
        with patch.object(search, '_typed_nodes', return_value=[(header, rect, label.casefold(), 'ButtonControl')]), \
                patch.object(search, '_header_details_original', return_value=(False, [])):
            return search._away_notification_match(None, window, 'Example', preview())

    def test_exact_contact_info_header_is_accepted(self):
        self.assertTrue(self.match('Contact info Example'))

    def test_group_info_header_is_rejected(self):
        self.assertFalse(self.match('Group info Example'))

    def test_contact_name_prefix_collision_is_rejected(self):
        self.assertFalse(self.match('Contact info Example Other'))


class GlobalActivationStartupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.monitor = notifications.Monitor()
        self.flags = Mock(return_value=True)
        self.send = Mock()
        self.auto = away.AutoReply(lambda: self.monitor, self.flags, self.send,
                                  away.Cooldown(Path(self.tmp.name) / 'ledger.sqlite3'))
        self.auto._log = Mock()
        self.gate = Mock(return_value='[CONFIRMATION_PENDING] Review HUD')
        self.gate_patch = patch('core.confirm.request', self.gate)
        self.gate_patch.start()
        self.monitor.start = Mock(side_effect=self.start_monitor)

    def start_monitor(self, player=None):
        with self.monitor.lock:
            self.monitor.state = 'starting'
        return 'Monitoring starting'

    def wait(self, predicate):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.005)
        self.fail('activation worker did not settle')

    def tearDown(self):
        self.auto.disable()
        self.wait(lambda: not self.auto.activation_starting)
        if self.auto.thread:
            self.auto.thread.join(2)
        self.gate_patch.stop()
        self.tmp.cleanup()

    def test_one_command_starts_monitor_quickly_then_requests_one_physical_gate(self):
        player = Mock()
        started = time.perf_counter()
        result = self.auto.request_global_when_ready(player)
        self.assertLess(time.perf_counter() - started, .5)
        self.assertIn('remains OFF', result)
        self.monitor.start.assert_called_once_with(player)
        self.gate.assert_not_called()
        self.assertFalse(self.auto.global_on)
        with self.monitor.lock:
            self.monitor.state = 'running'
        self.wait(lambda: self.gate.called and not self.auto.activation_starting)
        self.gate.assert_called_once()
        self.assertTrue(self.auto.approval_pending)
        self.assertFalse(self.auto.global_on, 'readiness must never auto-accept confirmation')
        self.send.assert_not_called()
        # This explicitly invokes the fake HUD callback, as a physical click would.
        self.assertIn('ON', self.gate.call_args.args[3]())
        self.assertTrue(self.auto.global_on)

    def test_repeated_pending_commands_do_not_start_multiple_workers(self):
        self.auto.request_global_when_ready()
        for _ in range(5):
            self.assertIn('pending', self.auto.request_global_when_ready())
        self.monitor.start.assert_called_once()
        with self.monitor.lock:
            self.monitor.state = 'running'
        self.wait(lambda: self.gate.called and not self.auto.activation_starting)
        self.auto.request_global_when_ready()
        self.gate.assert_called_once()
        self.assertFalse(self.auto.global_on)

    def test_off_invalidates_startup_before_monitor_becomes_ready(self):
        self.auto.request_global_when_ready()
        self.auto.disable()
        with self.monitor.lock:
            self.monitor.state = 'running'
        self.wait(lambda: not self.auto.activation_starting)
        self.gate.assert_not_called()
        self.assertFalse(self.auto.global_on)
        self.assertFalse(self.auto.approval_pending)

    def test_monitor_error_never_requests_or_accepts_activation(self):
        self.auto.request_global_when_ready()
        with self.monitor.lock:
            self.monitor.state = 'error'
        self.wait(lambda: not self.auto.activation_starting)
        self.gate.assert_not_called()
        self.assertFalse(self.auto.global_on)
        self.assertTrue(any(call.args[0] == 'activation_failed' for call in self.auto._log.call_args_list))

    def test_monitor_start_exception_leaves_activation_off(self):
        self.monitor.start.side_effect = RuntimeError('unavailable')
        self.assertIn('could not start', self.auto.request_global_when_ready())
        self.assertFalse(self.auto.activation_starting)
        self.assertFalse(self.auto.global_on)
        self.gate.assert_not_called()

    def test_already_running_monitor_uses_existing_confirmation_directly(self):
        self.monitor.state = 'running'
        self.assertIn('[CONFIRMATION_PENDING]', self.auto.request_global_when_ready())
        self.monitor.start.assert_not_called()
        self.gate.assert_called_once()
        self.assertFalse(self.auto.global_on)

    def test_disabled_plugin_prevents_monitor_start_and_activation(self):
        self.flags.return_value = False
        self.assertIn('remains OFF', self.auto.request_global_when_ready())
        self.monitor.start.assert_not_called()
        self.gate.assert_not_called()
        self.assertFalse(self.auto.global_on)


if __name__ == '__main__':
    unittest.main()
