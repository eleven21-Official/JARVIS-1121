"""Windows WhatsApp draft and explicit-request UI send. No background monitoring."""
import os
import re
import sys
import time
import threading
import json
from pathlib import Path
from urllib.parse import urlencode, quote
from core import outcome

_LOCK = threading.Lock()


def normalize_phone(value):
    if not isinstance(value, str) or not value.strip().startswith('+'):
        raise ValueError('Provide the complete international phone number starting with +.')
    s = value.strip()
    if not re.fullmatch(r'\+[0-9 ()-]+', s):
        raise ValueError('Invalid phone number; no names or other characters allowed.')
    digits = re.sub(r'\D', '', s)
    if not re.fullmatch(r'[1-9][0-9]{7,14}', digits):
        raise ValueError('Use 8 to 15 digits including the country code.')
    return digits


def draft_uri(phone, message):
    digits = normalize_phone(phone)
    if not isinstance(message, str) or not message.strip() or len(message) > 2000 or '\x00' in message:
        raise ValueError('Provide a non-empty text message of at most 2000 characters.')
    return 'whatsapp://send?' + urlencode({'phone': digits, 'text': message}, quote_via=quote)


def _self_number():
    # Owner-only setting outside the checkout: never publish with the source.
    try:
        p = Path(os.environ['LOCALAPPDATA']) / 'JarvisWhatsApp' / 'phase3.json'
        return normalize_phone(json.loads(p.read_text(encoding='utf-8'))['self_phone'])
    except Exception:
        return None


def _rect(c):
    r = c.BoundingRectangle
    return (r.left, r.top, r.right, r.bottom)


def _nodes(ui, win):
    # The observed WebView2 tree is 26 levels deep and duplicates controls.
    for i, (c, depth) in enumerate(ui.WalkControl(win, maxDepth=45)):
        if i >= 3000:
            break
        try:
            if c.IsOffscreen or not c.IsEnabled:
                continue
            r = _rect(c)
            if r[2] > r[0] and r[3] > r[1]:
                yield c, r, (c.Name or '').strip().casefold(), c.ControlTypeName
        except Exception:
            continue


def _self_header(ui, win):
    # Observed self-chat: full name on ButtonControl, subtitle inside its bounds.
    # Do not match the self-chat entry in the left-hand chat list.
    try:
        x, y, right, bottom = _rect(win)
        w, h = right-x, bottom-y
        if w < 350 or h < 300:
            return False
        titles, subtitles = set(), set()
        for c, r, name, kind in _nodes(ui, win):
            if not (y <= r[1] <= y + min(140, h*.24) and r[3] <= y+min(175,h*.3)):
                continue
            if kind == 'ButtonControl' and name.endswith(' (you)') and r[0] > x+w*.15:
                titles.add(r)
            if kind == 'TextControl' and name == 'message yourself':
                subtitles.add(r)
        pairs = {(t,s) for t in titles for s in subtitles
                 if t[0] <= s[0] < s[2] <= t[2] and t[1] <= s[1] < s[3] <= t[3]}
        return len(pairs) == 1
    except Exception:
        return False


def _named_header(ui, win, expected_name):
    # Exact accessible chat-header button name, not sidebar search results.
    x,y,right,bottom = _rect(win)
    w,h = right-x,bottom-y
    expected = expected_name.strip().casefold()
    matches = set()
    for c,r,label,kind in _nodes(ui,win):
        if kind != 'ButtonControl' or label != expected:
            continue
        if r[0] > x+w*.15 and r[1] >= y and r[3] <= y+min(175,h*.3) and r[2]-r[0] >= w*.25:
            matches.add(r)
    return len(matches) == 1


def _recipient_verified(ui, win, digits, expected_name=None):
    if expected_name is not None:
        return digits != _self_number() and _named_header(ui, win, expected_name)
    if _phone_visible_in_header(ui, win, digits):
        return True
    return digits == _self_number() and _self_header(ui, win)


def _find_ready(ui, ps, digits, message, timeout=9, expected_name=None):
    deadline = time.monotonic() + timeout
    reason = 'window not uniquely detected'
    while True:
        win = _one_window(ui, ps)
        if win is not None:
            if _recipient_verified(ui, win, digits, expected_name):
                composer, button = _controls(ui, win, message)
                if composer is not None and button is not None:
                    return win, composer, button, 'ready'
                reason = 'exact composer text or unique accessible Send button not detected'
            else:
                reason = 'recipient header not verified'
        if time.monotonic() >= deadline:
            return None, None, None, reason
        time.sleep(.3)


