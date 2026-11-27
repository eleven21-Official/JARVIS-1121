import ast
import asyncio
import contextlib
import io
from pathlib import Path
from types import SimpleNamespace as NS
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch
from core.whatsapp_notifications import Monitor

ROOT = Path(__file__).resolve().parents[1]
TREE = ast.parse((ROOT/'main.py').read_text(encoding='utf-8'))
CLS = next(n for n in TREE.body if isinstance(n, ast.ClassDef) and n.name == 'JarvisLive')
NAMES = {'_whatsapp_notification_idle_reason', '_run_whatsapp_notification_voice',
         '_receive_audio', '_run_system_monitor'}
OPS = NS(MANAGER=NS(snapshot=lambda: {'active_operation_id': None}))
MON = Monitor()
ENV = {'time': time, 'asyncio': asyncio, '_wa_operations': OPS, '_wa_notifications': MON}
ENV.update({'_wa_perf': NS(enabled=lambda: False),
    '_wa_perf_note_voice_activity': Mock(), '_wa_perf_received_audio': Mock(),
    '_wa_perf_note_transcript': Mock(), '_wa_perf_begin_tool': Mock(return_value=None),
    '_clean_transcript': lambda text: text.strip(), '_is_repeat_chunk': lambda *_: False,
    '_REPEAT_MIN': 8, 'types': NS(FunctionResponse=lambda **kwargs: NS(**kwargs)),
    'traceback': __import__('traceback')})
exec(compile(ast.Module(body=[n for n in CLS.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in NAMES], type_ignores=[]), str(ROOT/'main.py'), 'exec'), ENV)

class VoiceFixTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        MON.state='running'; MON.voice=True; MON.pending=1; MON.last_voice=0
        self.owner=NS(_routine_ready=lambda:True, _tail_active=lambda:False,
            _interrupted=False, audio_in_queue=asyncio.Queue(), _phone_active=False,
            _vision_busy=False, _ptt_held=False, _wa_user_turn_open=False,
            _wa_local_alert_active=False,
            _wa_notification_turn_pending=False, _rx_deadline=None,
            _last_user_speech=time.monotonic()-30, _whatsapp_bridge=None,
            _turn_done_event=asyncio.Event(), session=NS(send_client_content=AsyncMock()))
        self.owner._whatsapp_notification_idle_reason=lambda: ENV['_whatsapp_notification_idle_reason'](self.owner)
    def test_cleared_playback_event_does_not_block(self):
        self.assertFalse(self.owner._turn_done_event.is_set())
        self.assertEqual(self.owner._whatsapp_notification_idle_reason(), '')
    def test_active_turn_blocks_even_when_playback_done(self):
        self.owner._turn_done_event.set(); self.owner._wa_notification_turn_pending=True
        self.assertEqual(self.owner._whatsapp_notification_idle_reason(), 'conversation turn active')
    def test_queued_audio_blocks(self):
        self.owner.audio_in_queue.put_nowait(b'pcm')
        self.assertEqual(self.owner._whatsapp_notification_idle_reason(), 'audio queued')
    def test_recent_speech_blocks(self):
        self.owner._last_user_speech=time.monotonic()
        self.assertEqual(self.owner._whatsapp_notification_idle_reason(), 'recent user speech')
    def test_bridge_pending_blocks(self):
        self.owner._whatsapp_bridge=NS(pending=True)
        self.assertEqual(self.owner._whatsapp_notification_idle_reason(), 'WhatsApp result pending')
    def test_opt_out(self):
        MON.set_voice(False)
        self.assertFalse(MON.has_voice_pending()); self.assertFalse(MON.take_voice_alert())
    async def test_pending_alert_submits_once_after_idle(self):
        self.owner._wa_notification_turn_pending=True
        calls=0
        async def tick(_):
            nonlocal calls
            calls+=1
            if calls==2: self.owner._wa_notification_turn_pending=False
            if calls==4: raise asyncio.CancelledError
        with patch.object(asyncio,'sleep',side_effect=tick):
            with self.assertRaises(asyncio.CancelledError):
                await ENV['_run_whatsapp_notification_voice'](self.owner)
        send=self.owner.session.send_client_content
        send.assert_awaited_once()
        self.assertIn('You have a new WhatsApp notification.', str(send.call_args.kwargs))
        self.assertFalse(MON.has_voice_pending())
    async def test_disabled_never_submits(self):
        MON.set_voice(False)
        with patch.object(asyncio,'sleep',side_effect=[None, asyncio.CancelledError()]):
            with self.assertRaises(asyncio.CancelledError):
                await ENV['_run_whatsapp_notification_voice'](self.owner)
        self.owner.session.send_client_content.assert_not_awaited()

    async def test_alert_flag_is_set_before_submission(self):
        observed = []
        async def submit(**kwargs):
            observed.append(self.owner._wa_local_alert_active)
        self.owner.session.send_client_content.side_effect = submit
        with patch.object(asyncio, 'sleep', side_effect=[None, asyncio.CancelledError()]):
            with self.assertRaises(asyncio.CancelledError):
                await ENV['_run_whatsapp_notification_voice'](self.owner)
        self.assertEqual(observed, [True])
        self.assertTrue(self.owner._wa_local_alert_active)

    async def test_submission_failure_clears_alert_flag_without_retry(self):
        self.owner.session.send_client_content.side_effect = RuntimeError('submission failed')
        with patch.object(asyncio, 'sleep', side_effect=[None, asyncio.CancelledError()]):
            with self.assertRaises(asyncio.CancelledError):
                await ENV['_run_whatsapp_notification_voice'](self.owner)
        self.assertFalse(self.owner._wa_local_alert_active)
        self.owner.session.send_client_content.assert_awaited_once()

    def test_only_notification_voice_sets_alert_flag_true(self):
        setters = []
        for method in CLS.body:
            if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for assignment in ast.walk(method):
                if not isinstance(assignment, ast.Assign):
                    continue
                if isinstance(assignment.value, ast.Constant) and assignment.value.value is True:
                    if any(isinstance(target, ast.Attribute) and target.attr == '_wa_local_alert_active'
                           for target in assignment.targets):
                        setters.append(method.name)
        self.assertEqual(setters, ['_run_whatsapp_notification_voice'])


