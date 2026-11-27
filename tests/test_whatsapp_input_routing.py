"""Known-process generic-input routing tests; no real input or GUI imports."""
import contextlib
import io
from types import SimpleNamespace
import unittest
from unittest import mock

from actions import computer_control as control
from core import whatsapp_input_guard as guard


def process(pid, name, parent=None):
    return SimpleNamespace(pid=pid, name=lambda: name, parent=lambda: parent)


class ProcessOwnershipTests(unittest.TestCase):
    def test_direct_whatsapp_processes_are_known(self):
        for name in ("WhatsApp.exe", "WhatsApp.Root.exe", "WHATSAPP.ROOT.EXE"):
            with self.subTest(name=name), mock.patch("psutil.Process", return_value=process(1, name)):
                self.assertTrue(guard._is_whatsapp_pid(1))

    def test_webview_requires_a_verified_whatsapp_parent(self):
        host = process(1, "WhatsApp.Root.exe")
        webview = process(3, "msedgewebview2.exe", process(2, "msedgewebview2.exe", host))
        with mock.patch("psutil.Process", return_value=webview):
            self.assertTrue(guard._is_whatsapp_pid(3))

    def test_other_webviews_and_apps_are_preserved(self):
        for proc in (process(2, "msedgewebview2.exe", process(1, "OtherApp.exe")),
                     process(2, "Notepad.exe", process(1, "WhatsApp.exe")),
                     process(2, "msedge.exe")):
            with self.subTest(name=proc.name()), mock.patch("psutil.Process", return_value=proc):
                self.assertFalse(guard._is_whatsapp_pid(proc.pid))

    def test_unknown_process_ownership_is_not_guessed(self):
        with mock.patch("psutil.Process", side_effect=PermissionError):
            self.assertFalse(guard._is_whatsapp_pid(1))

    def test_parent_walk_is_bounded_and_cycle_safe(self):
        proc = process(1, "msedgewebview2.exe")
        proc.parent = lambda: proc
        with mock.patch("psutil.Process", return_value=proc):
            self.assertFalse(guard._is_whatsapp_pid(1))
        proc = process(1, "WhatsApp.exe")
        for pid in range(2, 12):
            proc = process(pid, "msedgewebview2.exe", proc)
        with mock.patch("psutil.Process", return_value=proc):
            self.assertFalse(guard._is_whatsapp_pid(proc.pid))

    def test_pointer_uses_the_target_point(self):
        with mock.patch.object(guard, "_target_pids", return_value={5}) as pids, \
                mock.patch.object(guard, "_is_whatsapp_pid", return_value=True):
            with self.assertRaises(guard.WhatsAppInputBlocked):
                guard.require_safe_pointer(100, 200)
        pids.assert_called_once_with((100, 200), pointer=True)

    def test_keyboard_uses_foreground_and_unknown_does_not_block(self):
        with mock.patch.object(guard, "_target_pids", return_value=set()) as pids:
            guard.require_safe_keyboard()
        pids.assert_called_once_with()


class GenericInputTests(unittest.TestCase):
    def setUp(self):
        self.gui = mock.Mock()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(control, "pyautogui", self.gui))
        self.stack.enter_context(mock.patch.object(control, "_PYAUTOGUI", True))
        self.stack.enter_context(mock.patch.object(control.time, "sleep"))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def test_keyboard_actions_block_before_any_key_is_submitted(self):
        for action in ("type", "smart_type", "hotkey", "press", "clear_field"):
            with self.subTest(action=action), mock.patch.object(
                    control, "require_safe_keyboard", side_effect=guard.WhatsAppInputBlocked("blocked")):
                result = control.computer_control({"action": action, "text": "Hello", "keys": "ctrl+v"})
                self.assertTrue(result.startswith("status=failed "))
                self.assertIn("sent=false", result)
                self.assertFalse(self.gui.mock_calls)

    def test_whatsapp_click_is_blocked_but_other_point_works(self):
        with mock.patch.object(control, "require_safe_pointer", side_effect=guard.WhatsAppInputBlocked("blocked")):
            result = control.computer_control({"action": "click", "x": 100, "y": 200})
            self.assertTrue(result.startswith("status=failed "))
            self.gui.click.assert_not_called()
        with mock.patch.object(control, "require_safe_pointer") as check:
            result = control.computer_control({"action": "click", "x": 100, "y": 200})
            self.assertIn("Clicked", result)
            check.assert_called_once_with(100, 200)
            self.gui.click.assert_called_once_with(100, 200, button="left", clicks=1)

    def test_focus_change_between_clear_chord_and_delete_is_rechecked(self):
        with mock.patch.object(control, "_get_os", return_value="windows"), \
                mock.patch.object(control, "require_safe_keyboard", side_effect=[
                    None, guard.WhatsAppInputBlocked("focus changed")]):
            result = control.computer_control({"action": "clear_field"})
        self.assertTrue(result.startswith("status=failed "))
        self.gui.hotkey.assert_called_once_with("ctrl", "a")
        self.gui.press.assert_not_called()

    def test_focus_change_during_clipboard_delay_stops_paste(self):
        with mock.patch.object(control, "_PYPERCLIP", True), \
                mock.patch.object(control, "pyperclip") as clip, \
                mock.patch.object(control, "_get_os", return_value="windows"), \
                mock.patch.object(control, "require_safe_keyboard", side_effect=guard.WhatsAppInputBlocked("focus changed")):
            result = control.computer_control({"action": "paste", "text": "Hello"})
        self.assertTrue(result.startswith("status=failed "))
        clip.copy.assert_called_once_with("Hello")
        self.gui.hotkey.assert_not_called()

    def test_unrelated_typing_and_hotkeys_keep_existing_behavior(self):
        with mock.patch.object(control, "require_safe_keyboard") as check:
            self.assertEqual(control._type("Hello"), "Typed: Hello")
            self.assertEqual(control._hotkey("alt", "tab"), "Hotkey: alt+tab")
            self.assertEqual(control._press("enter"), "Pressed: enter")
        self.assertEqual(check.call_count, 3)
        self.gui.typewrite.assert_called_once_with("Hello", interval=0.03)
        self.gui.hotkey.assert_called_once_with("alt", "tab")
        self.gui.press.assert_called_once_with("enter")


if __name__ == "__main__":
    unittest.main()