def _one_window(ui, ps):
    candidates = []
    for win in ui.GetRootControl().GetChildren():
        try:
            name = ps.Process(win.ProcessId).name().lower()
            if 'whatsapp' in name and win.NativeWindowHandle and not win.IsOffscreen:
                candidates.append(win)
        except Exception:
            continue
    return candidates[0] if len(candidates) == 1 else None


def _values(control):
    # ValuePattern may return an empty string even when TextPattern has text.
    values = []
    for getter, reader in (
        ('GetValuePattern', lambda p: p.Value),
        ('GetTextPattern', lambda p: p.DocumentRange.GetText(-1)),
        ('GetLegacyIAccessiblePattern', lambda p: p.Value),
    ):
        try:
            p = getattr(control, getter)()
            if p is not None:
                value = reader(p)
                if isinstance(value, str):
                    values.append(value.replace('\r\n','\n').rstrip('\r\n'))
        except Exception:
            pass
    return values


def _read_value(control):
    values = _values(control)
    return next((v for v in values if v), values[0] if values else None)


def _controls(ui, win, text):
    # Match only the edit adjacent to a unique accessible Send button in the
    # bottom chat row. Duplicate accessibility representations share bounds.
    x,y,right,bottom = _rect(win)
    w,h=right-x,bottom-y
    edits, buttons = {}, {}
    for c,r,label,kind in _nodes(ui,win):
        if r[1] < y+h*.78 or r[3] > bottom+3:
            continue
        if kind == 'EditControl' and r[0] > x+w*.15:
            edits.setdefault(r,[]).append(c)
        if kind == 'ButtonControl' and label in ('send','send message') and r[0] > x+w*.65:
            try:
                if c.GetInvokePattern() is not None:
                    buttons.setdefault(r,c)
            except Exception:
                pass
    if len(buttons)!=1:
        print('[WhatsApp Verified Fix] unique Send geometry count='+str(len(buttons)))
        return None,None
    br,button=next(iter(buttons.items()))
    adjacent={r:cs for r,cs in edits.items() if 0 <= br[0]-r[2] <= 100
              and max(r[1],br[1]) < min(r[3],br[3])}
    if len(adjacent)!=1:
        print('[WhatsApp Verified Fix] adjacent Edit geometry count='+str(len(adjacent)))
        return None,None
    expected=text.replace('\r\n','\n').rstrip('\r\n')
    cs=next(iter(adjacent.values()))
    for c in cs:
        vals=_values(c)
        # Reject conflicting non-empty values, not merely missing labels.
        nonempty={v for v in vals if v}
        if nonempty == {expected}:
            return c,button
    print('[WhatsApp Verified Fix] composer found, exact text not verified; value lengths='+str([len(v) for c in cs for v in _values(c)]))
    return None,None


def _phone_visible_in_header(ui, win, digits):
    # A contact list or message body can also contain a phone number. Require a
    # named header/toolbar ancestor, and exact phone-number text. Fail closed.
    for c, depth in ui.WalkControl(win, maxDepth=12):
        try:
            if c.IsOffscreen or c.ControlTypeName not in ('TextControl', 'ButtonControl', 'HeaderItemControl'):
                continue
            name = (c.Name or '').strip()
            if not re.fullmatch(r'\+?[0-9 ()-]+', name) or re.sub(r'\D', '', name) != digits:
                continue
            parent = c.GetParentControl()
            for _ in range(4):
                if parent is None:
                    break
                if parent.ControlTypeName in ('HeaderControl', 'ToolBarControl') or (parent.Name or '').strip().lower() in ('chat header', 'conversation header', 'chat info'):
                    return True
                parent = parent.GetParentControl()
        except Exception:
            continue
    return False


def resolve_target(target, phone=None):
    if target == 'self':
        if phone not in (None, ''):
            raise ValueError('Self target must not include a phone number. Use target=self only.')
        digits = _self_number()
        if not digits:
            raise ValueError('Own WhatsApp number not configured. Run the installer to set it.')
        return '+' + digits
    if target != 'phone':
        raise ValueError('Choose self or phone. Do not guess a recipient.')
    digits = normalize_phone(phone)
    if digits == '919876543210':
        raise ValueError('Example number blocked. Ask for the actual recipient number or use target=self for the owner.')
    return '+' + digits


def _same_foreground_window(gui, hwnd, get_root):
    # GA_ROOT follows parent windows only, never owner relationships.
    fg = int(gui.GetForegroundWindow() or 0)
    hwnd = int(hwnd or 0)
    if not fg or not hwnd or not gui.IsWindow(fg) or not gui.IsWindow(hwnd):
        return False
    a, b = int(get_root(fg) or 0), int(get_root(hwnd) or 0)
    return fg == hwnd or (a != 0 and a == b)


