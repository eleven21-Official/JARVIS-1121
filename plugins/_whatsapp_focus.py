"""Verify the observed WinUI composition focus proxy and Chromium edit focus.

WinUI's global UIA focus can stop at DesktopChildSiteBridge while its embedded
Chromium Edit reports keyboard focus. Accept that split only with independent
native ancestry and process checks; an arbitrary Pane is never enough.
"""
from plugins._whatsapp_diagnostics import gui_thread_info


def _rid(control):
    return tuple(control.GetRuntimeId())


def hosted_edit_has_focus(ui, gui, host, rect, controls):
    try:
        import psutil
        import win32process
        from plugins._whatsapp_phase3 import _native_root, _rect
        host_hwnd = int(host.NativeWindowHandle or 0)
        foreground = int(gui.GetForegroundWindow() or 0)
        host_root = int(_native_root(host_hwnd) or 0) if host_hwnd else 0
        if not host_root or int(_native_root(foreground) or 0) != host_root:
            return False
        thread, host_pid = win32process.GetWindowThreadProcessId(host_hwnd)
        if psutil.Process(host_pid).name().casefold() != 'whatsapp.root.exe':
            return False
        outer = ui.GetFocusedControl()
        if outer is None or outer.ControlTypeName != 'PaneControl' or outer.IsOffscreen or not outer.IsEnabled:
            return False
        bridge = int(outer.NativeWindowHandle or 0)
        if not bridge or gui.GetClassName(bridge) != 'Microsoft.UI.Content.DesktopChildSiteBridge':
            return False
        state = gui_thread_info(thread)
        proxy = int(state.get('hwndFocus') or 0)
        if (not proxy or gui.GetClassName(proxy) != 'Chrome_WidgetWin_0'
                or not gui.IsChild(bridge, proxy)
                or int(_native_root(proxy) or 0) != int(_native_root(host_hwnd) or 0)):
            return False
        if any(win32process.GetWindowThreadProcessId(hwnd)[1] != host_pid for hwnd in (bridge, proxy)):
            return False
        focused_ids = set()
        for edit in controls:
            if (edit.ControlTypeName != 'EditControl' or edit.FrameworkId != 'Chrome'
                    or edit.IsOffscreen or not edit.IsEnabled or _rect(edit) != rect
                    or not edit.HasKeyboardFocus):
                continue
            proc = psutil.Process(edit.ProcessId)
            if proc.name().casefold() != 'msedgewebview2.exe' or proc.ppid() != host_pid:
                return False
            identity = _rid(edit)
            if not identity:
                return False
            focused_ids.add(identity)
        # Duplicate wrappers for one element are fine; two distinct focused
        # edits are ambiguous. Read native state again after provider queries.
        return (len(focused_ids) == 1
                and int(gui.GetForegroundWindow() or 0) == foreground
                and gui_thread_info(thread).get('hwndFocus') == proxy)
    except Exception:
        return False
