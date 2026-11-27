import threading
import time
import unittest
from unittest.mock import Mock, patch
from core.whatsapp_notifications import Monitor, Preview
from core.whatsapp_replies import Replies, _safe_line
from core import confirm
from plugins import whatsapp_reply


def preview(n=1, sender='Test Contact', msg='Hi', ambiguous=False):
    return Preview(('app',str(n),str(n)),sender,msg,ambiguous)


class ReplyTests(unittest.TestCase):
    def setUp(self):
        self.monitor=Monitor(); self.monitor.state='running'
        self.monitor._remember([preview()])
        self.player=Mock(); self.generator=Mock(return_value='வணக்கம்!')
        self.send=Mock(return_value='status=unverified send_invoked=true delivery_verified=false')
        self.now=100.0
        self.replies=Replies(self.monitor,self.generator,self.send,lambda:self.now)
        self.gate=Mock(return_value='[CONFIRMATION_PENDING] Review HUD')
    def suggest(self):
        return self.replies.suggest('Test Contact','tamil',self.player)
    def request(self):
        return self.replies.request_send('Test Contact',self.player,self.gate)
    def approved(self): return self.gate.call_args.args[3]()
    def test_no_background_generation_or_send(self):
        self.monitor._remember([preview(2)])
        self.generator.assert_not_called(); self.send.assert_not_called()
    def test_unicode_preview_and_no_leak(self):
        result=self.suggest(); self.assertNotIn('வணக்கம்',result)
        self.assertNotIn('Test Contact',result)
        self.assertIn('வணக்கம்!',self.player.show_content.call_args.args[1])
        self.generator.assert_called_once_with(['Hi'],'tamil'); self.send.assert_not_called()
    def test_latest_same_sender_context_only(self):
        self.monitor._remember([preview(2,'Other','secret'),preview(3,msg='How are you?'),preview(4,msg='Free?')])
        self.suggest(); self.generator.assert_called_once_with(['Hi','How are you?','Free?'],'tamil')
    def test_latest_without_contact(self):
        self.monitor._remember([preview(2,'Other','Hello')]); self.replies.suggest(None,'match',self.player)
        self.assertEqual(self.replies.candidate.contact,'Other')
    def test_ambiguous_latest_blocked(self):
        self.monitor._remember([preview(2,ambiguous=True)]); self.suggest(); self.generator.assert_not_called()
    def test_off_blocked(self):
        self.monitor.stop(); self.suggest(); self.generator.assert_not_called()
    def test_invalid_contact_and_language(self):
        self.replies.suggest('A\nB','match',self.player); self.replies.suggest(None,'unknown',self.player)
        self.generator.assert_not_called()
    def test_no_ui_blocked(self):
        self.replies.suggest(None,'match',None); self.generator.assert_not_called()
    def test_invalid_output_blocks_send(self):
        for bad in ['', 'x'*141, '<b>foo</b>', 'https://example.com', 'Hi\nthere', '\u202eHi', None]:
            self.generator.return_value=bad; self.suggest(); self.assertIsNone(self.replies.candidate)
        self.send.assert_not_called()
    def test_provider_error_safe(self):
        self.generator.side_effect=RuntimeError('PRIVATE')
        self.assertNotIn('PRIVATE',self.suggest()); self.send.assert_not_called()
    def test_stale_during_generation(self):
        def gen(*args): self.monitor._remember([preview(2)]); return 'Hi'
        self.replies.generate=gen; self.suggest(); self.assertIsNone(self.replies.candidate)
    def test_requires_exact_contact(self):
        self.suggest(); self.replies.request_send('Other',self.player,self.gate); self.gate.assert_not_called()
    def test_confirmation_not_send(self):
        self.suggest(); self.request(); self.send.assert_not_called()
        detail=self.gate.call_args.args[2]; self.assertIn('Test Contact',detail); self.assertIn('வணக்கம்!',detail)
        self.assertTrue(self.gate.call_args.kwargs['exclusive'])
    def test_confirm_once(self):
        self.suggest(); self.request(); self.approved(); self.approved()
        self.send.assert_called_once_with('Test Contact','வணக்கம்!')
    def test_cancel(self):
        self.suggest(); self.request(); self.gate.call_args.kwargs['on_cancel'](); self.approved(); self.send.assert_not_called()
    def test_expire(self):
        self.suggest(); self.request(); self.now+=91; self.approved(); self.send.assert_not_called()
    def test_new_message_before_approval(self):
        self.suggest(); self.request(); self.monitor._remember([preview(2)]); self.approved(); self.send.assert_not_called()
    def test_stop_before_approval(self):
        self.suggest(); self.request(); self.monitor.stop(); self.approved(); self.send.assert_not_called()
    def test_clear_before_approval(self):
        self.suggest(); self.request(); self.replies.clear(); self.approved(); self.send.assert_not_called()
    def test_repeated_request(self):
        self.suggest(); self.request(); self.request(); self.gate.assert_called_once()
    def test_gate_busy(self):
        self.suggest(); self.gate.return_value='busy'; self.request(); self.assertFalse(self.replies.approving); self.send.assert_not_called()
    def test_invalid_plugin_extra_send_parameters(self):
        with patch('core.whatsapp_replies.REPLIES',self.replies):
            result=whatsapp_reply.run({'status':'request_send','contact_name':'Test Contact','confirmed':True},self.player)
        self.assertIn('disabled',result)
        self.send.assert_not_called()
    def test_tamil_combining_and_emoji(self):
        self.assertTrue(_safe_line('நன்றி 👨\u200d💻',140))


class GateTests(unittest.TestCase):
    def setUp(self):
        self.patch=patch.multiple(confirm,_pending=None,_show_cb=Mock(),_hide_cb=Mock(),_log_cb=Mock())
        self.patch.start(); self.addCleanup(self.patch.stop)
    def test_exclusive_not_overwritten(self):
        yes=Mock(); other=Mock(); confirm.request('reply','reply','exact',yes,exclusive=True)
        self.assertNotIn('[CONFIRMATION_PENDING]',confirm.request('other','other','x',other))
        confirm.resolve(True)
        until=time.monotonic()+1
        while not yes.called and time.monotonic()<until: time.sleep(.005)
        yes.assert_called_once(); other.assert_not_called()
    def test_exclusive_does_not_replace_existing(self):
        yes=Mock(); confirm.request('other','other','x',yes)
        self.assertNotIn('[CONFIRMATION_PENDING]',confirm.request('reply','reply','x',Mock(),exclusive=True))
        confirm.resolve(False); yes.assert_not_called()
    def test_expired_or_cancel_callback(self):
        cancel=Mock(); yes=Mock(); confirm.request('reply','reply','x',yes,exclusive=True,on_cancel=cancel)
        confirm._pending.at-=100; confirm.resolve(True); cancel.assert_called_once(); yes.assert_not_called()
    def test_ordinary_confirmation_remains_compatible(self):
        yes=Mock(); confirm.request('other','other','x',yes); confirm.resolve(True)
        until=time.monotonic()+1
        while not yes.called and time.monotonic()<until: time.sleep(.005)
        yes.assert_called_once()

if __name__=='__main__': unittest.main()
