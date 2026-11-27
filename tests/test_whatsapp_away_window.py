"""Native-window fault injection; these tests do not operate WhatsApp."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from plugins import _whatsapp_name_search as search


class NativeWindows:
    def __init__(self):
        self.foreground=20
        self.valid={10,20}
        self.minimized=set()
        self.calls=[]
        self.refuse_focus=False

    def GetForegroundWindow(self): return self.foreground
    def IsWindow(self,hwnd): return hwnd in self.valid
    def IsWindowVisible(self,hwnd): return hwnd in self.valid
    def IsIconic(self,hwnd): return hwnd in self.minimized
    def EnumWindows(self,callback,unused):
        for hwnd in sorted(self.valid): callback(hwnd,unused)
    def SetForegroundWindow(self,hwnd):
        self.calls.append(('foreground',hwnd))
        if not self.refuse_focus: self.foreground=hwnd
    def ShowWindow(self,hwnd,command):
        self.calls.append(('show',hwnd,command))
        self.minimized.add(hwnd)


class AwayWindowTests(unittest.TestCase):
    def setUp(self):
        self.gui=NativeWindows()
        self.state={'foreground':10,'foreground_pid':100,
                    'foreground_host_pid':0,'windows':{20:(200,False)}}
        self.pids={10:100,20:200,30:300}

    def restore(self,**changes):
        arguments={'invoke_completed':True,'composer_empty':True,
                   'verified_foreground':20,'completion_input':7}
        arguments.update(changes)
        with patch.object(search,'_away_native_pid',side_effect=self.pids.__getitem__), \
                patch.object(search,'_away_input_tick',return_value=7):
            return search._restore_away_foreground(self.gui,self.state,20,**arguments)

    def test_restores_captured_foreground_after_empty_composer(self):
        self.assertIn('restored previous foreground',self.restore())
        self.assertEqual(self.gui.calls,[('foreground',10)])

    def test_restores_original_minimized_state_without_keyboard(self):
        self.state['windows'][20]=(200,True)
        self.assertIn('original minimized state',self.restore())
        self.assertEqual(self.gui.calls,[('foreground',10),('show',20,7)])

    def test_never_moves_window_on_failure_or_remaining_draft(self):
        self.assertIn('no confirmed Send',self.restore(invoke_completed=False))
        self.assertIn('draft preserved',self.restore(composer_empty=False))
        self.assertEqual(self.gui.calls,[])

    def test_does_not_hide_whatsapp_that_was_already_foreground(self):
        self.state.update(foreground=20,foreground_pid=200,foreground_host_pid=200)
        self.assertIn('already foreground',self.restore())
        self.assertEqual(self.gui.calls,[])

    def test_prior_owned_webview_is_already_foreground(self):
        self.state.update(foreground=30,foreground_pid=300,foreground_host_pid=200)
        self.assertIn('already foreground',self.restore())
        self.assertEqual(self.gui.calls,[])

    def test_app_focus_switch_is_preserved(self):
        self.gui.foreground=30
        self.assertIn('foreground changed',self.restore())
        self.assertEqual(self.gui.calls,[])

    def test_verified_host_owned_webview_can_restore_previous_foreground(self):
        self.gui.foreground=30
        process=SimpleNamespace(name=lambda:'msedgewebview2.exe',ppid=lambda:200)
        with patch('psutil.Process',return_value=process):
            self.assertIn('restored previous foreground',self.restore(verified_foreground=30))
        self.assertEqual(self.gui.calls,[('foreground',10)])

    def test_unrelated_webview_never_moves_focus(self):
        self.gui.foreground=30
        process=SimpleNamespace(name=lambda:'msedgewebview2.exe',ppid=lambda:999)
        with patch('psutil.Process',return_value=process):
            self.assertIn('no longer belongs',self.restore(verified_foreground=30))
        self.assertEqual(self.gui.calls,[])

    def test_focus_change_during_final_native_checks_is_preserved(self):
        def input_tick():
            self.gui.foreground=30
            return 7
        with patch.object(search,'_away_native_pid',side_effect=self.pids.__getitem__), \
                patch.object(search,'_away_input_tick',side_effect=input_tick):
            reason=search._restore_away_foreground(self.gui,self.state,20,
                invoke_completed=True,composer_empty=True,
                verified_foreground=20,completion_input=7)
        self.assertIn('changed before restoration',reason)
        self.assertEqual(self.gui.calls,[])

    def test_user_input_after_completion_prevents_restoration(self):
        self.assertIn('input changed',self.restore(completion_input=6))
        self.assertEqual(self.gui.calls,[])

    def test_unavailable_input_evidence_prevents_restoration(self):
        self.assertIn('could not be checked',self.restore(completion_input=None))
        self.assertEqual(self.gui.calls,[])

    def test_reused_whatsapp_hwnd_is_rejected(self):
        self.pids[20]=201
        self.assertIn('WhatsApp window changed',self.restore())
        self.assertEqual(self.gui.calls,[])

    def test_missing_original_window_state_is_not_inferred(self):
        self.state['windows'].clear()
        self.assertIn('original snapshot',self.restore())
        self.assertEqual(self.gui.calls,[])

    def test_destroyed_previous_window_does_not_minimize_normal_window(self):
        self.gui.valid.remove(10)
        self.assertIn('previous foreground no longer available',self.restore())
        self.assertEqual(self.gui.calls,[])

    def test_minimized_state_can_be_restored_when_previous_app_closed(self):
        self.gui.valid.remove(10)
        self.state['windows'][20]=(200,True)
        self.assertEqual(self.restore(),'restored original minimized state')
        self.assertEqual(self.gui.calls,[('show',20,7)])

    def test_windows_focus_refusal_does_not_minimize(self):
        self.gui.refuse_focus=True
        self.state['windows'][20]=(200,True)
        self.assertIn('did not restore',self.restore())
        self.assertEqual(self.gui.calls,[('foreground',10)])

    def test_snapshot_uses_only_native_windows_and_process_metadata(self):
        self.gui.foreground=10
        self.gui.minimized.add(20)
        processes={100:SimpleNamespace(name=lambda:'other.exe'),
                   200:SimpleNamespace(name=lambda:'WhatsApp.Root.exe')}
        with patch.object(search,'_away_native_pid',side_effect=self.pids.__getitem__):
            state=search._capture_away_window_state(self.gui,SimpleNamespace(Process=processes.__getitem__))
        self.assertEqual(state,self.state | {'windows':{20:(200,True)}})
        self.assertEqual(self.gui.calls,[])


class HeaderConflictTests(unittest.TestCase):
    def node(self,kind,name,rect,children=()):
        return SimpleNamespace(ControlTypeName=kind,Name=name,IsOffscreen=False,
            IsEnabled=True,GetChildren=lambda:list(children),
            BoundingRectangle=SimpleNamespace(left=rect[0],top=rect[1],right=rect[2],bottom=rect[3]))

    def test_explicit_different_contact_cannot_be_overridden_by_title(self):
        text=self.node('TextControl','Example',(520,25,600,45))
        button=self.node('ButtonControl','Contact info Other',(500,20,1100,80),[text])
        window=self.node('WindowControl','',(0,0,1366,720))
        with patch.object(search,'_typed_nodes',return_value=[(button,(500,20,1100,80),'contact info other','ButtonControl')]), \
                patch.object(search,'_header_details_original',side_effect=AssertionError('conflict must not fall back')):
            result,details=search._header_details(None,window,'Example')
        self.assertFalse(result)
        self.assertEqual(details,[{'contact_info_conflict':True}])


if __name__=='__main__': unittest.main()
