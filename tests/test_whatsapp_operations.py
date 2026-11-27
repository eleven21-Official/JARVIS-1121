"""Operation admission/lifecycle regressions. No UI, COM, keys or messages."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from core import whatsapp_operations as operations


def request(**updates):
    value = {'target': 'contact', 'contact_name': 'PRIVATE_CONTACT',
             'message': 'PRIVATE_MESSAGE வணக்கம்', 'mode': 'draft'}
    value.update(updates)
    return value


class Lease:
    def __init__(self, gate):
        self.gate = gate
        self.closed = False

    def close(self):
        if not self.closed:
            self.closed = True
            self.gate.closed += 1
            self.gate.lock.release()


class Gate:
    """Real nonblocking lease, transferable from admission to worker thread."""
    def __init__(self):
        self.lock = threading.Lock()
        self.attempts = 0
        self.closed = 0

    def acquire(self):
        self.attempts += 1
        return Lease(self) if self.lock.acquire(blocking=False) else None


class OperationAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        log_path = str(Path(self.temp.name)/'operations.jsonl')
        logging = mock.patch.dict(os.environ, {'JARVIS_WHATSAPP_OPERATION_LOG': log_path})
        logging.start()
        self.addCleanup(logging.stop)
        self.gate = Gate()
        self.manager = operations.OperationManager(process_gate=self.gate, recent_seconds=30)

    def scope(self, call='call-1', turn=1, session='session-1'):
        return operations.request_context(session, call, turn, delivery='tool')

    def admit(self, params=None):
        decision = self.manager.reserve(params or request())
        self.assertEqual(decision.kind, 'admitted')
        return decision.operation

    def test_real_threads_atomically_admit_only_one_operation(self):
        barrier = threading.Barrier(12)
        def reserve(index):
            with self.scope('call-'+str(index)):
                barrier.wait(2)
                return self.manager.reserve(request())
        with ThreadPoolExecutor(max_workers=12) as pool:
            decisions = list(pool.map(reserve, range(12)))
        admitted = [d for d in decisions if d.kind == 'admitted']
        self.assertEqual(len(admitted), 1)
        self.assertTrue(all(d.kind in ('admitted', 'busy', 'duplicate') for d in decisions))
        self.assertEqual(self.gate.closed, 0)
        self.manager.finish(admitted[0].operation, 'status=failed sent=false')
        self.assertEqual(self.gate.closed, 1)

    def test_same_call_id_reuses_existing_operation_before_worker_start(self):
        with self.scope():
            operation = self.admit()
            again = self.manager.reserve(request())
        self.assertEqual(again.kind, 'duplicate')
        self.assertIs(again.operation, operation)
        self.assertFalse(operation.completion.done())
        self.manager.finish(operation, 'FINAL_RESULT')

    def test_different_request_is_busy_without_acquiring_another_lease(self):
        operation = self.admit()
        other = self.manager.reserve(request(message='Another message'))
        self.assertEqual(other.kind, 'busy')
        self.assertIs(other.operation, operation)
        self.assertEqual(self.gate.closed, 0)
        self.manager.finish(operation, 'FINAL_RESULT')

    def test_completed_duplicate_returns_same_future_and_result(self):
        with self.scope():
            operation = self.admit()
            self.manager.finish(operation, 'FINAL_RESULT')
            replay = self.manager.reserve(request())
        self.assertEqual(replay.kind, 'duplicate')
        self.assertIs(replay.operation.completion, operation.completion)
        self.assertEqual(replay.operation.completion.result(.1), 'FINAL_RESULT')

    def test_new_call_in_same_user_turn_does_not_repeat_completed_intent(self):
        with self.scope('call-1'):
            operation = self.admit()
            self.manager.finish(operation, 'FINAL_RESULT')
        with self.scope('call-2'):
            replay = self.manager.reserve(request())
        self.assertEqual(replay.kind, 'duplicate')
        self.assertIs(replay.operation, operation)

    def test_new_explicit_user_turn_can_request_same_draft_again(self):
        with self.scope('call-1', turn=1):
            operation = self.admit()
            self.manager.finish(operation, 'status=done sent=false')
        with self.scope('call-2', turn=2):
            next_operation = self.admit()
        self.assertIsNot(next_operation, operation)
        self.manager.finish(next_operation, 'status=done sent=false')

    def test_uncertain_send_is_not_automatically_repeated_without_new_user_turn(self):
        params = request(mode='send')
        with self.scope('call-1', turn=1):
            operation = self.admit(params)
            self.manager.finish(operation, 'status=unverified sent=unknown delivery_verified=false')
        with self.scope('call-2', turn=1):
            again = self.manager.reserve(params)
        self.assertEqual(again.kind, 'duplicate')
        self.assertIs(again.operation, operation)

    def test_unverified_explicit_no_send_keeps_recent_dedupe_without_uncertain_fence(self):
        params = request(mode='send')
        with self.scope('call-1', turn=1):
            operation = self.admit(params)
            self.manager.finish(operation, "status=unverified message='UI stopped before Send' sent=false")
        with self.scope('call-2', turn=1):
            recent = self.manager.reserve(params)
        self.assertEqual(recent.kind, 'duplicate')
        self.assertIs(recent.operation, operation)
        with self.scope('call-3', turn=1), \
                mock.patch.object(operations.time, 'perf_counter', return_value=operation.finished + 31):
            after_cache = self.manager.reserve(params)
        self.assertEqual(after_cache.kind, 'admitted')
        self.manager.finish(after_cache.operation, 'status=failed sent=false')

    def test_unverified_explicit_no_send_does_not_fence_changed_intent_in_scope(self):
        with self.scope('call-1', turn=1):
            operation = self.admit(request(mode='send'))
            self.manager.finish(operation, 'status=unverified sent=false')
        with self.scope('call-2', turn=1):
            fresh = self.manager.reserve(request(mode='send', message='A different explicit intent'))
        self.assertEqual(fresh.kind, 'admitted')
        self.manager.finish(fresh.operation, 'status=done sent=false')

    def test_invoked_or_unknown_send_keeps_scope_fence_after_cache_expiry(self):
        for number, result in enumerate(('status=unverified sent=unknown',
                                         'status=unverified sent=false send_invoked=true'), 1):
            with self.subTest(result=result):
                manager = operations.OperationManager(process_gate=Gate(), recent_seconds=30)
                with self.scope('call-a', turn=number):
                    first = manager.reserve(request(mode='send'))
                    self.assertEqual(first.kind, 'admitted')
                    manager.finish(first.operation, result)
                with self.scope('call-b', turn=number), \
                        mock.patch.object(operations.time, 'perf_counter', return_value=first.operation.finished + 31):
                    next_request = manager.reserve(request(mode='send', message='Changed automatic retry'))
                self.assertEqual(next_request.kind, 'duplicate')
                self.assertIs(next_request.operation, first.operation)

    def test_finished_journal_includes_only_safe_result_facts(self):
        operation = self.admit(request(mode='send'))
        self.manager.finish(operation, "status=unverified message='PRIVATE_MESSAGE sent=unknown' sent=false send_invoked=false")
        log_path = Path(os.environ['JARVIS_WHATSAPP_OPERATION_LOG'])
        rows = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines()]
        final = next(row for row in rows if row['event'] == 'worker_finished')
        self.assertEqual((final['result_status'], final['sent'], final['send_invoked']),
                         ('unverified', 'false', 'false'))
        self.assertNotIn('PRIVATE_MESSAGE', log_path.read_text(encoding='utf-8'))

    def test_uncertain_send_remains_fenced_after_recent_result_cache_expires(self):
        params = request(mode='send')
        with self.scope('call-1', turn=1):
            operation = self.admit(params)
            self.manager.finish(operation, 'status=unverified sent=unknown delivery_verified=false')
        with self.scope('call-2', turn=1), \
                mock.patch.object(operations.time, 'perf_counter', return_value=operation.finished+31):
            again = self.manager.reserve(params)
        if again.kind == 'admitted':
            # Do not leave an active test lease behind on a failed assertion.
            self.manager.finish(again.operation, 'TEST_CLEANUP')
        self.assertEqual(again.kind, 'duplicate')
        self.assertIs(again.operation, operation)

    def test_uncertain_send_fences_changed_message_in_the_same_user_turn(self):
        with self.scope('call-1',turn=1):
            operation=self.admit(request(mode='send'))
            self.manager.finish(operation,'status=unverified delivery_verified=false')
        with self.scope('call-2',turn=1):
            again=self.manager.reserve(request(mode='send',message='Changed automatic retry text'))
        self.assertEqual(again.kind,'duplicate')
        self.assertIs(again.operation,operation)

    def test_direct_calls_keep_synchronous_repeat_drafts_compatible(self):
        first = self.admit()
        self.manager.finish(first, 'status=done sent=false')
        second = self.admit()
        self.assertIsNot(first, second)
        self.manager.finish(second, 'status=done sent=false')

    def test_shared_process_gate_blocks_a_second_manager(self):
        first = self.admit()
        other = operations.OperationManager(process_gate=self.gate)
        self.assertEqual(other.reserve(request()).kind, 'busy')
        self.manager.finish(first, 'FINAL_RESULT')
        admitted = other.reserve(request())
        self.assertEqual(admitted.kind, 'admitted')
        other.finish(admitted.operation, 'FINAL_RESULT')

    def test_completion_is_resolved_and_lease_released_exactly_once(self):
        operation = self.admit()
        notifications = []
        operation.completion.add_done_callback(lambda f: notifications.append(f.result()))
        self.manager.finish(operation, 'FIRST_RESULT')
        self.manager.finish(operation, 'LATE_RESULT')
        self.assertEqual(operation.completion.result(.1), 'FIRST_RESULT')
        self.assertEqual(notifications, ['FIRST_RESULT'])
        self.assertEqual(self.gate.closed, 1)

    def test_thread_start_failure_releases_reserved_operation(self):
        operation = self.admit()
        self.manager.fail_start(operation, 'status=failed sent=false')
        self.assertEqual(operation.completion.result(.1), 'status=failed sent=false')
        self.assertEqual(self.gate.closed, 1)
        next_operation = self.admit(request(message='New request'))
        self.manager.finish(next_operation, 'FINAL_RESULT')

    def test_late_completion_of_old_operation_cannot_unlock_new_operation(self):
        first = self.admit()
        self.manager.finish(first, 'FIRST_RESULT')
        second = self.admit(request(message='Second request'))
        self.manager.finish(first, 'LATE_FIRST_RESULT')
        self.assertFalse(second.completion.done())
        self.assertEqual(self.gate.closed, 1)
        self.assertEqual(self.manager.reserve(request(message='Third request')).kind, 'busy')
        self.manager.finish(second, 'SECOND_RESULT')
        self.assertEqual(self.gate.closed, 2)

    def test_worker_activation_is_thread_owned_and_context_does_not_leak(self):
        operation = self.admit()
        caller = threading.get_ident()
        observed = []
        def worker():
            with self.manager.activate(operation):
                observed.extend([operations.current_operation() is operation,
                                 operation.owner_thread_id == threading.get_ident(),
                                 threading.get_ident() != caller])
                operation.check_cancelled()
            observed.append(operations.current_operation() is None)
            self.manager.finish(operation, 'FINAL_RESULT')
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(observed, [True, True, True, True])
        self.assertIsNone(operations.current_operation())

    def test_operation_from_another_thread_is_rejected(self):
        operation = self.admit()
        failures = []
        with self.manager.activate(operation):
            def wrong_thread():
                try:
                    operation.check_cancelled()
                except operations.OperationThreadViolation:
                    failures.append('wrong_thread_rejected')
            thread = threading.Thread(target=wrong_thread)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())
        self.assertEqual(failures, ['wrong_thread_rejected'])
        self.assertFalse(operation.completion.done())
        self.manager.finish(operation, 'FINAL_RESULT')

    def test_cancellation_does_not_release_lease_while_worker_still_running(self):
        operation = self.admit()
        self.manager.cancel(operation.operation_id)
        self.assertTrue(operation.cancel_event.is_set())
        with self.assertRaises(Exception):
            operation.check_cancelled()
        self.assertEqual(self.manager.reserve(request(message='Other')).kind, 'busy')
        self.assertEqual(self.gate.closed, 0)
        self.manager.finish(operation, 'status=failed sent=false cancelled=true')
        self.assertEqual(self.gate.closed, 1)

    def test_scope_cancellation_does_not_cancel_another_session(self):
        with self.scope(session='session-1'):
            operation = self.admit()
        self.manager.cancel_scope('session-2')
        self.assertFalse(operation.cancel_event.is_set())
        self.manager.cancel_scope('session-1')
        self.assertTrue(operation.cancel_event.is_set())
        self.manager.finish(operation, 'CANCELLED')

    def test_shutdown_rejects_new_work_and_keeps_lease_until_worker_finishes(self):
        operation = self.admit()
        self.manager.shutdown(timeout=0)
        self.assertTrue(operation.cancel_event.is_set())
        self.assertEqual(self.manager.reserve(request()).kind, 'stopping')
        self.assertEqual(self.gate.closed, 0)
        self.manager.finish(operation, 'CANCELLED')
        self.manager.reopen()
        next_operation = self.admit(request(message='After restart'))
        self.manager.finish(next_operation, 'FINAL_RESULT')

    def test_shutdown_is_bounded_for_a_real_worker_and_retains_its_lease(self):
        operation = self.admit()
        entered, release = threading.Event(), threading.Event()
        def worker():
            with self.manager.activate(operation):
                entered.set()
                release.wait(2)
            self.manager.finish(operation, 'CANCELLED')
        thread = threading.Thread(target=worker)
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            start = time.perf_counter()
            self.manager.shutdown(timeout=.01)
            self.assertLess(time.perf_counter()-start, .5)
            self.assertTrue(operation.cancel_event.is_set())
            self.assertFalse(operation.completion.done())
            self.assertEqual(self.gate.closed, 0)
            self.assertEqual(self.manager.reserve(request()).kind, 'stopping')
        finally:
            release.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(operation.completion.result(.1), 'CANCELLED')
        self.assertEqual(self.gate.closed, 1)

    def test_completion_callback_can_reenter_admission_without_deadlock(self):
        first = self.admit()
        admitted = []
        def complete(future):
            admitted.append(self.manager.reserve(request(message='Next explicit request')))
        first.completion.add_done_callback(complete)
        thread = threading.Thread(target=self.manager.finish, args=(first, 'FIRST_RESULT'))
        thread.start()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(admitted), 1)
        self.assertEqual(admitted[0].kind, 'admitted')
        self.manager.finish(admitted[0].operation, 'NEXT_RESULT')

    def test_snapshot_contains_only_metadata_and_no_recipient_or_message(self):
        operation = self.admit()
        value = json.dumps(self.manager.snapshot())
        self.assertNotIn('PRIVATE_CONTACT', value)
        self.assertNotIn('PRIVATE_MESSAGE', value)
        self.assertNotIn('வணக்கம்', value)
        self.manager.finish(operation, 'FINAL_RESULT')


class FileGateProcessTests(unittest.TestCase):
    def test_real_child_process_cannot_acquire_until_owner_closes_lease(self):
        script = (
            "import sys; from core.whatsapp_operations import FileGate; "
            "lease=FileGate(sys.argv[1]).acquire(); "
            "print('busy' if lease is None else 'acquired'); "
            "lease.close() if lease is not None else None"
        )
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'operation.lock'
            gate = operations.FileGate(path)
            lease = gate.acquire()
            self.assertIsNotNone(lease)
            def child():
                result = subprocess.run(
                    [sys.executable, '-c', script, str(path)],
                    cwd=str(Path(__file__).resolve().parents[1]),
                    capture_output=True, text=True, timeout=10,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()
            try:
                self.assertEqual(child(), 'busy')
            finally:
                lease.close()
            self.assertEqual(child(), 'acquired')

    def test_real_file_lease_can_be_released_by_its_worker_thread(self):
        with tempfile.TemporaryDirectory() as folder:
            gate = operations.FileGate(Path(folder)/'operation.lock')
            lease = gate.acquire()
            self.assertIsNotNone(lease)
            thread = threading.Thread(target=lease.close)
            thread.start()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            next_lease = gate.acquire()
            self.assertIsNotNone(next_lease)
            next_lease.close()


if __name__ == '__main__':
    unittest.main()
