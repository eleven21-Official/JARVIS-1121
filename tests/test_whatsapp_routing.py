"""Routing/privacy regressions; no GUI, network, or real messages are used."""
import ast
import contextlib
import io
from pathlib import Path
import unittest
from unittest import mock

from actions import send_message as legacy


ROOT = Path(__file__).resolve().parents[1]


def log_args_function():
    # main.py starts expensive app imports. Exercise the actual pure log helper
    # without importing Qt, audio devices, providers, or user configuration.
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
    helper = next(node for node in tree.body
                  if isinstance(node, ast.FunctionDef)
                  and node.name == "_tool_log_args")
    namespace = {}
    exec(compile(ast.Module(body=[helper], type_ignores=[]),
                 "main.py", "exec"), namespace)
    return namespace["_tool_log_args"]


class WhatsAppRoutingTests(unittest.TestCase):
    def test_whatsapp_aliases_are_blocked_before_any_background_or_gui_work(self):
        for platform in ("WhatsApp", "WhatsApp Desktop", "wp", "wapp"):
            with self.subTest(platform=platform), \
                    mock.patch.object(legacy.threading, "Thread") as thread, \
                    mock.patch.object(legacy, "_PYAUTOGUI", False), \
                    mock.patch("builtins.print") as printer:
                result = legacy.send_message({
                    "platform": platform, "receiver": "Example Contact",
                    "message_text": "வணக்கம்",
                })
                self.assertTrue(result.startswith("status=failed "))
                self.assertIn("whatsapp_message", result)
                self.assertIn("sent=false", result)
                thread.assert_not_called()
                printer.assert_not_called()

    def test_default_platform_does_not_start_legacy_whatsapp(self):
        with mock.patch.object(legacy.threading, "Thread") as thread:
            result = legacy.send_message({"receiver": "myself", "message_text": "Hello"})
        self.assertIn("whatsapp_message", result)
        thread.assert_not_called()

    def test_direct_legacy_whatsapp_handler_cannot_bypass_plugin(self):
        result = legacy._resolve_platform("WhatsApp")("Example Contact", "Hello")
        self.assertTrue(result.startswith("status=failed "))
        self.assertIn("sent=false", result)

    def test_other_platforms_keep_background_dispatch(self):
        for platform, expected in (("Telegram", legacy._send_telegram),
                                   ("Discord", legacy._send_discord)):
            with self.subTest(platform=platform), \
                    mock.patch.object(legacy.threading, "Thread") as thread, \
                    mock.patch.object(legacy, "_PYAUTOGUI", True), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertIs(legacy._resolve_platform(platform), expected)
                result = legacy.send_message({
                    "platform": platform, "receiver": "Example Contact",
                    "message_text": "வணக்கம்",
                })
                self.assertTrue(result.startswith("status=started "))
                self.assertEqual(thread.call_args.kwargs["args"],
                                 (None, platform, "Example Contact", "வணக்கம்"))
                thread.return_value.start.assert_called_once_with()


class WhatsAppLogPrivacyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.log_args = staticmethod(log_args_function())

    def test_contact_arguments_are_redacted_without_changing_execution_values(self):
        args = {"target": "contact", "contact_name": "Example Contact",
                "message": "வணக்கம்", "mode": "draft"}
        result = self.log_args("whatsapp_message", args)
        self.assertEqual(result["contact_name"], "[redacted]")
        self.assertEqual(result["message"], "[redacted]")
        self.assertEqual(result["target"], "contact")
        self.assertEqual(args["message"], "வணக்கம்")
        self.assertEqual(args["contact_name"], "Example Contact")

    def test_phone_argument_is_never_logged(self):
        result = self.log_args("whatsapp_message", {
            "target": "phone", "phone": "PRIVATE_PHONE", "message": "PRIVATE_TEXT"})
        self.assertNotIn("PRIVATE_PHONE", str(result))
        self.assertNotIn("PRIVATE_TEXT", str(result))

    def test_legacy_whatsapp_args_are_also_redacted(self):
        for platform in ("whatsapp", "WhatsApp Desktop", "wp", "wapp"):
            with self.subTest(platform=platform):
                result = self.log_args("send_message", {
                    "platform": platform, "receiver": "PRIVATE_RECIPIENT",
                    "message_text": "PRIVATE_TEXT"})
                self.assertNotIn("PRIVATE_RECIPIENT", str(result))
                self.assertNotIn("PRIVATE_TEXT", str(result))

    def test_other_tool_logging_is_preserved(self):
        args = {"platform": "Telegram", "receiver": "Example", "message_text": "Hello"}
        self.assertIs(self.log_args("send_message", args), args)
        self.assertEqual(self.log_args("open_app", {"app_name": "WhatsApp"}),
                         {"app_name": "WhatsApp"})


if __name__ == "__main__":
    unittest.main()
