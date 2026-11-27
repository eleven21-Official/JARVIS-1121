"""Inspect an already selected chat; optionally test verified focus or a draft.

No clipboard is accessed and Send is never invoked. Text input requires the
explicit --draft-message option; existing drafts are always refused.
"""
import argparse
import faulthandler
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from plugins import _whatsapp_name_search as search
from plugins._whatsapp_diagnostics import capture_snapshot, control_info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--contact', required=True, help='Exact already-open conversation name.')
    experiment = parser.add_mutually_exclusive_group()
    experiment.add_argument('--focus-webview', action='store_true', help='Focus only a proven matching WebView.')
    experiment.add_argument('--draft-message', help='Enter this explicitly approved single-line draft; never send.')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    import psutil
    import uiautomation as ui
    import win32gui as gui
    import win32process
    faulthandler.dump_traceback_later(45, repeat=True)
    report = {'read_only': not (args.focus_webview or args.draft_message), 'text_input': False, 'send_invoked': False}
    started = time.monotonic()
    def stage(text):
        print(f'{time.monotonic()-started:.2f}s {text}', flush=True)
    try:
        with ui.UIAutomationInitializerInThread():
            host = search._active_window(ui, psutil, gui)
            if host is None:
                raise RuntimeError('No unique WhatsApp host.')
            stage('Checking current exact conversation and empty composer')
            if not search._header(ui, host, args.contact) or not search._role_exact(ui, host, 'composer', ''):
                raise RuntimeError('Exact current recipient and empty composer not verified; no focus change.')
            host_edits = search._edit_groups(ui, host, 'composer')
            report['host_edit_controls'] = [control_info(c, patterns=True) for cs in host_edits.values() for c in cs]
            if len(host_edits) == 1:
                from plugins._whatsapp_focus import hosted_edit_has_focus
                rect, controls = next(iter(host_edits.items()))
                report['hosted_focus_verified'] = hosted_edit_has_focus(ui, gui, host, rect, controls)
                report['direct_or_hosted_focus_verified'] = search._focus_matches(ui, rect, controls, gui, host)
            report['input_guard_trace'] = []
            def trace(frame, event, arg):
                if event == 'return' and frame.f_code.co_name in ('_make_input_guard', '_composer_guard', '_focus_matches'):
                    report['input_guard_trace'].append({'function':frame.f_code.co_name,
                        'line':frame.f_lineno,'result':bool(arg)})
                return trace
            _, host_pid = win32process.GetWindowThreadProcessId(host.NativeWindowHandle)
            candidates = []
            def visit(hwnd, unused):
                try:
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    proc = psutil.Process(pid)
                    if (gui.IsWindowVisible(hwnd) and gui.GetClassName(hwnd) == 'Chrome_WidgetWin_1'
                            and proc.name().casefold() == 'msedgewebview2.exe' and proc.ppid() == host_pid):
                        candidates.append(hwnd)
                except (psutil.Error, gui.error):
                    pass
            gui.EnumWindows(visit, None)
            stage('Discovered WebView surfaces: '+str(len(candidates)))
            verified = []
            for hwnd in candidates:
                view = ui.ControlFromHandle(hwnd)
                if (search._header(ui, view, args.contact)
                        and search._same_edit_identity(host_edits, search._edit_groups(ui, view, 'composer'))):
                    verified.append(view)
            report['verified_webview_count'] = len(verified)
            report['before'] = capture_snapshot(ui, gui, host)
            if args.focus_webview:
                if len(verified) != 1 or not search._header(ui, host, args.contact):
                    raise RuntimeError('No unique same-composer WebView; no focus change.')
                view = verified[0]
                stage('Focusing verified same-recipient same-composer WebView; no typing')
                gui.SetForegroundWindow(view.NativeWindowHandle)
                time.sleep(.25)
                report['after_activation'] = capture_snapshot(ui, gui, view)
                if not search._header(ui, view, args.contact) or not search._role_exact(ui, view, 'composer', ''):
                    raise RuntimeError('Recipient/draft changed after activation; no further input.')
                groups = search._edit_groups(ui, view, 'composer')
                if not search._same_edit_identity(host_edits, groups):
                    raise RuntimeError('Composer identity changed; no further input.')
                next(iter(groups.values()))[-1].SetFocus()
                time.sleep(.25)
                report['after_edit_focus'] = capture_snapshot(ui, gui, view)
                report['final_empty'] = search._role_exact(ui, view, 'composer', '')
                report['final_recipient'] = search._header(ui, view, args.contact)
            elif args.draft_message:
                if not args.draft_message or any(not 32<=ord(c)<=126 for c in args.draft_message):
                    raise ValueError('This probe requires printable ASCII; no input attempted.')
                if not search._role_exact(ui, host, 'composer', ''):
                    raise RuntimeError('Composer is no longer empty; no input attempted.')
                sys.settrace(trace)
                try:
                    guard = search._make_input_guard(ui, gui, host, args.contact, host_edits)
                finally:
                    sys.settrace(None)
                if guard is None:
                    raise RuntimeError('Live recipient and input focus proof unavailable; no input attempted.')
                guard = search._guard_empty_first_input(guard, next(iter(host_edits.values())))
                stage('Verified native proxy and focused Chromium edit; entering approved draft only')
                report['text_input'] = True
                report['input_error'] = search._physical_input(args.draft_message, guard)
                time.sleep(.4)
                report['exact_text'] = search._role_exact(ui, host, 'composer', args.draft_message)
                report['final_recipient'] = search._header(ui, host, args.contact)
                report['after_input'] = capture_snapshot(ui, gui, host)
                stage('Exact draft='+str(report['exact_text'])+' recipient='+str(report['final_recipient']))
            stage('Probe finished; Send was not invoked')
    except Exception as exc:
        report['error'] = type(exc).__name__ + ': ' + str(exc)
        stage(report['error'])
    finally:
        faulthandler.cancel_dump_traceback_later()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2), encoding='utf-8')
    failed = 'error' in report or (args.draft_message and (
        report.get('input_error') or not report.get('exact_text') or not report.get('final_recipient')))
    return int(bool(failed))


if __name__ == '__main__':
    raise SystemExit(main())
