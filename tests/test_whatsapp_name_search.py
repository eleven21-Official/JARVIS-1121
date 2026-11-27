"""Fault-injection regressions. These do not prove live WhatsApp input works."""
import contextlib
from types import SimpleNamespace
import unittest
from unittest import mock

from plugins import _whatsapp_name_search as search


RECT = (500, 670, 1200, 695)


def edit(identity=(42, 1), kind='EditControl'):
    return SimpleNamespace(ControlTypeName=kind, IsOffscreen=False, IsEnabled=True,
                           GetRuntimeId=lambda: identity,
                           BoundingRectangle=SimpleNamespace(left=RECT[0], top=RECT[1],
                                                             right=RECT[2], bottom=RECT[3]))


class InputIdentityTests(unittest.TestCase):
    def test_draft_entered_during_focus_discovery_blocks_first_key(self):
        with mock.patch.object(search.wa, '_values', return_value=['Keep my new draft']):
            guard=search._guard_empty_first_input(lambda: True,[edit()])
            self.assertFalse(guard())

    def test_unknown_draft_after_discovery_blocks_first_key(self):
        with mock.patch.object(search.wa, '_values', return_value=[]):
            self.assertFalse(search._guard_empty_first_input(lambda: True,[edit()])())

    def test_our_own_partial_text_does_not_block_subsequent_keys(self):
        with mock.patch.object(search.wa, '_values', side_effect=[[''],['H']]) as values:
            guard=search._guard_empty_first_input(lambda: True,[edit()])
            self.assertTrue(guard())
            self.assertTrue(guard())
            values.assert_called_once()

    def test_composer_uses_verified_keyboard_path_without_ineffective_setvalue(self):
        with mock.patch.object(search, '_edit_groups', return_value={RECT: [edit()]}), \
                mock.patch.object(search, '_set_composer_value') as setter, \
                mock.patch.object(search, '_type_composer_physical', return_value=None) as writer, \
                mock.patch('builtins.print'):
            self.assertIsNone(search._paste_role(None, None, None, 'composer', 'Hello', contact='Example'))
        setter.assert_not_called()
        writer.assert_called_once_with(None, None, None, 'Example', 'Hello')

    def test_outer_pane_is_not_proof_of_edit_focus(self):
        ui = SimpleNamespace(GetFocusedControl=lambda: edit(kind='PaneControl'))
        self.assertFalse(search._focus_matches(ui, RECT, [edit()]))

    def test_same_geometry_different_identity_is_rejected(self):
        ui = SimpleNamespace(GetFocusedControl=lambda: edit((42, 2)))
        self.assertFalse(search._focus_matches(ui, RECT, [edit()]))

    def test_expected_edit_identity_is_accepted(self):
        ui = SimpleNamespace(GetFocusedControl=lambda: edit())
        self.assertTrue(search._focus_matches(ui, RECT, [edit()]))

    def test_switching_chat_inside_same_window_blocks_input(self):
        ui = SimpleNamespace(GetFocusedControl=lambda: edit())
        gui = SimpleNamespace(GetForegroundWindow=lambda: 17)
        with mock.patch.object(search, '_header', return_value=False):
            self.assertFalse(search._composer_guard(ui, gui, object(), 'Example', {RECT: [edit()]}))

    def test_recreated_edit_blocks_input_despite_same_header_and_bounds(self):
        ui = SimpleNamespace(GetFocusedControl=lambda: edit((42, 2)))
        gui = SimpleNamespace(GetForegroundWindow=lambda: 17)
        with mock.patch.object(search, '_header', return_value=True), \
                mock.patch.object(search, '_conversation_foreground', return_value=True), \
                mock.patch.object(search, '_edit_groups', return_value={RECT: [edit((42, 2))]}):
            self.assertFalse(search._composer_guard(ui, gui, object(), 'Example', {RECT: [edit()]}))

    def test_conflicting_duplicate_values_are_not_an_exact_draft(self):
        with mock.patch.object(search, '_edit_groups', return_value={RECT: [edit(), edit((42, 2))]}), \
                mock.patch.object(search.wa, '_values', side_effect=[['Hello'], ['Other draft']]):
            self.assertFalse(search._role_exact(None, None, 'composer', 'Hello'))

    def test_per_key_guard_reads_live_identity_without_tree_walks(self):
        focused = edit()
        header = edit((42, 30), 'ButtonControl')
        header.Name = 'Contact info Example'
        header.BoundingRectangle = SimpleNamespace(left=500, top=20, right=1100, bottom=80)
        ui = SimpleNamespace(GetFocusedControl=lambda: focused)
        gui = SimpleNamespace(GetForegroundWindow=lambda: 17)
        window = SimpleNamespace(BoundingRectangle=SimpleNamespace(left=0, top=0, right=1366, bottom=720))
        with mock.patch.object(search, '_composer_guard', return_value=True), \
                mock.patch.object(search, '_typed_nodes', return_value=[
                    (header, (500, 20, 1100, 80), 'contact info example', 'ButtonControl')]) as nodes:
            guard = search._make_input_guard(ui, gui, window, 'Example', {RECT: [focused]})
            self.assertIsNotNone(guard)
            nodes.assert_called_once()
        # No tree-walking mock remains. Each key must still read the actual
        # header and focused edit rather than trusting cached booleans.
        with mock.patch.object(search.wa, '_nodes', side_effect=AssertionError('slow tree walk')):
            for _ in range(20):
                self.assertTrue(guard())
            header.Name = 'Contact info Another'
            self.assertFalse(guard())
            header.Name = 'Contact info Example'
            self.assertTrue(guard())
            header.GetRuntimeId = lambda: (42, 31)
            self.assertFalse(guard())

    def test_per_key_guard_refuses_focus_or_window_change(self):
        focused = edit()
        header = edit((42, 30), 'ButtonControl')
        header.Name = 'Contact info Example'
        header.BoundingRectangle = SimpleNamespace(left=500, top=20, right=1100, bottom=80)
        ui = SimpleNamespace(GetFocusedControl=lambda: focused)
        gui = SimpleNamespace(GetForegroundWindow=lambda: 17)
        window = SimpleNamespace(BoundingRectangle=SimpleNamespace(left=0, top=0, right=1366, bottom=720))
        with mock.patch.object(search, '_composer_guard', return_value=True), \
                mock.patch.object(search, '_typed_nodes', return_value=[
                    (header, (500, 20, 1100, 80), 'contact info example', 'ButtonControl')]):
            guard = search._make_input_guard(ui, gui, window, 'Example', {RECT: [focused]})
        self.assertTrue(guard())
        ui.GetFocusedControl = lambda: edit((42, 99))
        self.assertFalse(guard())
        ui.GetFocusedControl = lambda: focused
        gui.GetForegroundWindow = lambda: 18
        self.assertFalse(guard())


