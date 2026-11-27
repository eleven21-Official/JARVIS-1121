import tempfile
import time
import unittest
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from core.whatsapp_notifications import Monitor, Preview
from core.whatsapp_auto_reply import AutoReply, Cooldown, AWAY_PREVIEW
from plugins import _whatsapp_name_search as search
from plugins import whatsapp_auto_reply as plugin


def preview(n=1, sender='Example', text='Hi', ambiguous=False):
    return Preview(('app',str(n),str(n)),sender,text,ambiguous)

class AwayModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.monitor=Monitor(); self.monitor.state='running'
        self.flags=Mock(return_value=True); self.seen=[]
        self.send=Mock(side_effect=self.record)
        self.auto=AutoReply(lambda:self.monitor,self.flags,self.send,Cooldown(Path(self.tmp.name)/'ledger.db'))
        self.gate=Mock(return_value='[CONFIRMATION_PENDING] Review HUD')
    def record(self,name,cancel):
        self.seen.append(AWAY_PREVIEW.get()); return 'status=unverified send_invoked=true sent=unknown delivery_verified=false'
    def tearDown(self):
        self.auto.disable()
        if self.auto.thread: self.auto.thread.join(2)
        self.tmp.cleanup()
    def enable(self):
        self.assertIn('[CONFIRMATION_PENDING]',self.auto.request_global(self.gate))
        self.assertIn('Global Away Mode ON',self.gate.call_args.args[3]())
    def wait(self,pred):
        deadline=time.monotonic()+2
        while time.monotonic()<deadline:
            if pred(): return
            time.sleep(.005)
        self.fail('timeout')
    def test_no_prior_preview_required_but_confirmation_required(self):
        self.auto.request_global(self.gate); self.auto.offer([preview()]); self.send.assert_not_called()
        self.gate.call_args.kwargs['on_cancel'](); self.assertFalse(self.auto.global_on)
    def test_general_command_omits_contact(self):
        with patch.object(plugin,'AUTO',self.auto),patch.object(self.auto,'request_global',return_value='confirm') as go:
            self.assertEqual(plugin.run({'status':'on'}),'confirm'); go.assert_called_once_with()
    def test_multiple_contacts_future_previews_one_attempt_each(self):
        old=time.monotonic()-1; self.enable(); self.auto.offer([preview(0)],observed_at=old)
        self.auto.offer([preview(1),preview(2,'Second'),preview(3)])
        self.wait(lambda:self.auto.attempted==2); self.auto.offer([preview(4)])
        self.assertEqual([p.sender for p in self.seen],['Example','Second']); self.assertEqual(self.auto.activity['Example']['previews'],3)
    def test_ambiguous_notification_skipped(self):
        self.enable(); self.auto.offer([preview(2,ambiguous=True)]); self.send.assert_not_called(); self.assertIn('ambiguous',self.auto.activity['Example']['last'])
    def test_cooldown_kept(self):
        self.auto.ledger.claim('Example'); self.enable(); self.auto.offer([preview()]); self.wait(lambda:self.auto.skipped==1); self.send.assert_not_called(); self.assertIn('cooldown',self.auto.activity['Example']['last'])
    def test_report_stop_names_and_uncertain_delivery(self):
        self.enable(); self.auto.offer([preview(text='PRIVATE MESSAGE')]); self.wait(lambda:self.auto.attempted==1)
        player=Mock(); r=self.auto.report(player,stop=True); self.assertFalse(self.auto.global_on); self.assertIn('Example',r); self.assertIn('Delivery not verified',r); self.assertNotIn('PRIVATE MESSAGE',r); player.show_content.assert_called_once()
        self.auto.offer([preview(3,'Third')]); self.send.assert_called_once()
    def test_pre_send_failure_requires_fresh_event_and_is_not_reported_as_sent(self):
        self.send.side_effect=None; self.send.return_value='status=failed sent=false'; self.enable(); self.auto.offer([preview()]); self.wait(lambda:self.auto.attempted==1)
        self.auto.offer([preview()]); self.send.assert_called_once()
        self.auto.offer([preview(2)]); self.wait(lambda:self.auto.attempted==2); self.assertEqual(self.send.call_count,2)
        self.assertEqual(self.auto.activity['Example']['invoked'],0); self.assertIn('no verified Send',self.auto.report())
    def test_pending_enable_invalid_after_off(self):
        self.auto.request_global(self.gate); cb=self.gate.call_args.args[3]; self.auto.disable(); self.assertIn('cancelled',cb()); self.assertFalse(self.auto.global_on)
    def test_plugin_disable_cancels_global(self):
        self.enable(); self.flags.return_value=False; self.auto.offer([preview()]); self.assertFalse(self.auto.global_on); self.send.assert_not_called()
    def test_monitor_stop_cancels_global(self):
        self.enable(); self.monitor.stop(); self.auto.offer([preview()]); self.assertFalse(self.auto.global_on); self.send.assert_not_called()
    def test_stop_inflight_retains_report(self):
        def slow(name,cancel): cancel.wait(1); return 'status=failed sent=false'
        self.send.side_effect=slow; self.enable(); self.auto.offer([preview()]); self.wait(lambda:self.send.called)
        self.auto.report(stop=True); self.wait(lambda:not self.auto.active); self.assertEqual(self.auto.activity['Example']['last'],'no verified Send')
    def test_no_notification_text_returned_in_status(self):
        self.enable(); self.auto.offer([preview(text='PRIVATE')]); self.wait(lambda:self.auto.attempted==1); self.assertNotIn('PRIVATE',self.auto.status())


def node(kind,name,rect,children=()):
    return SimpleNamespace(ControlTypeName=kind,Name=name,IsOffscreen=False,GetChildren=lambda:list(children),BoundingRectangle=SimpleNamespace(left=rect[0],top=rect[1],right=rect[2],bottom=rect[3]))

class GuardTests(unittest.TestCase):
    def guard(self,records,header=True,text='Hi'):
        with patch.object(search,'_header_details',return_value=(header,[{'contact_info_exact':header}])),patch.object(search,'_edit_groups',return_value={(548,670,1303,694):[]}),patch.object(search,'_typed_nodes',return_value=records):
            return search._away_private_incoming(None,node('WindowControl','',(0,0,1366,720)),'Example',preview(text=text))
    def records(self,label='Incoming message',text='Hi',rect=(500,500,700,540)):
        n=node('GroupControl',label,rect,[node('TextControl',text,(510,510,560,530))]); return [(n,rect,label.casefold(),'GroupControl')]
    def test_explicit_private_inbound_exact(self): self.assertTrue(self.guard(self.records()))
    def test_no_private_header(self): self.assertFalse(self.guard(self.records(),False))
    def test_no_direction(self): self.assertFalse(self.guard(self.records('Unknown')))
    def test_outgoing(self): self.assertFalse(self.guard(self.records('Outgoing message')))
    def test_wrong_text(self): self.assertFalse(self.guard(self.records(text='Other')))
    def test_truncated_text(self): self.assertFalse(self.guard(self.records(text='Hi...'),text='Hi...'))
    def test_manual_guard_noop(self): self.assertTrue(search._away_private_incoming(None,None,'Example',None))
    def test_direction_conflict(self): self.assertFalse(self.guard(self.records()+self.records('Outgoing message')))

if __name__=='__main__': unittest.main()
