"""Read-only, text-free Windows diagnostics for WhatsApp input routing.

This module never activates a window, changes focus, reads chat text, accesses
the clipboard or submits input. Diagnostic observations do not authorize input.
"""
from __future__ import annotations

import ctypes
from datetime import datetime, timezone
import os
import platform
import sys
import time


def _safe(getter, default=None):
    try:
        return getter()
    except Exception:
        return default


def _rect(control):
    q = control.BoundingRectangle
    return [int(q.left), int(q.top), int(q.right), int(q.bottom)]


def _identity(control):
    return _safe(lambda: list(control.GetRuntimeId()))


def control_info(control, patterns=False):
    """Metadata only: deliberately exclude Name, Value and document contents."""
    if control is None:
        return None
    result = {
        "type": _safe(lambda: control.ControlTypeName),
        "rect": _safe(lambda: _rect(control)),
        "runtime_id": _identity(control),
        "pid": _safe(lambda: int(control.ProcessId)),
        "hwnd": _safe(lambda: int(control.NativeWindowHandle or 0)),
        "has_keyboard_focus": _safe(lambda: bool(control.HasKeyboardFocus)),
        "keyboard_focusable": _safe(lambda: bool(control.IsKeyboardFocusable)),
        "enabled": _safe(lambda: bool(control.IsEnabled)),
        "offscreen": _safe(lambda: bool(control.IsOffscreen)),
        "framework": _safe(lambda: str(control.FrameworkId)[:80]),
        "provider": _safe(lambda: str(control.ProviderDescription)[:400]),
    }
    if patterns:
        supported = {}
        for label, method in (
            ("value", "GetValuePattern"), ("text", "GetTextPattern"),
            ("text_edit", "GetTextEditPattern"),
            ("legacy_accessible", "GetLegacyIAccessiblePattern"),
            ("invoke", "GetInvokePattern"),
        ):
            try:
                pattern = getattr(control, method)()
                supported[label] = pattern is not None
                if label == "value" and pattern is not None:
                    result["value_read_only"] = _safe(lambda: bool(pattern.IsReadOnly))
            except Exception as exc:
                supported[label] = "unavailable:" + type(exc).__name__
        result["patterns"] = supported
    return result


def process_info(pid):
    """Read identity, parent and token metadata; no command line or environment."""
    result = {"pid": int(pid or 0)}
    if not pid:
        return result
    try:
        import psutil
        proc = psutil.Process(pid)
        result.update(name=proc.name(), parent_pid=proc.ppid(),
                      session_id=_safe(lambda: _session_id(pid)))
    except Exception as exc:
        result["identity_error"] = type(exc).__name__
    try:
        import win32api
        import win32security
        process_handle = win32api.OpenProcess(0x1000, False, int(pid))
        try:
            token = win32security.OpenProcessToken(process_handle, win32security.TOKEN_QUERY)
            try:
                integrity = win32security.GetTokenInformation(token, win32security.TokenIntegrityLevel)
                sid = integrity[0] if isinstance(integrity, tuple) else integrity
                # PySID owns these methods; they are not module-level helpers.
                rid = int(sid.GetSubAuthority(sid.GetSubAuthorityCount() - 1))
                result["integrity_rid"] = rid
                result["elevated"] = bool(win32security.GetTokenInformation(token, win32security.TokenElevation))
                result["ui_access"] = bool(win32security.GetTokenInformation(token, win32security.TokenUIAccess))
            finally:
                token.Close()
        finally:
            process_handle.Close()
    except Exception as exc:
        result["token_error"] = type(exc).__name__
    return result


def _session_id(pid):
    from ctypes import wintypes
    value = wintypes.DWORD()
    function = ctypes.WinDLL("kernel32", use_last_error=True).ProcessIdToSessionId
    function.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    function.restype = wintypes.BOOL
    if not function(int(pid), ctypes.byref(value)):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(value.value)


def native_window_info(gui, hwnd):
    hwnd = int(hwnd or 0)
    if not hwnd:
        return {"hwnd": 0}
    import win32process
    result = {"hwnd": hwnd}
    try:
        tid, pid = win32process.GetWindowThreadProcessId(hwnd)
        result.update(thread_id=int(tid), process=process_info(pid),
                      window_class=gui.GetClassName(hwnd),
                      parent=int(gui.GetParent(hwnd) or 0),
                      owner=int(gui.GetWindow(hwnd, 4) or 0),
                      rect=list(gui.GetWindowRect(hwnd)),
                      visible=bool(gui.IsWindowVisible(hwnd)))
    except Exception as exc:
        result["error"] = type(exc).__name__
    return result