class DispatchSafetyTests(unittest.TestCase):
    def execute(self, *, send=False, initial='', duplicate=False, no_match=False, invoke_error=False, header_changed=False,
                message='வணக்கம்'):
        state = {'draft': initial, 'prepared': []}
        composer = object()
        pattern = mock.Mock()
        if invoke_error:
            pattern.Invoke.side_effect = RuntimeError('uncertain invocation')
        button = SimpleNamespace(GetInvokePattern=lambda: pattern)
        fake_ui = SimpleNamespace(UIAutomationInitializerInThread=contextlib.nullcontext)
        def paste(ui, gui, win, role, text, **kwargs):
            if role == 'composer':
                state['prepared'].append(text)
                state['draft'] = text
        def role_exact(ui, win, role, text):
            return role == 'search' or state['draft'] == text
        def header(*args):
            return not (header_changed and state['prepared'])
        patches = [
            mock.patch.dict('sys.modules', {'uiautomation': fake_ui}),
            mock.patch.object(search.sys, 'platform', 'win32'),
            mock.patch.object(search, '_active_window', return_value=SimpleNamespace(NativeWindowHandle=17)),
            mock.patch.object(search.wa, '_wait_for_foreground', return_value=True),
            mock.patch.object(search, '_paste_role', side_effect=paste),
            mock.patch.object(search, '_role_exact', side_effect=role_exact),
            mock.patch.object(search, '_rows', return_value=[mock.Mock()] * (0 if no_match else 2 if duplicate else 1)),
            mock.patch.object(search, '_header', side_effect=header),
            mock.patch.object(search, '_foreground', return_value=True),
            mock.patch.object(search, '_conversation_foreground', return_value=True),
            mock.patch.object(search, '_poll', side_effect=lambda fn, *args: fn()),
            mock.patch.object(search, '_exact', side_effect=lambda c, text: state['draft'] == text),
            mock.patch.object(search, '_send_controls', return_value=(composer, button)),
            mock.patch.object(search.wa, '_read_value', return_value=''),
            mock.patch.object(search.time, 'sleep'),
            mock.patch('builtins.print'),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            result = search.dispatch_name('Example Contact', message, send=send)
        return result, state, pattern

    def test_draft_preserves_unicode_and_never_invokes_send(self):
        result, state, pattern = self.execute()
        self.assertEqual(state['prepared'], ['வணக்கம்'])
        self.assertIn('sent=false', result)
        pattern.Invoke.assert_not_called()

    def test_existing_draft_is_preserved_without_typing_or_sending(self):
        result, state, pattern = self.execute(send=True, initial='Keep this draft')
        self.assertEqual(state['draft'], 'Keep this draft')
        self.assertEqual(state['prepared'], [])
        self.assertIn('sent=false', result)
        pattern.Invoke.assert_not_called()

    def test_duplicate_chat_names_request_clarification(self):
        result, state, pattern = self.execute(send=True, duplicate=True)
        self.assertTrue(result.startswith('status=ask '))
        self.assertIn('exact_matches=2', result)
        self.assertEqual(state['prepared'], [])
        pattern.Invoke.assert_not_called()

    def test_unavailable_contact_requests_clarification_without_typing(self):
        result, state, pattern = self.execute(send=True, no_match=True)
        self.assertTrue(result.startswith('status=ask '))
        self.assertIn('exact_matches=0', result)
        self.assertEqual(state['prepared'], [])
        pattern.Invoke.assert_not_called()

    def test_explicit_send_invokes_once_and_does_not_claim_delivery(self):
        result, state, pattern = self.execute(send=True, message='Hello')
        self.assertEqual(state['prepared'], ['Hello'])
        pattern.Invoke.assert_called_once_with()
        self.assertTrue(result.startswith('status=unverified '))
        self.assertIn('delivery_verified=false', result)

    def test_uncertain_send_is_never_retried(self):
        result, _, pattern = self.execute(send=True, invoke_error=True)
        pattern.Invoke.assert_called_once_with()
        self.assertIn('sent=unknown', result)
        self.assertTrue(result.startswith('status=unverified '))

    def test_chat_change_after_typing_blocks_send(self):
        result, _, pattern = self.execute(send=True, header_changed=True)
        self.assertIn('sent=false', result)
        pattern.Invoke.assert_not_called()


if __name__ == '__main__':
    unittest.main()
