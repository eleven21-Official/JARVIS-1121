"""Plugin boundary regressions. These tests never touch WhatsApp or user keys."""
import contextlib
import io
import os
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest import mock

from core import outcome
from core import whatsapp_operations as operations
from plugins import whatsapp_message as plugin


def contact_request(**changes):
    return {"target": "contact", "contact_name": "Example Contact",
            "message": "Hello", "mode": "draft", **changes}


class IsolatedOperations(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.manager=operations.OperationManager(process_gate=operations.FileGate(Path(folder.name)/'operation.lock'))
        manager=mock.patch.object(plugin.operations,'MANAGER',self.manager)
        manager.start()
        self.addCleanup(manager.stop)
        journal=mock.patch.dict(os.environ,{'JARVIS_WHATSAPP_OPERATION_LOG':str(Path(folder.name)/'operations.jsonl')})
        journal.start()
        self.addCleanup(journal.stop)
        self.addCleanup(lambda:self.manager.shutdown(timeout=.2))

    def operation_from_started(self,result):
        match=re.search(r'operation_id=([a-f0-9]+)',result)
        self.assertIsNotNone(match)
        operation=self.manager.get(match.group(1))
        self.assertIsNotNone(operation)
        return operation


class WhatsAppMessageValidationTests(IsolatedOperations):
    def test_invalid_parameters_never_raise_or_start_ui_work(self):
        invalid = [None, [], "contact", 1, {},
                   contact_request(mode=None), contact_request(mode="preview"),
                   contact_request(target="other"), contact_request(message=None),
                   contact_request(message=" "), contact_request(message="x" * 2001),
                   contact_request(message="text\x00tail"),
                   contact_request(contact_name=None), contact_request(contact_name=" "),
                   contact_request(contact_name="x" * 101),
                   contact_request(contact_name="Example\nContact"),
                   contact_request(contact_name="Example\tContact"),
                   contact_request(phone="PRIVATE_PHONE")]
        with mock.patch.object(plugin, "dispatch") as dispatch, \
                mock.patch.object(plugin, "dispatch_name") as named, \
                mock.patch.object(plugin.threading, "Thread") as worker:
            for parameters in invalid:
                with self.subTest(parameters=parameters):
                    result = plugin.run(parameters)
                    self.assertTrue(result.startswith("status=failed "))
                    self.assertIn("sent=false", result)
            dispatch.assert_not_called()
            named.assert_not_called()
            worker.assert_not_called()

    def test_conflicting_contact_name_is_rejected_for_self_or_phone(self):
        with mock.patch.object(plugin, "resolve_target") as resolver, \
                mock.patch.object(plugin, "dispatch") as dispatch:
            for target in ("self", "phone"):
                result = plugin.run(contact_request(target=target))
                self.assertTrue(result.startswith("status=failed "))
            resolver.assert_not_called()
            dispatch.assert_not_called()

    def test_local_resolution_failure_never_exposes_exception_details(self):
        with mock.patch.object(plugin, "resolve_target",
                               side_effect=RuntimeError("PRIVATE_PHONE PRIVATE_KEY")), \
                mock.patch.object(plugin, "dispatch") as dispatch:
            result = plugin.run({"target": "self", "message": "Hello", "mode": "draft"})
        self.assertTrue(result.startswith("status=failed "))
        self.assertIn("RuntimeError", result)
        self.assertNotIn("PRIVATE", result)
        dispatch.assert_not_called()


class WhatsAppSynchronousCompatibilityTests(IsolatedOperations):
    def test_self_target_resolves_once_locally_and_does_not_log_number(self):
        params = {"target": "self", "message": "Hello myself", "mode": "send"}
        original = dict(params)
        output = io.StringIO()
        expected = outcome.unverified("whatsapp_message", "Send invoked once.", sent="unknown")
        with mock.patch.object(plugin, "resolve_target", return_value="PRIVATE_SELF_NUMBER") as resolve, \
                mock.patch.object(plugin, "dispatch", return_value=expected) as dispatch, \
                contextlib.redirect_stdout(output):
            result = plugin.run(params, player=None)
        resolve.assert_called_once_with("self", None)
        dispatch.assert_called_once_with("PRIVATE_SELF_NUMBER", "Hello myself", send=True)
        self.assertEqual(result, expected)
        self.assertEqual(params, original)
        self.assertNotIn("PRIVATE_SELF_NUMBER", output.getvalue() + result)

    def test_phone_target_preserves_explicit_resolution_and_draft_mode(self):
        params = {"target": "phone", "phone": "EXPLICIT_PHONE",
                  "message": "வணக்கம்", "mode": "draft"}
        expected = outcome.unverified("whatsapp_message", "Draft requested.", sent=False)
        with mock.patch.object(plugin, "resolve_target", return_value="RESOLVED_PHONE") as resolve, \
                mock.patch.object(plugin, "dispatch", return_value=expected) as dispatch:
            result = plugin.run(params)
        resolve.assert_called_once_with("phone", "EXPLICIT_PHONE")
        dispatch.assert_called_once_with("RESOLVED_PHONE", "வணக்கம்", send=False)
        self.assertEqual(result, expected)

    def test_contact_and_message_are_passed_verbatim_for_both_modes(self):
        for mode in ("draft", "send"):
            with self.subTest(mode=mode):
                params = contact_request(contact_name="தமிழ் நண்பர்", message="வணக்கம் bro 😊", mode=mode)
                expected = outcome.unverified("whatsapp_message", "Observed outcome.", sent=False)
                with mock.patch.object(plugin, "dispatch_name", return_value=expected) as named, \
                        mock.patch.object(plugin, "resolve_target") as resolve, \
                        mock.patch.object(plugin, "dispatch") as dispatch:
                    result = plugin.run(params)
                named.assert_called_once_with("தமிழ் நண்பர்", "வணக்கம் bro 😊", send=mode == "send")
                resolve.assert_not_called()
                dispatch.assert_not_called()
                self.assertEqual(result, expected)

    def test_unexpected_contact_error_is_uncertain_and_never_retried(self):
        with mock.patch.object(plugin, "dispatch_name",
                               side_effect=RuntimeError("PRIVATE_TEXT")) as named:
            result = plugin.run(contact_request(mode="send"))
        named.assert_called_once()
        self.assertTrue(result.startswith("status=unverified "))
        self.assertIn("sent=unknown", result)
        self.assertNotIn("sent=false", result)
        self.assertNotIn("PRIVATE_TEXT", result)
        self.assertIn("before retrying", result)

    def test_validation_refusal_does_not_dispatch_a_phone_or_self_request(self):
        with mock.patch.object(plugin, "resolve_target",
                               side_effect=ValueError("Recipient not configured.")), \
                mock.patch.object(plugin, "dispatch") as dispatch:
            result = plugin.run({"target": "self", "message": "Hello", "mode": "send"})
        self.assertTrue(result.startswith("status=failed "))
        self.assertIn("sent=false", result)
        dispatch.assert_not_called()

    def test_player_without_voice_callback_keeps_synchronous_result(self):
        player = type("LogOnlyPlayer", (), {"write_log": lambda self, text: None})()
        with mock.patch.object(plugin, "dispatch_name", return_value="EXACT_RESULT") as named:
            result = plugin.run(contact_request(), player=player)
        self.assertEqual(result, "EXACT_RESULT")
        named.assert_called_once()


class WhatsAppWorkerReportingTests(IsolatedOperations):
    def test_gui_call_returns_before_slow_work_and_reports_from_worker(self):
        entered, release, reported = threading.Event(), threading.Event(), threading.Event()
        caller = threading.get_ident()
        calls = []
        expected = outcome.failed("whatsapp_message", "Existing draft preserved.", sent=False)

        class Player:
            def write_log(self, text):
                calls.append(("log", threading.get_ident(), text))

            def request_say(self, text):
                calls.append(("voice", threading.get_ident(), text))
                reported.set()

        def slow_dispatch(*args, **kwargs):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test worker release timeout")
            return expected

        with mock.patch.object(plugin, "dispatch_name", side_effect=slow_dispatch) as dispatch:
            try:
                result = plugin.run(contact_request(), player=Player())
                self.assertTrue(result.startswith("status=started "))
                self.assertTrue(entered.wait(1))
                self.assertFalse(reported.is_set())
                release.set()
                self.assertTrue(reported.wait(2))
            finally:
                release.set()
        dispatch.assert_called_once()
        self.assertEqual([kind for kind, _, _ in calls], ["log", "voice"])
        self.assertTrue(all(tid != caller for _, tid, _ in calls))
        self.assertTrue(all(expected in text for _, _, text in calls))
        self.assertIn("Do not retry", calls[-1][2])

    def test_worker_exception_reports_unknown_once_without_details(self):
        reported = threading.Event()
        player = mock.Mock()
        player.request_say.side_effect = lambda text: reported.set()
        with mock.patch.object(plugin, "dispatch_name",
                               side_effect=RuntimeError("PRIVATE_TEXT")) as dispatch:
            result = plugin.run(contact_request(mode="send"), player=player)
            self.assertTrue(result.startswith("status=started "))
            self.assertTrue(reported.wait(2))
        dispatch.assert_called_once()
        player.request_say.assert_called_once()
        response = player.request_say.call_args.args[0]
        self.assertIn("status=unverified", response)
        self.assertIn("sent=unknown", response)
        self.assertNotIn("PRIVATE_TEXT", response)

    def test_log_failure_does_not_prevent_voice_result(self):
        reported = threading.Event()
        player = mock.Mock()
        player.write_log.side_effect = RuntimeError("closed UI")
        player.request_say.side_effect = lambda text: reported.set()
        with mock.patch.object(plugin, "dispatch_name", return_value="FINAL_RESULT"):
            result = plugin.run(contact_request(), player=player)
            self.assertTrue(result.startswith("status=started "))
            self.assertTrue(reported.wait(2))
        player.request_say.assert_called_once()
        self.assertIn("FINAL_RESULT", player.request_say.call_args.args[0])

    def test_invalid_gui_request_does_not_create_worker(self):
        with mock.patch.object(plugin.threading, "Thread") as worker:
            result = plugin.run(contact_request(mode=None), player=mock.Mock())
        self.assertTrue(result.startswith("status=failed "))
        worker.assert_not_called()


class WhatsAppWorkerAdmissionTests(IsolatedOperations):
    def test_actual_overlapping_worker_request_is_busy_without_second_dispatch(self):
        entered,release,reported=threading.Event(),threading.Event(),threading.Event()
        player=mock.Mock()
        player.request_say.side_effect=lambda text:reported.set()
        def dispatch(*args,**kwargs):
            entered.set()
            if not release.wait(2):
                raise RuntimeError('test release timeout')
            return outcome.done('whatsapp_message',draft_prepared=True,sent=False)
        with mock.patch.object(plugin,'dispatch_name',side_effect=dispatch) as named:
            try:
                first=plugin.run(contact_request(),player=player)
                self.assertTrue(first.startswith('status=started '))
                self.assertTrue(entered.wait(1))
                second=plugin.run(contact_request(message='A different request'),player=player)
                self.assertIn('busy=true',second)
                self.assertFalse(second.startswith('status=started '))
                self.assertEqual(named.call_count,1)
                self.assertFalse(reported.is_set())
            finally:
                release.set()
                self.assertTrue(reported.wait(2))
        self.assertEqual(named.call_count,1)
        player.request_say.assert_called_once()

    def test_same_voice_turn_duplicate_has_one_worker_and_one_completion(self):
        entered,release=threading.Event(),threading.Event()
        player=mock.Mock()
        final=outcome.done('whatsapp_message',draft_prepared=True,sent=False)
        def dispatch(*args,**kwargs):
            entered.set()
            release.wait(2)
            return final
        with mock.patch.object(plugin,'dispatch_name',side_effect=dispatch) as named:
            try:
                with operations.request_context('session-A','call-1',1,delivery='tool'):
                    first=plugin.run(contact_request(),player=player)
                operation=self.operation_from_started(first)
                self.assertTrue(entered.wait(1))
                callbacks=[]
                operation.completion.add_done_callback(lambda f:callbacks.append(f.result()))
                with operations.request_context('session-A','call-2',1,delivery='tool'):
                    duplicate=plugin.run(contact_request(),player=player)
                self.assertIn('duplicate_rejected=true',duplicate)
                self.assertIn('pending=true',duplicate)
                self.assertIn(operation.operation_id,duplicate)
                self.assertFalse(duplicate.startswith('status=started '))
                self.assertEqual(named.call_count,1)
            finally:
                release.set()
            self.assertEqual(operation.completion.result(2),final)
        self.assertEqual(callbacks,[final])
        player.request_say.assert_not_called()

    def test_tool_delivery_completes_future_without_injecting_a_new_user_turn(self):
        player=mock.Mock()
        logged=threading.Event()
        player.write_log.side_effect=lambda text:logged.set()
        final=outcome.failed('whatsapp_message','Existing draft preserved.',sent=False)
        with mock.patch.object(plugin,'dispatch_name',return_value=final) as named:
            with operations.request_context('session-A','call-1',1,delivery='tool'):
                started=plugin.run(contact_request(),player=player)
            operation=self.operation_from_started(started)
            self.assertEqual(operation.completion.result(2),final)
            self.assertTrue(logged.wait(2))
        named.assert_called_once()
        player.request_say.assert_not_called()

    def test_admission_backend_failure_never_raises_or_starts_worker(self):
        with mock.patch.object(self.manager,'reserve',side_effect=RuntimeError('PRIVATE_DATA')), \
                mock.patch.object(plugin.threading,'Thread') as worker, \
                mock.patch.object(plugin,'dispatch_name') as named:
            result=plugin.run(contact_request(),player=mock.Mock())
        self.assertTrue(result.startswith('status=failed '))
        self.assertIn('sent=false',result)
        self.assertNotIn('PRIVATE_DATA',result)
        worker.assert_not_called()
        named.assert_not_called()

    def test_thread_start_failure_releases_admission_without_ui_dispatch(self):
        with mock.patch.object(plugin.threading,'Thread') as worker, \
                mock.patch.object(plugin,'dispatch_name') as named:
            worker.return_value.start.side_effect=RuntimeError('Cannot start thread')
            result=plugin.run(contact_request(),player=mock.Mock())
        self.assertIn('RuntimeError',result)
        named.assert_not_called()
        self.assertIsNone(self.manager.snapshot()['active_operation_id'])
        new=self.manager.reserve(contact_request(message='Later explicit request'))
        self.assertEqual(new.kind,'admitted')
        self.manager.finish(new.operation,'TEST_COMPLETE')


if __name__ == "__main__":
    unittest.main()
