"""Content-free Windows timings. Default inspect mode performs no UI input.

Draft mode must name an explicitly approved recipient/text and never sends.
The CLI has no send mode and never clears an existing draft.
"""
import argparse
from contextlib import ExitStack
import functools
import importlib.util
import json
from pathlib import Path
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.whatsapp_perf import Trace


def instrument(stack, ui, trace, names):
    from plugins import _whatsapp_phase3 as wa, _whatsapp_focus as focus
    functions = {
        names: ['_active_window','_edit_groups','_set_search_value','_paste_role','_rows',
                '_header','_header_details','_header_details_original','_role_exact',
                '_conversation_foreground','_composer_guard','_make_input_guard',
                '_focus_matches','_physical_input','_unicode_input','_type_composer_physical',
                '_poll','_send_controls','dispatch_name'],
        wa: ['_one_window','_wait_for_foreground','_values','_controls'],
        focus: ['hosted_edit_has_focus'],
    }
    for module, methods in functions.items():
        for method in methods:
            original = getattr(module, method, None)
            if original is None:
                continue
            def wrap(fn, stage):
                @functools.wraps(fn)
                def call(*args, **kwargs):
                    with trace.span(stage):
                        return fn(*args, **kwargs)
                return call
            stack.enter_context(patch.object(module, method, wrap(original, 'function.'+method)))
    original_nodes = wa._nodes
    def nodes(*args, **kwargs):
        count = 0
        with trace.span('full_tree_traversal'):
            try:
                for item in original_nodes(*args, **kwargs):
                    count += 1
                    yield item
            finally:
                trace.event('tree_nodes', nodes=count)
    stack.enter_context(patch.object(wa, '_nodes', nodes))
    # Count live property/method RPC boundaries without logging their values.
    rpc = {}
    def timed(fn, label):
        @functools.wraps(fn)
        def call(*args, **kwargs):
            start = time.perf_counter()
            try:
                return fn(*args, **kwargs)
            finally:
                row = rpc.setdefault(label, {'calls':0, 'total_s':0.})
                row['calls'] += 1
                row['total_s'] += time.perf_counter()-start
        return call
    for name in ('ControlType','Name','BoundingRectangle','IsEnabled','IsOffscreen',
                 'NativeWindowHandle','ProcessId','HasKeyboardFocus','FrameworkId'):
        prop = getattr(ui.Control, name, None)
        if isinstance(prop, property):
            stack.enter_context(patch.object(ui.Control, name,
                property(timed(prop.fget, name), prop.fset, prop.fdel, prop.__doc__)))
    for name in ('GetChildren','GetParentControl','GetNextSiblingControl'):
        method = getattr(ui.Control, name, None)
        if callable(method):
            stack.enter_context(patch.object(ui.Control, name, timed(method, name)))
    return rpc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('inspect','draft'), default='inspect')
    parser.add_argument('--contact', required=True)
    parser.add_argument('--message', help='Exact approved text; read-only comparison in inspect mode.')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--baseline', action='store_true', help='Use the source snapshot captured before optimization.')
    args = parser.parse_args()
    import psutil
    import uiautomation as ui
    import win32gui as gui
    from core.whatsapp_resources import ResourceSampler
    from plugins import _whatsapp_name_search as names, _whatsapp_phase3 as wa
    if args.baseline:
        source=Path(__file__).resolve().parents[1]/'backups/whatsapp_perf_20261126/plugins/_whatsapp_name_search.py'
        spec=importlib.util.spec_from_file_location('plugins._whatsapp_benchmark_baseline',source)
        names=importlib.util.module_from_spec(spec)
        spec.loader.exec_module(names)
    trace = Trace('windows_benchmark')
    result = {'mode':args.mode,'baseline_source':args.baseline,'send_invoked':False,'content_logged':False,
              'unmeasured':['voice_recognition','gemini_tool_invocation','tool_result_reporting',
                            'send_invocation']}
    print('Starting '+args.mode+' benchmark; no Send is available.', flush=True)
    with ResourceSampler() as resources, trace.activate(), ExitStack() as stack:
        rpc = instrument(stack, ui, trace, names)
        try:
            with trace.span('benchmark_total'), ui.UIAutomationInitializerInThread():
                if args.mode == 'draft':
                    if not args.message:
                        raise ValueError('Draft mode requires an explicitly approved message.')
                    result['tool_result'] = names.dispatch_name(args.contact,args.message,send=False)
                else:
                    result['unmeasured'].extend(['contact_search_write','contact_selection','message_typing'])
                    with trace.span('window_detection'):
                        win = names._active_window(ui,psutil,gui)
                    if win is None:
                        raise RuntimeError('No unique active/visible WhatsApp host; open it first.')
                    with trace.span('search_box_discovery'):
                        result['search_geometries'] = len(names._edit_groups(ui,win,'search'))
                    with trace.span('header_verification'):
                        result['recipient_matches'] = names._header(ui,win,args.contact)
                    with trace.span('contact_search_readback'):
                        result['search_matches'] = names._role_exact(ui,win,'search',args.contact)
                    if result['search_matches']:
                        with trace.span('search_result_scanning'):
                            result['exact_visible_results'] = len(names._rows(ui,win,args.contact))
                    with trace.span('composer_discovery'):
                        edits = names._edit_groups(ui,win,'composer')
                        result['composer_geometries'] = len(edits)
                    if len(edits)==1:
                        with trace.span('focus_verification'):
                            rect, controls = next(iter(edits.items()))
                            result['focus_verified'] = names._focus_matches(ui,rect,controls,gui,win)
                    if args.message:
                        with trace.span('exact_text_verification'):
                            result['draft_matches'] = names._role_exact(ui,win,'composer',args.message)
                        with trace.span('send_button_discovery'):
                            composer,button = names._send_controls(ui,win,args.message) if hasattr(names,'_send_controls') else wa._controls(ui,win,args.message)
                            result['send_controls_ready'] = composer is not None and button is not None
        except Exception as exc:
            result['error_type'] = type(exc).__name__
            print('Benchmark stopped: '+type(exc).__name__, flush=True)
    result['profile'] = trace.summary()
    result['rpc_boundaries'] = rpc
    result['resources'] = resources.summary()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result,indent=2),encoding='utf-8')
    print(json.dumps({k:result.get(k) for k in ('mode','error_type','recipient_matches',
        'draft_matches','send_controls_ready')}),flush=True)
    print('Elapsed seconds: '+str(round(result['profile']['elapsed_s'],3)),flush=True)
    return int('error_type' in result)


if __name__ == '__main__':
    raise SystemExit(main())
