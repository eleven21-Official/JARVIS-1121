"""Refuse generic Desktop input aimed at a known WhatsApp process.

This checks native input targets without UIA, Qt, screenshots, or chat data.
Unknown ownership is left unchanged; this is a routing guard, not a sandbox.
"""
import sys


class WhatsAppInputBlocked(RuntimeError):
    """The dedicated WhatsApp tool must handle this input instead."""


def _is_whatsapp_pid(pid: int) -> bool:
    try:
        import psutil
        proc = psutil.Process(int(pid))
        seen = set()
        for _ in range(8):
            if proc is None or proc.pid in seen:
                return False
            seen.add(proc.pid)
            name = proc.name().casefold()
            if name in {"whatsapp.exe", "whatsapp.root.exe"}:
                return True
            # Other applications also embed WebView2. Follow only its own
            # process chain, and require a real WhatsApp parent at the end.
            if name != "msedgewebview2.exe":
                return False
            proc = proc.parent()
    except Exception:
        pass
    return False


def _target_pids(point=None, *, pointer=False) -> set[int]:
    if sys.platform != "win32":
        return set()
    try:
        import ctypes
        from ctypes import wintypes

        # Private API bindings do not change prototypes used by other modules.
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = wintypes.HWND
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        user32.GetCursorPos.restype = wintypes.BOOL
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        if pointer:
            if point is None:
                pos = wintypes.POINT()
                if not user32.GetCursorPos(ctypes.byref(pos)):
                    return set()
            else:
                pos = wintypes.POINT(int(point[0]), int(point[1]))
            hwnd = user32.WindowFromPoint(pos)
        else:
            hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return set()
        handles = {hwnd, user32.GetAncestor(hwnd, 2), user32.GetAncestor(hwnd, 3)}
        pids = set()
        for handle in handles:
            if handle:
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
                if pid.value:
                    pids.add(int(pid.value))
        return pids
    except Exception:
        return set()


def _refuse(pids):
    if any(_is_whatsapp_pid(pid) for pid in pids):
        raise WhatsAppInputBlocked(
            "Generic input to WhatsApp Desktop is blocked. Use whatsapp_message "
            "so the recipient and exact draft are verified; no further input was attempted.")


def require_safe_keyboard() -> None:
    _refuse(_target_pids())


def require_safe_pointer(x=None, y=None) -> None:
    point = (x, y) if x is not None and y is not None else None
    _refuse(_target_pids(point, pointer=True))
