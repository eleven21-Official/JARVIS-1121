"""Mock regressions for a wrapping composer. No real keyboard/WhatsApp calls."""
from contextlib import ExitStack
from types import SimpleNamespace as NS
import unittest
from unittest import mock
from plugins import _whatsapp_name_search as s

OLD=(548,670,1303,694)
NEW=(548,646,1303,694)

def bounds(r):
    return NS(left=r[0],top=r[1],right=r[2],bottom=r[3])

def control(r,identity,kind='EditControl',name=''):
    return NS(BoundingRectangle=bounds(r),GetRuntimeId=lambda:identity,ControlTypeName=kind,IsOffscreen=False,IsEnabled=True,Name=name)

class ResizeTests(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack(); self.addCleanup(self.stack.close)
        self.edit=control(OLD,(42,1)); self.header=control((500,20,1100,80),(42,2),'ButtonControl','Contact info Example')
        self.win=NS(BoundingRectangle=bounds((0,0,1366,720)))
        self.ui=NS(GetFocusedControl=lambda:self.edit); self.gui=NS(GetForegroundWindow=lambda:17)
        self.focus=self.stack.enter_context(mock.patch.object(s,'_focus_matches',wraps=s._focus_matches))
        self.guard_check=self.stack.enter_context(mock.patch.object(s,'_composer_guard',return_value=True))
        self.discovery=self.stack.enter_context(mock.patch.object(s,'_edit_groups',return_value={NEW:[self.edit]}))
        self.stack.enter_context(mock.patch.object(s,'_typed_nodes',return_value=[(self.header,(500,20,1100,80),'contact info example','ButtonControl')]))
        self.guard=s._make_input_guard(self.ui,self.gui,self.win,'Example',{OLD:[self.edit]})
        self.assertIsNotNone(self.guard)
    def resize(self): self.edit.BoundingRectangle=bounds(NEW)
    def test_same_identity_wrap_is_accepted_and_no_rescan_next_key(self):
        self.resize(); self.assertTrue(self.guard()); self.assertTrue(self.guard()); self.discovery.assert_called_once()
        self.assertEqual(self.focus.call_args.args[1],NEW)
    def test_recreated_editor_is_rejected(self):
        self.resize(); self.discovery.return_value={NEW:[control(NEW,(42,9))]}; self.assertFalse(self.guard())
    def test_ambiguous_edit_rejected(self):
        self.resize(); self.discovery.return_value={NEW:[self.edit],OLD:[control(OLD,(42,9))]}; self.assertFalse(self.guard())
    def test_lost_focus_rejected_even_after_wrap(self):
        self.resize(); self.ui.GetFocusedControl=lambda:control(NEW,(42,9)); self.assertFalse(self.guard())
    def test_changed_recipient_rejected_before_resize_discovery(self):
        self.resize(); self.header.Name='Contact info Other'; self.assertFalse(self.guard()); self.discovery.assert_not_called()
    def test_changed_window_rejected(self):
        self.resize(); self.win.BoundingRectangle=bounds((0,0,1200,700)); self.assertFalse(self.guard())
    def test_failed_resize_verification_rejected(self):
        self.resize(); self.guard_check.return_value=False; self.assertFalse(self.guard())
    def test_unchanged_geometry_does_not_discover_again(self):
        for _ in range(10): self.assertTrue(self.guard())
        self.discovery.assert_not_called()
    def test_hosted_focus_still_required_at_new_bounds(self):
        self.resize(); self.ui.GetFocusedControl=lambda:control((0,0,1366,720),(42,8),'PaneControl')
        with mock.patch('plugins._whatsapp_focus.hosted_edit_has_focus',return_value=True) as hosted:
            self.assertTrue(self.guard()); self.assertEqual(hosted.call_args.args[3],NEW)
            hosted.return_value=False; self.assertFalse(self.guard())

if __name__=='__main__': unittest.main()
