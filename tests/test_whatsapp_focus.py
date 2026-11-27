"""Simulated WinUI/Chromium focus mappings, with no real Windows input."""
import contextlib
from types import SimpleNamespace
import unittest
from unittest import mock

from plugins import _whatsapp_focus as focus
from plugins import _whatsapp_phase3 as phase3


HOST, BRIDGE, PROXY, OTHER = 10, 20, 30, 40
HOST_PID, VIEW_PID, OTHER_PID = 100, 200, 300
RECT = (500, 670, 1200, 695)


def composer(identity=(42, 1)):
    return SimpleNamespace(
        ControlTypeName='EditControl', FrameworkId='Chrome',
        IsOffscreen=False, IsEnabled=True, HasKeyboardFocus=True,
        ProcessId=VIEW_PID, GetRuntimeId=lambda: identity,
        BoundingRectangle=SimpleNamespace(left=RECT[0], top=RECT[1],
                                          right=RECT[2], bottom=RECT[3]))


class HostedComposerFocusTests(unittest.TestCase):
    def setUp(self):
        self.host = SimpleNamespace(NativeWindowHandle=HOST)
        self.outer = SimpleNamespace(ControlTypeName='PaneControl', IsOffscreen=False,
                                     IsEnabled=True, NativeWindowHandle=BRIDGE)
        self.ui = SimpleNamespace(GetFocusedControl=mock.Mock(return_value=self.outer))
        self.classes = {BRIDGE: 'Microsoft.UI.Content.DesktopChildSiteBridge',
                        PROXY: 'Chrome_WidgetWin_0', OTHER: 'Chrome_WidgetWin_0'}
        self.window_pids = {HOST: HOST_PID, BRIDGE: HOST_PID,
                            PROXY: HOST_PID, OTHER: OTHER_PID}
        self.roots = {HOST: HOST, BRIDGE: HOST, PROXY: HOST, OTHER: OTHER}
        self.processes = {
            HOST_PID: SimpleNamespace(name=lambda: 'WhatsApp.Root.exe', ppid=lambda: 90),
            VIEW_PID: SimpleNamespace(name=lambda: 'msedgewebview2.exe', ppid=lambda: HOST_PID),
            OTHER_PID: SimpleNamespace(name=lambda: 'msedgewebview2.exe', ppid=lambda: 900),
        }
        self.gui = SimpleNamespace(
            GetForegroundWindow=mock.Mock(return_value=HOST),
            GetClassName=lambda hwnd: self.classes[hwnd],
            IsChild=lambda parent, child: parent == BRIDGE and child == PROXY)
        self.queue = mock.Mock(return_value={'hwndFocus': PROXY})
        fake_process_api = SimpleNamespace(GetWindowThreadProcessId=lambda hwnd:
                                           (11, self.window_pids[hwnd]))
        fake_psutil = SimpleNamespace(Process=lambda pid: self.processes[pid])
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict('sys.modules', {
            'win32process': fake_process_api, 'psutil': fake_psutil}))
        stack.enter_context(mock.patch.object(phase3, '_native_root',
                                              side_effect=lambda hwnd: self.roots.get(hwnd, 0)))
        stack.enter_context(mock.patch.object(focus, 'gui_thread_info', self.queue))

    def check_focus(self, controls=None):
        return focus.hosted_edit_has_focus(self.ui, self.gui, self.host, RECT,
                                           [composer()] if controls is None else controls)

    def test_complete_observed_host_bridge_proxy_renderer_mapping_is_accepted(self):
        self.assertTrue(self.check_focus())
        self.assertEqual(self.queue.call_count, 2)

    def test_duplicate_wrappers_for_same_focused_edit_are_accepted(self):
        self.assertTrue(self.check_focus([composer(), composer()]))

    def test_two_distinct_focused_edit_identities_are_rejected(self):
        self.assertFalse(self.check_focus([composer(), composer((42, 2))]))

    def test_non_whatsapp_host_is_rejected(self):
        self.processes[HOST_PID].name = lambda: 'AnotherApp.exe'
        self.assertFalse(self.check_focus())

    def test_arbitrary_outer_pane_without_bridge_is_rejected(self):
        self.classes[BRIDGE] = 'GenericPane'
        self.assertFalse(self.check_focus())

    def test_non_pane_global_focus_is_not_accepted_as_composition_proxy(self):
        self.outer.ControlTypeName = 'WindowControl'
        self.assertFalse(self.check_focus())

    def test_unrelated_native_focus_proxy_is_rejected(self):
        self.queue.return_value = {'hwndFocus': OTHER}
        self.assertFalse(self.check_focus())

    def test_proxy_from_another_process_is_rejected(self):
        self.window_pids[PROXY] = OTHER_PID
        self.assertFalse(self.check_focus())

    def test_bridge_from_another_process_is_rejected(self):
        self.window_pids[BRIDGE] = OTHER_PID
        self.assertFalse(self.check_focus())

    def test_proxy_outside_host_root_is_rejected(self):
        self.roots[PROXY] = OTHER
        self.assertFalse(self.check_focus())

    def test_wrong_native_proxy_class_is_rejected(self):
        self.classes[PROXY] = 'OtherInputWindow'
        self.assertFalse(self.check_focus())

    def test_unrelated_webview_parent_is_rejected(self):
        self.processes[VIEW_PID].ppid = lambda: OTHER_PID
        self.assertFalse(self.check_focus())

    def test_other_renderer_process_is_rejected(self):
        self.processes[VIEW_PID].name = lambda: 'chrome.exe'
        self.assertFalse(self.check_focus())

    def test_non_chromium_edit_is_rejected(self):
        control = composer()
        control.FrameworkId = 'OtherFramework'
        self.assertFalse(self.check_focus([control]))

    def test_composer_at_different_rectangle_is_rejected(self):
        control = composer()
        control.BoundingRectangle.left += 1
        self.assertFalse(self.check_focus([control]))

    def test_stale_or_unavailable_runtime_identity_is_rejected(self):
        control = composer()
        control.GetRuntimeId = mock.Mock(side_effect=RuntimeError('stale COM element'))
        self.assertFalse(self.check_focus([control]))
        self.assertFalse(self.check_focus([composer(())]))

    def test_disabled_offscreen_and_unfocused_edits_are_rejected(self):
        for property_name, value in (('IsEnabled', False), ('IsOffscreen', True),
                                     ('HasKeyboardFocus', False)):
            with self.subTest(property_name=property_name):
                control = composer()
                setattr(control, property_name, value)
                self.assertFalse(self.check_focus([control]))

    def test_foreground_change_during_queries_is_rejected(self):
        self.gui.GetForegroundWindow.side_effect = [HOST, OTHER]
        self.assertFalse(self.check_focus())

    def test_native_focus_change_during_queries_is_rejected(self):
        self.queue.side_effect = [{'hwndFocus': PROXY}, {'hwndFocus': OTHER}]
        self.assertFalse(self.check_focus())

    def test_foreground_from_unrelated_root_is_rejected(self):
        self.gui.GetForegroundWindow.return_value = OTHER
        self.assertFalse(self.check_focus())

    def test_missing_window_handles_do_not_authorize_focus(self):
        self.outer.NativeWindowHandle = 0
        self.assertFalse(self.check_focus())
        self.outer.NativeWindowHandle = BRIDGE
        self.host.NativeWindowHandle = 0
        self.assertFalse(self.check_focus())

    def test_empty_or_unreadable_native_focus_is_rejected(self):
        for queue in ({}, {'hwndFocus': 0}, {'error': 'GetGUIThreadInfo'}):
            with self.subTest(queue=queue):
                self.queue.return_value = queue
                self.assertFalse(self.check_focus())


if __name__ == '__main__':
    unittest.main()