def native_hierarchy(gui, hwnd, limit=16):
    result, pending, seen = [], [int(hwnd or 0)], set()
    while pending and len(result) < limit:
        current = pending.pop(0)
        if not current or current in seen:
            continue
        seen.add(current)
        item = native_window_info(gui, current)
        result.append(item)
        pending.extend([item.get("parent", 0), item.get("owner", 0)])
    return result


def process_ancestry(pid, limit=8):
    chain, seen = [], set()
    while pid and pid not in seen and len(chain) < limit:
        seen.add(pid)
        item = process_info(pid)
        chain.append(item)
        pid = item.get("parent_pid", 0)
    return chain


def dpi_info(hwnd=0):
    result = {}
    try:
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        context = user32.GetThreadDpiAwarenessContext
        context.argtypes, context.restype = [], ctypes.c_void_p
        awareness = user32.GetAwarenessFromDpiAwarenessContext
        awareness.argtypes, awareness.restype = [ctypes.c_void_p], ctypes.c_int
        result["thread_awareness"] = int(awareness(context()))
        if hwnd:
            query = user32.GetDpiForWindow
            query.argtypes, query.restype = [wintypes.HWND], wintypes.UINT
            result["window_dpi"] = int(query(hwnd))
    except Exception as exc:
        result["error"] = type(exc).__name__
    return result


def gui_thread_info(thread_id=0):
    """Query real Win32 keyboard focus/caret; no AttachThreadInput or SetFocus."""
    from ctypes import wintypes

    class GUITHREADINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("hwndActive", wintypes.HWND), ("hwndFocus", wintypes.HWND),
                    ("hwndCapture", wintypes.HWND), ("hwndMenuOwner", wintypes.HWND),
                    ("hwndMoveSize", wintypes.HWND), ("hwndCaret", wintypes.HWND),
                    ("rcCaret", wintypes.RECT)]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    query = user32.GetGUIThreadInfo
    query.argtypes = [wintypes.DWORD, ctypes.POINTER(GUITHREADINFO)]
    query.restype = wintypes.BOOL
    data = GUITHREADINFO()
    data.cbSize = ctypes.sizeof(data)
    if not query(int(thread_id), ctypes.byref(data)):
        return {"error": "GetGUIThreadInfo", "winerror": ctypes.get_last_error()}
    result = {key: int(getattr(data, key) or 0) for key in
              ("flags", "hwndActive", "hwndFocus", "hwndCapture", "hwndCaret")}
    q = data.rcCaret
    result["caret_client_rect"] = [q.left, q.top, q.right, q.bottom]
    if data.hwndCaret:
        convert = user32.ClientToScreen
        convert.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        convert.restype = wintypes.BOOL
        first, last = wintypes.POINT(q.left, q.top), wintypes.POINT(q.right, q.bottom)
        if convert(data.hwndCaret, ctypes.byref(first)) and convert(data.hwndCaret, ctypes.byref(last)):
            result["caret_screen_rect"] = [first.x, first.y, last.x, last.y]
    return result


def native_thread_snapshots(windows, limit=24):
    result, seen = [], set()
    for window in windows:
        tid = window.get("thread_id")
        if tid and tid not in seen and len(seen) < limit:
            seen.add(tid)
            result.append({"thread_id": tid, "window_hwnd": window["hwnd"],
                           "process_pid": window.get("process", {}).get("pid"),
                           "gui_thread": gui_thread_info(tid)})
    return result


def _view_parents(ui, control, limit=10):
    result = {}
    if control is None:
        return result
    try:
        # uiautomation exposes one configurable walker publicly. Its installed
        # COM client supplies all three standard read-only UIA view walkers.
        from uiautomation import uiautomation as implementation
        client = implementation._AutomationClient.instance().IUIAutomation
        for view in ("Raw", "Control", "Content"):
            walker = getattr(client, view + "ViewWalker")
            chain, current, seen = [], control.Element, set()
            for _ in range(limit):
                if not current:
                    break
                wrapper = ui.Control.CreateControlFromElement(current)
                info = control_info(wrapper)
                identity = tuple(info.get("runtime_id") or [])
                if identity and identity in seen:
                    break
                seen.add(identity)
                chain.append(info)
                current = walker.GetParentElement(current)
            result[view.lower()] = chain
    except Exception as exc:
        result["error"] = type(exc).__name__
    return result