def _native_root(hwnd):
    import ctypes
    from ctypes import wintypes
    f = ctypes.WinDLL('user32', use_last_error=True).GetAncestor
    f.argtypes = [wintypes.HWND, wintypes.UINT]
    f.restype = wintypes.HWND
    return f(hwnd, 2)  # GA_ROOT


def _wait_for_foreground(gui, hwnd, timeout=8):
    hwnd = int(hwnd or 0)
    if not hwnd or not gui.IsWindow(hwnd):
        return False
    if _same_foreground_window(gui, hwnd, _native_root):
        return True
    root = int(_native_root(hwnd) or 0)
    print(f'[WhatsApp Focus Fix] foreground={gui.GetForegroundWindow()} candidate={hwnd} root={root}', flush=True)
    if root and gui.IsWindow(root):
        try:
            gui.SetForegroundWindow(root)
        except Exception as e:
            print('[WhatsApp Focus Fix] Windows focus request refused: '+type(e).__name__, flush=True)
    print('[WhatsApp Focus Fix] If needed, switch to the verified WhatsApp window now.', flush=True)
    deadline = time.monotonic()+timeout
    while time.monotonic() < deadline:
        if _same_foreground_window(gui, hwnd, _native_root):
            return True
        time.sleep(.15)
    return _same_foreground_window(gui, hwnd, _native_root)


def dispatch(phone, message, send=False, expected_name=None):
    action = 'whatsapp_message'
    try:
        uri = draft_uri(phone, message)
        digits = normalize_phone(phone)
    except ValueError as e:
        return outcome.failed(action, str(e))
    if sys.platform != 'win32':
        return outcome.failed(action, 'This phase supports Windows Desktop only.')
    if not _LOCK.acquire(blocking=False):
        return outcome.failed(action, 'Another WhatsApp request is in progress.')
    try:
        from core.whatsapp_operations import check_cancelled
        check_cancelled()
        os.startfile(uri)
        if not send:
            return outcome.unverified(action, 'Requested WhatsApp to open a draft. Verify the chat and text on screen. No send action was requested.', sent=False)
        import uiautomation as ui
        import psutil as ps
        with ui.UIAutomationInitializerInThread():
            win, composer, button, reason = _find_ready(ui, ps, digits, message, expected_name=expected_name)
            if win is None:
                print('[WhatsApp Hotfix] BLOCKED: ' + reason)
                return outcome.unverified(action, 'Draft requested, but ' + reason + '. No automated send attempted. Inspect the draft; do not bypass verification with desktop controls.', sent=False)
            import win32gui
            if not _wait_for_foreground(win32gui, win.NativeWindowHandle):
                return outcome.failed(action, 'Verified WhatsApp window did not gain foreground focus. No send attempted.', sent=False)
            # After any focus change re-read the recipient, draft, and button.
            win, composer, button, reason = _find_ready(ui, ps, digits, message, timeout=0, expected_name=expected_name)
            if win is None:
                print('[WhatsApp Focus Fix] BLOCKED before send: ' + reason)
                return outcome.failed(action, 'Verification changed before send. No send attempted.', sent=False)
            try:
                pattern = button.GetInvokePattern()
            except Exception:
                pattern = None
            if pattern is None:
                return outcome.failed(action, 'Send button has no accessible Invoke pattern. Send manually if correct.', sent=False)
            if not _same_foreground_window(win32gui, win.NativeWindowHandle, _native_root):
                return outcome.failed(action, 'Foreground changed after verification. No send attempted.', sent=False)
            try:
                check_cancelled()
                print('[WhatsApp Verified Fix] Verified target and composer; invoking Send once.')
                pattern.Invoke()
            except Exception:
                return outcome.unverified(action, 'Send invocation raised an error. Check chat manually before retrying; no automatic retry.', sent='unknown')
            time.sleep(1)
            try:
                emptied = _read_value(composer) == ''
            except Exception:
                emptied = False
            print('[WhatsApp Hotfix] Send invoked; composer_empty=' + str(emptied))
            return outcome.unverified(action, 'Send invoked once; composer empty. Delivery not independently confirmed.' if emptied else 'Send invoked once; composer not confirmed empty. Check the outgoing message in WhatsApp before retrying.', composer_empty=emptied, delivery_verified=False)
    except Exception as exc:
        return outcome.unverified(action, 'WhatsApp operation could not be confirmed: ' + type(exc).__name__ + '. Check the app; no automatic retry.')
    finally:
        _LOCK.release()
