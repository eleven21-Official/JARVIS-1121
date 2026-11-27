"""No actual keyboard or Windows calls; exercise batch boundary decisions."""
import unittest
from unittest import mock
from contextlib import ExitStack
from types import SimpleNamespace as NS
from plugins import _whatsapp_name_search as s

class LongInputTests(unittest.TestCase):
    def setUp(self):
        st=ExitStack(); self.addCleanup(st.close)
        self.rect=(548,670,1303,694); self.newrect=(548,657,1303,702)
        self.edit=NS(GetRuntimeId=lambda:(42,1)); self.fresh=NS(GetRuntimeId=lambda:(42,1))
        self.groups={self.rect:[self.edit]}; self.win=NS(BoundingRectangle=NS(left=0,top=0,right=1366,bottom=720))
        self.gui=NS(GetForegroundWindow=mock.Mock(return_value=17)); self.ui=NS()
        self.text=("Hi! I'm JARVIS, AK's personal AI assistant. AK is currently unavailable. "
                   "I'll make sure to notify him about your message as soon as he's available. "
                   "Thank you for your patience and understanding!")
        self.draft=''; self.submitted=[]
        self.header=st.enter_context(mock.patch.object(s,'_header',return_value=True))
        self.discovery=st.enter_context(mock.patch.object(s,'_edit_groups',return_value={self.newrect:[self.fresh]}))
        self.exact=st.enter_context(mock.patch.object(s,'_role_exact',side_effect=lambda u,w,r,t:self.draft==t))
        self.guard=mock.Mock(return_value=True)
        self.make=st.enter_context(mock.patch.object(s,'_make_input_guard',return_value=self.guard))
        self.initial=mock.Mock(return_value=True)
        self.send=st.enter_context(mock.patch.object(s,'_unicode_input',side_effect=self.fake_send))
        st.enter_context(mock.patch.object(s,'_poll',side_effect=lambda fn,seconds:fn()))
        st.enter_context(mock.patch.object(s.time,'sleep'))
    def fake_send(self,text,guard):
        if not guard(): return 'Focus refused'
        self.submitted.append(text); self.draft+=text
        return None
    def run_input(self):
        return s._long_ascii_input(self.ui,self.gui,self.win,'Example',self.text,self.groups,self.initial)
    def test_complete_194_chars_across_wrap(self):
        self.assertIsNone(self.run_input()); self.assertEqual(self.draft,self.text)
        self.assertEqual(list(map(len,self.submitted)),[64,64,64,2]); self.assertEqual(self.make.call_count,3)
    def test_transient_focus_readonly_recovery(self):
        self.make.side_effect=[None,self.guard,self.guard,self.guard]
        self.assertIsNone(self.run_input()); self.assertEqual(len(self.submitted),4); self.assertEqual(self.make.call_count,4)
    def test_persistent_focus_failure_stops(self):
        self.make.return_value=None; self.assertIsNotNone(self.run_input()); self.assertEqual(self.draft,self.text[:64]); self.assertEqual(self.make.call_count,3)
    def test_replaced_editor_refuses(self):
        self.discovery.return_value={self.newrect:[NS(GetRuntimeId=lambda:(42,2))]}
        self.assertIsNotNone(self.run_input()); self.assertEqual(len(self.submitted),1)
    def test_ambiguous_composer_refuses(self):
        self.discovery.return_value={self.newrect:[self.fresh],self.rect:[self.edit]}
        self.assertIsNotNone(self.run_input()); self.assertEqual(len(self.submitted),1)
    def test_existing_draft_preserved(self):
        self.draft='user draft'; self.assertIsNotNone(self.run_input()); self.assertEqual(self.draft,'user draft'); self.assertFalse(self.submitted)
    def test_wrong_prefix_stops_without_replay(self):
        def partial(text,guard):
            self.assertTrue(guard()); self.draft+=text[:-1]; return None
        self.send.side_effect=partial; self.assertIsNotNone(self.run_input()); self.assertEqual(self.send.call_count,1)
    def test_rejected_batch_no_retry(self):
        self.send.side_effect=lambda t,g:'partial OS input'
        self.assertEqual(self.run_input(),'partial OS input'); self.assertEqual(self.send.call_count,1)
    def test_recipient_change_refuses(self):
        self.header.return_value=False; self.assertIsNotNone(self.run_input()); self.assertEqual(len(self.submitted),1)
    def test_foreground_switch_refuses(self):
        def switch(t,g):
            result=self.fake_send(t,g); self.gui.GetForegroundWindow.return_value=99; return result
        self.send.side_effect=switch; self.assertIsNotNone(self.run_input()); self.assertEqual(len(self.submitted),1)
    def test_initial_focus_failure_no_input(self):
        self.initial.return_value=False; self.assertIsNotNone(self.run_input()); self.assertFalse(self.submitted)
    def test_cancellation_stops_before_input(self):
        with mock.patch.object(s.operations,'check_cancelled',side_effect=s.operations.OperationCancelled):
            with self.assertRaises(s.operations.OperationCancelled): self.run_input()
        self.send.assert_not_called()
if __name__=='__main__': unittest.main()