def _composer_candidates(ui, window, node_limit=1200, seconds=4):
    result, count = {}, 0
    bounds = _safe(lambda: _rect(window))
    if not bounds:
        return [], {"error": "window bounds unavailable"}
    x, y, right, bottom = bounds
    width, height = right - x, bottom - y
    started = time.monotonic()
    truncated = False
    for control, depth in ui.WalkControl(window, maxDepth=45):
        count += 1
        if count > node_limit or time.monotonic() - started > seconds:
            truncated = True
            break
        try:
            if control.ControlTypeName != "EditControl" or control.IsOffscreen or not control.IsEnabled:
                continue
            rect = _rect(control)
            l, t, r, b = rect
            if not (l > x + width * .15 and t >= y + height * .78 and b <= bottom + 3
                    and r - l >= 100 and r > x + width * .65):
                continue
            result.setdefault(tuple(rect), []).append(control)
        except Exception:
            continue
    return list(result.items()), {"nodes_scanned": count, "truncated": truncated,
                                  "elapsed_seconds": round(time.monotonic() - started, 3)}


def assess_snapshot(data):
    """Classify observations without treating coarse UIA focus as safe input."""
    checks = []
    own = data.get("python_process", {}).get("integrity_rid")
    host = data.get("host", {}).get("process", {}).get("integrity_rid")
    checks.append({"check": "integrity", "result":
                   "lower_python_integrity" if own is not None and host is not None and own < host else
                   "no_lower_integrity_observed" if own is not None and host is not None else "inconclusive"})
    focused = data.get("uia_focus") or {}
    candidates = data.get("composers") or []
    ids = {tuple(c.get("runtime_id") or []) for group in candidates for c in group.get("controls", [])}
    ids.discard(())
    focus_id = tuple(focused.get("runtime_id") or [])
    checks.append({"check": "uia_focus_identity", "result":
                   "composer_identity_observed" if focus_id and focus_id in ids else
                   "outer_pane_focus_observed" if focused.get("type") == "PaneControl" else
                   "other_focus_observed" if focus_id else "inconclusive"})
    native = data.get("gui_thread", {})
    checks.append({"check": "native_focus", "result":
                   "focus_hwnd_observed" if native.get("hwndFocus") else "inconclusive"})
    checks.append({"check": "composer_inventory", "result":
                   "inconclusive_truncated_scan" if data.get("composer_scan", {}).get("truncated") else
                   "unique_geometry_observed" if len(candidates) == 1 else
                   "ambiguous_geometry_observed" if candidates else "not_observed"})
    after = data.get("uia_focus_after_scan") or {}
    after_id = tuple(after.get("runtime_id") or [])
    checks.append({"check": "focus_stability", "result":
                   "changed_during_scan" if focus_id and after_id and focus_id != after_id else
                   "same_identity_observed" if focus_id and after_id else "inconclusive"})
    hits = set()
    for group in candidates:
        hit = group.get("center_hit") or {}
        hits.add(tuple(hit.get("runtime_id") or []))
        for chain in group.get("center_hit_parents", {}).values():
            if isinstance(chain, list):
                hits.update(tuple(c.get("runtime_id") or []) for c in chain)
    hits.discard(())
    checks.append({"check": "composer_center_hit", "result":
                   "composer_identity_in_hit_ancestry" if hits & ids else
                   "different_identity_observed" if hits and ids else "inconclusive"})
    host_hwnd = data.get("host", {}).get("hwnd")
    focus_handles = {w.get("hwnd") for w in data.get("native_focus_hierarchy", [])}
    checks.append({"check": "native_focus_host_relationship", "result":
                   "host_in_parent_or_owner_chain" if host_hwnd and host_hwnd in focus_handles else "inconclusive"})
    checks.append({"check": "keyboard_delivery", "result": "not_tested_read_only"})
    return checks


