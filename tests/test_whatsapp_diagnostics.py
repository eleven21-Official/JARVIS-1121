import unittest

from plugins._whatsapp_diagnostics import assess_snapshot, control_info


class DiagnosticsTests(unittest.TestCase):
    def test_missing_data_is_inconclusive(self):
        checks = {c["check"]: c["result"] for c in assess_snapshot({})}
        self.assertEqual(checks["integrity"], "inconclusive")
        self.assertEqual(checks["native_focus"], "inconclusive")
        self.assertEqual(checks["keyboard_delivery"], "not_tested_read_only")

    def test_native_focus_does_not_authorize_outer_pane(self):
        checks = {c["check"]: c["result"] for c in assess_snapshot({
            "uia_focus": {"type": "PaneControl", "runtime_id": [1]},
            "gui_thread": {"hwndFocus": 400},
            "composers": [{"controls": [{"runtime_id": [2]}]}]})}
        self.assertEqual(checks["uia_focus_identity"], "outer_pane_focus_observed")
        self.assertEqual(checks["keyboard_delivery"], "not_tested_read_only")

    def test_integrity_and_truncated_scan_are_distinct(self):
        checks = {c["check"]: c["result"] for c in assess_snapshot({
            "python_process": {"integrity_rid": 8192},
            "host": {"process": {"integrity_rid": 12288}},
            "composer_scan": {"truncated": True},
            "composers": [{"controls": [{"runtime_id": [2]}]}]})}
        self.assertEqual(checks["integrity"], "lower_python_integrity")
        self.assertEqual(checks["composer_inventory"], "inconclusive_truncated_scan")

    def test_does_not_read_private_control_text_or_mutate(self):
        reads = []
        class Control:
            ControlTypeName = "EditControl"
            ProcessId = 3
            NativeWindowHandle = 0
            HasKeyboardFocus = True
            IsKeyboardFocusable = True
            IsEnabled = True
            IsOffscreen = False
            FrameworkId = "Chrome"
            ProviderDescription = "UIA provider"
            class BoundingRectangle:
                left, top, right, bottom = 1, 2, 3, 4
            def GetRuntimeId(self):
                return [42]
            @property
            def Name(self):
                reads.append("Name")
                raise AssertionError("private text read")
            @property
            def Value(self):
                reads.append("Value")
                raise AssertionError("private text read")
        info = control_info(Control(), patterns=True)
        self.assertEqual(info["runtime_id"], [42])
        self.assertNotIn("name", info)
        self.assertNotIn("value", info)
        self.assertEqual(reads, [])
        self.assertEqual(info["patterns"]["value"], "unavailable:AttributeError")

    def test_hit_ancestry_and_focus_changes_remain_observations(self):
        checks = {c["check"]: c["result"] for c in assess_snapshot({
            "uia_focus": {"runtime_id": [1]},
            "uia_focus_after_scan": {"runtime_id": [2]},
            "composers": [{"controls": [{"runtime_id": [5]}],
                           "center_hit": {"runtime_id": [6]},
                           "center_hit_parents": {"raw": [{"runtime_id": [5]}]}}]})}
        self.assertEqual(checks["focus_stability"], "changed_during_scan")
        self.assertEqual(checks["composer_center_hit"], "composer_identity_in_hit_ancestry")
        self.assertEqual(checks["keyboard_delivery"], "not_tested_read_only")


if __name__ == "__main__":
    unittest.main()
