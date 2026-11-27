import asyncio
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch
from core import whatsapp_notifications as n
from plugins import whatsapp_monitor as plugin


def toast(identifier=1, name='WhatsApp', texts=('Hari Bro','வணக்கம்'), created='time1'):
    binding=NS(template='ToastGeneric',get_text_elements=lambda:[NS(text=x) for x in texts])
    return NS(id=identifier,creation_time=created,
              app_info=NS(display_info=NS(display_name=name),app_user_model_id='app-id'),
              notification=NS(visual=NS(bindings=[binding])))

class Source:
    def __init__(self, batches): self.batches=iter(batches)
    async def open(self): pass
    async def read(self): return next(self.batches, [])

class MonitorTests(unittest.TestCase):
    def setUp(self): self.monitor=n.Monitor(interval=.01)
    def tearDown(self): self.monitor.stop(timeout=.5)
    def wait(self, condition):
        until=time.monotonic()+1
        while time.monotonic()<until:
            if condition(): return
            time.sleep(.005)
        self.fail('condition not reached')
    def test_unicode_preview(self):
        p=n.parse_toast(toast())
        self.assertEqual(p.sender,'Hari Bro'); self.assertEqual(p.message,'வணக்கம்')
        self.assertFalse(p.ambiguous)
    def test_other_apps_ignored(self):
        self.assertIsNone(n.parse_toast(toast(name='Fake WhatsApp')))
    def test_summary_ambiguous(self):
        self.assertTrue(n.parse_toast(toast(texts=('WhatsApp','3 new messages','extra'))).ambiguous)
        self.assertTrue(n.parse_toast(toast(texts=('Only one line',))).ambiguous)
    def test_empty(self): self.assertIsNone(n.parse_toast(toast(texts=(' ',))))
    def test_initial_off(self): self.assertIn('monitoring: off',self.monitor.status())
    def test_baseline_and_dedupe(self):
        a=n.parse_toast(toast()); b=n.parse_toast(toast(2))
        self.monitor._remember([a],baseline=True)
        self.assertEqual(self.monitor._remember([a,b,b]),1)
        self.assertEqual(self.monitor._remember([a,b]),0)
        self.assertEqual(self.monitor.count,1)
    def test_same_id_updated_preview(self):
        a=n.parse_toast(toast()); b=n.parse_toast(toast(texts=('Hari Bro','new')))
        self.monitor._remember([a],baseline=True)
        self.assertEqual(self.monitor._remember([b]),1)
    def test_worker_stop_and_duplicate_start(self):
        a=n.parse_toast(toast()); b=n.parse_toast(toast(2))
        self.monitor.source_factory=lambda:Source([[a],[a,b],[a,b]])
        player=Mock(); self.monitor.start(player); worker=self.monitor.thread
        self.monitor.start(player); self.assertIs(worker,self.monitor.thread)
        self.wait(lambda:self.monitor.count==1)
        self.monitor.stop(timeout=.5)
        self.assertFalse(worker.is_alive()); self.assertEqual(len(self.monitor.previews),0)
        self.assertIn('monitoring: off',self.monitor.status())
    def test_permission_denied(self):
        class Denied(Source):
            async def open(self): raise PermissionError('PRIVATE')
        self.monitor.source_factory=lambda:Denied([])
        self.monitor.start(); self.wait(lambda:self.monitor.state=='error')
        self.assertIn('PermissionError',self.monitor.status()); self.assertNotIn('PRIVATE',self.monitor.status())
    def test_local_preview_not_tool_result(self):
        self.monitor._remember([n.parse_toast(toast())]); player=Mock()
        result=self.monitor.show(player)
        self.assertNotIn('Hari Bro',result); self.assertNotIn('வணக்கம்',result)
        self.assertIn('வணக்கம்',player.show_content.call_args.args[1])
    def test_generic_voice_opt_in(self):
        self.monitor.state='running'
        self.monitor._remember([n.parse_toast(toast())]); self.assertFalse(self.monitor.take_voice_alert())
        self.monitor.set_voice(True); self.monitor._remember([n.parse_toast(toast(2))])
        self.assertTrue(self.monitor.take_voice_alert()); self.assertFalse(self.monitor.take_voice_alert())
        self.monitor._remember([n.parse_toast(toast(3))]); self.assertFalse(self.monitor.take_voice_alert())
        self.monitor.set_voice(False); self.assertFalse(self.monitor.take_voice_alert())
    def test_buffer_bound(self):
        self.monitor._remember([n.parse_toast(toast(i)) for i in range(n.MAX_PREVIEWS+1)])
        self.assertEqual(len(self.monitor.previews),n.MAX_PREVIEWS)
    def test_invalid_and_no_autoreply(self):
        with patch.object(plugin,'MONITOR',self.monitor):
            for args in (None,{}, {'status':'auto_reply'}, {'status':'send'}):
                self.assertIn('Invalid',plugin.run(args))
            self.assertIn('off',plugin.run({'status':'status'}))
    def test_stop_prevents_new_data(self):
        self.monitor.stop(); self.assertEqual(self.monitor._remember([n.parse_toast(toast())]),0)

if __name__=='__main__': unittest.main()