def capture_snapshot(ui, gui, window=None, expected_rect=None):
    """Collect a bounded snapshot inside an already initialized UIA thread."""
    data = {"captured_utc": datetime.now(timezone.utc).isoformat(),
            "read_only": True, "python_process": process_info(os.getpid())}
    foreground = int(gui.GetForegroundWindow() or 0)
    data["foreground"] = native_window_info(gui, foreground)
    data["foreground_hierarchy"] = native_hierarchy(gui, foreground)
    data["gui_thread"] = gui_thread_info(data["foreground"].get("thread_id", 0))
    data["native_focus_hierarchy"] = native_hierarchy(gui, data["gui_thread"].get("hwndFocus", 0))
    data["dpi"] = dpi_info(foreground)
    focused = _safe(ui.GetFocusedControl)
    data["uia_focus"] = control_info(focused, patterns=True)
    data["uia_focus_parents"] = _view_parents(ui, focused)
    if window is not None:
        data["host"] = native_window_info(gui, window.NativeWindowHandle)
        host_tid = data["host"].get("thread_id")
        if host_tid and host_tid != data["foreground"].get("thread_id"):
            data["host_gui_thread"] = gui_thread_info(host_tid)
        data["host_process_ancestry"] = process_ancestry(data["host"].get("process", {}).get("pid"))
        data["native_children"] = []
        def child(hwnd, unused):
            if len(data["native_children"]) < 32:
                data["native_children"].append(native_window_info(gui, hwnd))
        _safe(lambda: gui.EnumChildWindows(window.NativeWindowHandle, child, None))
        data["native_gui_threads"] = native_thread_snapshots(
            [data["foreground"], data["host"]] + data["native_children"])
        candidates, data["composer_scan"] = _composer_candidates(ui, window)
        data["composers"] = []
        for rect, controls in candidates:
            item = {"rect": list(rect), "controls": [control_info(c, patterns=True) for c in controls[:8]]}
            point = ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
            hit = _safe(lambda: ui.ControlFromPoint(*point))
            item["center_hit"] = control_info(hit, patterns=True)
            item["center_hit_parents"] = _view_parents(ui, hit)
            item["center_native_hwnd"] = _safe(lambda: int(gui.WindowFromPoint(point) or 0))
            item["center_native_hierarchy"] = native_hierarchy(gui, item["center_native_hwnd"])
            data["composers"].append(item)
        if expected_rect is not None:
            data["expected_rect"] = list(expected_rect)
        # Refresh focus after the UIA reads to expose a changing/stale surface.
        data["uia_focus_after_scan"] = control_info(_safe(ui.GetFocusedControl))
    data["foreground_after_scan"] = int(gui.GetForegroundWindow() or 0)
    data["checks"] = assess_snapshot(data)
    return data


def collect_diagnostics():
    """Read-only standalone inventory, including absent-app diagnostics."""
    result = {"captured_utc": datetime.now(timezone.utc).isoformat(),
              "platform": platform.system(), "python_version": platform.python_version(),
              "read_only": True, "processes": [], "windows": [], "snapshots": []}
    if sys.platform != "win32":
        result["availability"] = "Windows required"
        return result
    try:
        import psutil
        import win32gui as gui
        import win32process
        import uiautomation as ui
        records = {}
        for proc in psutil.process_iter(["pid", "ppid", "name"]):
            try:
                info = proc.info
                name = (info.get("name") or "").casefold()
                if "whatsapp" in name or name == "msedgewebview2.exe":
                    records[info["pid"]] = {"pid": info["pid"], "parent_pid": info["ppid"], "name": info["name"]}
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        result["processes"] = list(records.values())[:96]
        handles = []
        def visit(hwnd, unused):
            try:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid in records and len(handles) < 48:
                    handles.append(hwnd)
            except Exception:
                pass
        gui.EnumWindows(visit, None)
        result["windows"] = [native_window_info(gui, h) for h in handles]
        # The WebView keyboard queue may differ from the foreground host's
        # thread. Query each inventoried native thread without attaching to it.
        result["native_gui_threads"] = native_thread_snapshots(result["windows"])
        hosts = [w["hwnd"] for w in result["windows"]
                 if "whatsapp" in w.get("process", {}).get("name", "").casefold() and w.get("visible")]
        with ui.UIAutomationInitializerInThread():
            if hosts:
                for hwnd in hosts[:2]:
                    result["snapshots"].append(capture_snapshot(ui, gui, ui.ControlFromHandle(hwnd)))
            else:
                result["snapshots"].append(capture_snapshot(ui, gui))
        result["availability"] = "visible WhatsApp host observed" if hosts else "no visible WhatsApp host observed"
    except Exception as exc:
        result["error"] = type(exc).__name__
    return result
