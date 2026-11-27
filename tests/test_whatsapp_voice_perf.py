"""Client timing hooks against actual main.py source, without starting JARVIS."""
import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from core import whatsapp_perf as perf


ROOT = Path(__file__).resolve().parents[1]


def main_hooks():
    """Avoid main.py's device/Qt imports while testing its real hook bodies."""
    tree = ast.parse((ROOT / 'main.py').read_text(encoding='utf-8'))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
             and node.name.startswith('_wa_perf_')]
    jarvis = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'JarvisLive')
    nodes += [node for node in jarvis.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
              and node.name in ('plugin_say', '_receive_audio')]
    namespace = {'_wa_perf': perf, 'time': time, 'asyncio': asyncio,
                 '_clean_transcript': lambda value: value,
                 'traceback': __import__('traceback')}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), 'main.py', 'exec'), namespace)
    return namespace


class VoicePerfTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'timing.jsonl'
        patch = mock.patch.dict(os.environ, {'JARVIS_WHATSAPP_PERF_LOG': str(self.path)})
        patch.start()
        self.addCleanup(patch.stop)
        self.hooks = main_hooks()

    def records(self):
        return [json.loads(line) for line in self.path.read_text().splitlines()]

    def test_disabled_measurement_does_not_create_metadata_or_files(self):
        owner = SimpleNamespace()
        with mock.patch.dict(os.environ, {'JARVIS_WHATSAPP_PERF_LOG': ''}):
            self.hooks['_wa_perf_note_transcript'](owner, True)
            self.hooks['_wa_perf_note_voice_activity'](owner, SimpleNamespace())
            self.assertIsNone(self.hooks['_wa_perf_begin_tool'](owner, 'whatsapp_message'))
        self.assertEqual(vars(owner), {})
        self.assertFalse(self.path.exists())

    def test_transcript_receipt_window_is_distinct_from_model_invocation(self):
        owner = SimpleNamespace()
        self.hooks['time'] = SimpleNamespace(perf_counter=mock.Mock(side_effect=[10., 10.4, 10.7]))
        self.hooks['_wa_perf_note_transcript'](owner)
        self.hooks['_wa_perf_note_transcript'](owner, True)
        trace = self.hooks['_wa_perf_begin_tool'](owner, 'whatsapp_message')
        rows = {record['stage']: record for record in trace.records}
        self.assertAlmostEqual(rows['voice_transcript_receipt_window']['duration_ms'], 400.)
        self.assertAlmostEqual(rows['gemini_last_transcript_to_tool']['duration_ms'], 300.)
        self.assertNotIn('gemini_server_activity_end_to_tool', rows)
        self.assertIsNone(owner._wa_perf_transcript_first)

    def test_optional_server_vad_uses_only_received_start_and_end_signals(self):
        owner = SimpleNamespace()
        self.hooks['time'] = SimpleNamespace(perf_counter=mock.Mock(side_effect=[20., 20.8, 21.]))
        self.hooks['_wa_perf_note_voice_activity'](owner, SimpleNamespace(
            voice_activity=SimpleNamespace(voice_activity_type='ACTIVITY_START')))
        self.hooks['_wa_perf_note_voice_activity'](owner, SimpleNamespace(
            voice_activity=SimpleNamespace(voice_activity_type='ACTIVITY_END')))
        trace = self.hooks['_wa_perf_begin_tool'](owner, 'whatsapp_message')
        rows = {record['stage']: record for record in trace.records}
        self.assertAlmostEqual(rows['voice_server_activity_receipt_window']['duration_ms'], 800.)
        self.assertAlmostEqual(rows['gemini_server_activity_end_to_tool']['duration_ms'], 200.)
        owner = SimpleNamespace(_wa_perf_voice_end_received=20.)
        self.hooks['time'] = SimpleNamespace(perf_counter=lambda: 21.)
        trace = self.hooks['_wa_perf_begin_tool'](owner, 'whatsapp_message')
        self.assertNotIn('gemini_server_activity_end_to_tool', {r['stage'] for r in trace.records})

    def test_new_utterance_does_not_include_previous_transcript_stream(self):
        owner = SimpleNamespace(_wa_perf_transcript_first=1., _wa_perf_transcript_last=2.,
                                _wa_perf_transcript_closed=True)
        self.hooks['time'] = SimpleNamespace(perf_counter=mock.Mock(side_effect=[20., 21.]))
        self.hooks['_wa_perf_note_transcript'](owner)
        trace = self.hooks['_wa_perf_begin_tool'](owner, 'whatsapp_message')
        window = next(r for r in trace.records if r['stage'] == 'voice_transcript_receipt_window')
        self.assertEqual(window['duration_ms'], 0.)

    def test_executor_queue_and_worker_context_are_measured_separately(self):
        trace = perf.Trace('test_voice')
        occupied, release = threading.Event(), threading.Event()
        caller_thread = threading.get_ident()
        def blocking_work():
            occupied.set()
            release.wait(2)
        def plugin():
            self.assertIs(perf.current(), trace)
            self.assertNotEqual(threading.get_ident(), caller_thread)
            return 'PRIVATE_PLUGIN_RESULT'
        with ThreadPoolExecutor(max_workers=1) as pool:
            occupied_future = pool.submit(blocking_work)
            self.assertTrue(occupied.wait(1))
            queued_at = time.perf_counter()
            future = pool.submit(self.hooks['_wa_perf_run_plugin'], trace, queued_at, plugin)
            time.sleep(.025)
            release.set()
            occupied_future.result(1)
            self.assertEqual(future.result(1), 'PRIVATE_PLUGIN_RESULT')
        queued = next(r for r in trace.records if r['stage'] == 'plugin_executor_started')
        self.assertGreaterEqual(queued['queue_ms'], 20.)
        self.assertIn('plugin_initial_run', {r['stage'] for r in trace.records})
        self.assertNotIn('PRIVATE_PLUGIN_RESULT', self.path.read_text())
        self.assertIsNone(perf.current())

    def test_report_pending_metadata_is_bounded_and_can_remove_failed_send(self):
        owner = SimpleNamespace()
        trace = perf.Trace('test_voice')
        for _ in range(12):
            self.hooks['_wa_perf_expect_audio'](owner, trace, 'next_audio', time.perf_counter())
        self.assertEqual(len(owner._wa_perf_pending_audio), 8)
        self.hooks['_wa_perf_forget_audio'](owner, trace, 'next_audio')
        self.assertEqual(owner._wa_perf_pending_audio, [])

    def test_plugin_say_queue_network_and_next_audio_have_no_content(self):
        async def run():
            sent = asyncio.Event()
            class Session:
                async def send_client_content(self, **kwargs):
                    self.payload = kwargs
                    sent.set()
            session = Session()
            owner = SimpleNamespace(_loop=asyncio.get_running_loop(), session=session)
            trace = perf.Trace('test_voice')
            with trace.activate():
                self.hooks['plugin_say'](owner, 'PRIVATE_REQUEST_AND_CONTACT')
            await asyncio.wait_for(sent.wait(), 1)
            await asyncio.sleep(0)
            self.assertIn('PRIVATE_REQUEST_AND_CONTACT', str(session.payload))
            self.hooks['_wa_perf_received_audio'](owner)
            return trace
        trace = asyncio.run(run())
        stages = {r['stage'] for r in trace.records}
        self.assertTrue({'background_report_requested', 'background_report_scheduled',
                         'background_report_sent', 'background_report_next_audio_received'} <= stages)
        self.assertNotIn('PRIVATE_REQUEST_AND_CONTACT', self.path.read_text())

    def test_receive_loop_correlates_whatsapp_tool_without_logging_transcripts(self):
        class Finished(Exception):
            pass
        async def run():
            def response(**kwargs):
                defaults = dict(data=None, server_content=None, tool_call=None)
                defaults.update(kwargs)
                return SimpleNamespace(**defaults)
            class Session:
                async def receive(self):
                    yield response(server_content=SimpleNamespace(
                        output_transcription=None, input_transcription=SimpleNamespace(
                            text='PRIVATE_TRANSCRIPT_AND_CONTACT', finished=True), turn_complete=False))
                    yield response(tool_call=SimpleNamespace(function_calls=[SimpleNamespace(name='whatsapp_message')]))
                    yield response(data=b'private_audio_bytes')
                    raise Finished()
                async def send_tool_response(self, **kwargs):
                    self.sent = kwargs
            session = Session()
            traces = []
            async def execute(fc):
                trace = perf.current()
                self.assertIsNotNone(trace)
                traces.append(trace)
                return 'PRIVATE_TOOL_RESULT'
            async def flush():
                return False
            owner = SimpleNamespace(session=session, _clear_stall=lambda: None,
                                    _interrupted=False, _turn_done_event=None,
                                    audio_in_queue=asyncio.Queue(), _execute_tool=execute,
                                    _flush_pending_vision=flush)
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(Finished):
                    await self.hooks['_receive_audio'](owner)
            self.assertEqual(session.sent['function_responses'], ['PRIVATE_TOOL_RESULT'])
            self.assertEqual(owner.audio_in_queue.get_nowait(), b'private_audio_bytes')
            return traces[0]
        trace = asyncio.run(run())
        stages = {r['stage'] for r in trace.records}
        self.assertTrue({'gemini_tool_call_received', 'voice_transcript_receipt_window',
                         'gemini_tool_execution', 'tool_result_sent', 'tool_result_next_audio_received'} <= stages)
        text = self.path.read_text()
        self.assertNotIn('PRIVATE_TRANSCRIPT_AND_CONTACT', text)
        self.assertNotIn('PRIVATE_TOOL_RESULT', text)
        self.assertNotIn('private_audio_bytes', text)

    def test_receive_loop_routes_live_whatsapp_and_cancellation_without_terminal_started(self):
        class Finished(Exception):
            pass
        async def run():
            bridge=SimpleNamespace(submit=mock.Mock(),cancel=mock.Mock())
            call=SimpleNamespace(id='opaque-call',name='whatsapp_message')
            def frame(**kwargs):
                base=dict(data=None,server_content=None,tool_call=None)
                base.update(kwargs)
                return SimpleNamespace(**base)
            class Session:
                send_tool_response=mock.AsyncMock()
                async def receive(self):
                    yield frame(server_content=SimpleNamespace(output_transcription=None,
                        input_transcription=SimpleNamespace(text='PRIVATE_TRANSCRIPT',finished=True),turn_complete=False))
                    yield frame(tool_call=SimpleNamespace(function_calls=[call]))
                    yield frame(tool_call_cancellation=SimpleNamespace(ids=['opaque-call']))
                    raise Finished()
            execute=mock.AsyncMock()
            owner=SimpleNamespace(session=Session(),_clear_stall=lambda:None,
                _whatsapp_bridge=bridge,_execute_tool=execute,
                _flush_pending_vision=mock.AsyncMock(),_interrupted=False)
            with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(Finished):
                    await self.hooks['_receive_audio'](owner)
            bridge.submit.assert_called_once()
            self.assertIs(bridge.submit.call_args.args[0],call)
            self.assertEqual(bridge.submit.call_args.kwargs['user_turn'],1)
            bridge.cancel.assert_called_once_with(['opaque-call'])
            execute.assert_not_awaited()
            owner.session.send_tool_response.assert_not_awaited()
        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