class EndOfFrames(Exception):
    pass


class LocalAlertToolPolicyTests(unittest.IsolatedAsyncioTestCase):
    def frame(self, **kwargs):
        fields = dict(data=None, server_content=None, tool_call=None)
        fields.update(kwargs)
        return NS(**fields)

    def content(self, **kwargs):
        fields = dict(output_transcription=None, input_transcription=None, turn_complete=False)
        fields.update(kwargs)
        return NS(**fields)

    def calls(self):
        return NS(function_calls=[NS(id=str(i), name=name) for i, name in
                  enumerate(('open_browser', 'get_weather', 'whatsapp_message'))])

    async def receive(self, frames, interrupted=False):
        class Session:
            send_tool_response = AsyncMock()
            async def receive(self):
                for frame in frames:
                    yield frame
                raise EndOfFrames()
        owner = NS(session=Session(), _clear_stall=Mock(), _interrupted=interrupted,
            _turn_done_event=asyncio.Event(), audio_in_queue=asyncio.Queue(),
            _wa_local_alert_active=True, _wa_user_turn_open=False, _wa_user_turn=0,
            _whatsapp_bridge=NS(submit=Mock(), cancel=Mock()),
            _execute_tool=AsyncMock(return_value='normal result'), _flush_pending_vision=AsyncMock(),
            _visemes=NS(feed_text=Mock(), reset=Mock()), _last_out_logged='',
            _dashboard=None, _session_log=[], _vision_close_pending=False,
            _asst_name='JARVIS', ui=NS(write_log=Mock()))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(EndOfFrames):
                await ENV['_receive_audio'](owner)
        return owner

    async def test_local_alert_blocks_all_tools_before_bridge_or_dispatch(self):
        owner = await self.receive([self.frame(tool_call=self.calls())])
        owner._execute_tool.assert_not_awaited()
        owner._whatsapp_bridge.submit.assert_not_called()
        owner.session.send_tool_response.assert_awaited_once()
        results = owner.session.send_tool_response.call_args.kwargs['function_responses']
        self.assertEqual(len(results), 3)
        self.assertTrue(all('Blocked' in result.response['result'] for result in results))

    async def test_genuine_input_transcription_allows_next_user_tools(self):
        owner = await self.receive([
            self.frame(server_content=self.content(input_transcription=NS(text='Open my browser', finished=True))),
            self.frame(tool_call=self.calls())])
        self.assertFalse(owner._wa_local_alert_active)
        self.assertEqual(owner._execute_tool.await_count, 2)
        owner._whatsapp_bridge.submit.assert_called_once()

    async def test_empty_input_transcription_does_not_unlock_alert_tools(self):
        owner = await self.receive([
            self.frame(server_content=self.content(input_transcription=NS(text='  ', finished=True))),
            self.frame(tool_call=self.calls())])
        self.assertTrue(owner._wa_local_alert_active)
        owner._execute_tool.assert_not_awaited()
        owner._whatsapp_bridge.submit.assert_not_called()

    async def test_turn_completion_clears_alert_flag(self):
        owner = await self.receive([self.frame(server_content=self.content(turn_complete=True))])
        self.assertFalse(owner._wa_local_alert_active)

    async def test_interrupted_turn_completion_also_clears_alert_flag(self):
        owner = await self.receive([self.frame(server_content=self.content(turn_complete=True))], interrupted=True)
        self.assertFalse(owner._wa_local_alert_active)

if __name__=='__main__': unittest.main()
