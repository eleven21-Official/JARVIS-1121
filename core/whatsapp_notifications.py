"""Phase 05: read-only, opt-in Windows toast monitoring. No sending or AI calls."""
from __future__ import annotations
import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass
import hashlib
import json
import platform
import threading
import time
import traceback
from pathlib import Path

POLL_SECONDS = 3.0
MAX_SEEN = 4096
MAX_PREVIEWS = 50
_LOG_LOCK = threading.Lock()


def _exception_metadata(exc):
    """Trace locations only: exception messages/locals may contain private text."""
    return {'error': type(exc).__name__, 'traceback': [
        f'{Path(frame.filename).name}:{frame.lineno}:{frame.name}'
        for frame in traceback.extract_tb(exc.__traceback__)]}


def _diagnostic(event, **fields):
    row = {'ts': time.time(), 'perf_counter': time.perf_counter(),
           'thread_id': threading.get_ident(), 'event': event, **fields}
    line = json.dumps(row, ensure_ascii=True)
    print('[WhatsApp Monitor] ' + line, flush=True)
    try:
        with _LOG_LOCK:
            path = Path(__file__).resolve().parent.parent / 'diagnostics' / 'whatsapp_notifications.jsonl'
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('a', encoding='utf-8') as stream:
                stream.write(line + '\n')
    except Exception as exc:
        print('[WhatsApp Monitor] diagnostic sink failed: ' + type(exc).__name__, flush=True)
    return line

@dataclass(frozen=True)
class Preview:
    identity: tuple[str, str, str]
    sender: str
    message: str
    ambiguous: bool


def parse_toast(n):
    """Extract preview, not a verified conversation identity or complete message."""
    info = n.app_info
    name = str(info.display_info.display_name).strip().casefold()
    if name not in ('whatsapp', 'whatsapp beta'):
        return None
    # App display name alone is not a trusted recipient identity.
    app_id = str(getattr(info, 'app_user_model_id', '') or '')
    visual = n.notification.visual
    bindings = list(visual.bindings)
    if not bindings:
        return None
    # Same WinRT surface used by the supplied reference; prefer ToastGeneric.
    binding = next((b for b in bindings if str(getattr(b, 'template', '')).casefold() == 'toastgeneric'), bindings[0])
    texts = [str(t.text or '').strip() for t in binding.get_text_elements()]
    texts = [t for t in texts if t]
    if not texts:
        return None
    # Multi-line/group/summary notifications are previews, never send targets.
    sender = texts[0][:200] if len(texts) >= 2 else 'Unknown sender'
    message = '\n'.join(texts[1:] if len(texts) >= 2 else texts)[:1500]
    created = str(getattr(n, 'creation_time', '') or '')
    fingerprint = hashlib.sha256(repr((created, texts)).encode('utf-8')).hexdigest()
    return Preview((app_id, str(n.id), fingerprint), sender, message,
                   len(bindings) != 1 or len(texts) != 2 or sender.casefold() in ('whatsapp', 'whatsapp beta'))


class WindowsSource:
    def __init__(self):
        self.diagnostic = _diagnostic
        self._last_parse_issues = None

    async def open(self):
        if platform.system() != 'Windows':
            raise RuntimeError('WindowsRequired')
        from winsdk.windows.ui.notifications.management import UserNotificationListener, UserNotificationListenerAccessStatus
        self.listener = UserNotificationListener.current
        self.allowed = UserNotificationListenerAccessStatus.ALLOWED
        if self.listener.get_access_status() != self.allowed:
            raise PermissionError('NotificationAccessNotAllowed')

    async def read(self):
        from winsdk.windows.ui.notifications import NotificationKinds
        if self.listener.get_access_status() != self.allowed:
            raise PermissionError('NotificationAccessNotAllowed')
        notifications = await self.listener.get_notifications_async(NotificationKinds.TOAST)
        rows = []
        scanned = ignored = unusable = 0
        errors = []
        for n in notifications:
            scanned += 1
            try:
                p = parse_toast(n)
                if p:
                    rows.append(p)
                elif str(n.app_info.display_info.display_name).strip().casefold() in ('whatsapp', 'whatsapp beta'):
                    unusable += 1
                else:
                    ignored += 1
            except Exception as exc:
                # A malformed toast must not prevent other toasts being read.
                errors.append(_exception_metadata(exc))
        # Unchanged malformed notifications remain visible across polls. Log a
        # changed issue batch (and recovery), rather than repeating it each poll.
        issues = (unusable, tuple((e['error'], tuple(e['traceback'])) for e in errors))
        if issues != self._last_parse_issues and (unusable or errors or self._last_parse_issues is not None):
            self.diagnostic('toast_parse_batch', scanned=scanned, previews=len(rows),
                            ignored=ignored, unusable_layout=unusable,
                            parse_errors=len(errors), failures=errors[:10])
        self._last_parse_issues = issues
        return rows


class Monitor:
    def __init__(self, source_factory=WindowsSource, interval=POLL_SECONDS):
        self.source_factory = source_factory
        self.interval = interval
        self.lock = threading.RLock()
        self.thread = None
        self.stop_event = threading.Event()
        self.state = 'off'
        self.error = ''
        self.previews = deque(maxlen=MAX_PREVIEWS)
        self.seen = OrderedDict()
        self.count = 0
        self.pending = 0
        self.voice = False
        self.last_voice = 0.0
        self.player = None
        self._last_batch = None

    def _log(self, event, **fields):
        line = _diagnostic(event, **fields)
        try:
            if callable(getattr(self.player, 'write_log', None)):
                self.player.write_log('SYS: WhatsApp monitor ' + event + ': ' +
                                      json.dumps(fields, ensure_ascii=True))
        except Exception:
            # UI reporting cannot stop notification monitoring.
            pass
        return line

    def start(self, player=None):
        with self.lock:
            if player is not None:
                self.player = player
            if self.thread and self.thread.is_alive():
                return self.status()
            self.stop_event = threading.Event()
            self.previews.clear(); self.seen.clear()
            self.count = self.pending = 0
            self.last_voice = 0.0
            self.voice = False
            self._last_batch = None
            self.state, self.error = 'starting', ''
            self._log('monitor_start_requested')
            self.thread = threading.Thread(target=self._worker, args=(player,),
                                           name='whatsapp-notifications', daemon=True)
            self.thread.start()
            return 'Monitoring starting; check status for permission and baseline result. Auto-reply remains off until separately approved.'

    def stop(self, timeout=0.2):
        with self.lock:
            self.stop_event.set()
            self.pending = 0; self.voice = False
            self.previews.clear(); self.seen.clear(); self.count = 0
            thread = self.thread
            self.state = 'stopping' if thread and thread.is_alive() else 'off'
        self._log('monitor_stop_requested', worker_alive=bool(thread and thread.is_alive()))
        if self is MONITOR:
            from core.whatsapp_auto_reply import AUTO
            AUTO.disable()
        if thread and thread is not threading.current_thread():
            thread.join(timeout)
        with self.lock:
            if not thread or not thread.is_alive():
                self.state = 'off'
            return self.status()

    def status(self):
        with self.lock:
            return (f'WhatsApp notification monitoring: {self.state}; new previews: {self.count}; '
                    f'voice alerts: {"on" if self.voice else "off"}; fixed auto-reply status via whatsapp_auto_reply.'
                    + (f' Error: {self.error}.' if self.error else ''))

    def set_voice(self, enabled):
        with self.lock:
            if self.state != 'running':
                return 'Start notification monitoring and confirm running status first.'
            self.voice = enabled
            self.pending = 0
            return 'Generic voice alerts ' + ('enabled.' if enabled else 'disabled.')

    def has_voice_pending(self):
        with self.lock:
            return self.state == 'running' and self.voice and self.pending > 0

    def take_voice_alert(self):
        with self.lock:
            now = time.monotonic()
            if self.state != 'running' or not self.voice or not self.pending or now-self.last_voice < 15:
                return False
            self.pending = 0
            self.last_voice = now
            return True

    def _remember(self, rows, baseline=False):
        with self.lock:
            if self.stop_event.is_set():
                return 0
            count = 0
            duplicates = learned = 0
            fresh = []
            observed_at = time.monotonic()
            if len(rows) > MAX_SEEN:
                raise RuntimeError("NotificationSnapshotTooLarge")
            signature = (len(rows), frozenset(p.identity for p in rows))
            for p in rows:
                if p.identity in self.seen:
                    self.seen.move_to_end(p.identity)
                    duplicates += 1
                    continue
                self.seen[p.identity] = None
                learned += 1
                if len(self.seen) > MAX_SEEN:
                    self.seen.popitem(last=False)
                if not baseline:
                    self.previews.append(p)
                    fresh.append(p)
                    count += 1
            self.count += count
            if self.voice:
                self.pending += count
            phase = 'baseline' if baseline else 'fresh' if count else 'duplicate' if rows else 'empty'
            batch = (signature, phase)
            changed = batch != self._last_batch
            self._last_batch = batch
        if baseline:
            self._log('notification_baseline', snapshot=len(rows), baselined=learned,
                      duplicate=duplicates, auto_reply_forwarded=0)
        elif fresh:
            self._log('fresh_notification_admission', snapshot=len(rows), fresh=count,
                      duplicate=duplicates, ambiguous=sum(bool(p.ambiguous) for p in fresh),
                      auto_reply_offer=bool(self is MONITOR))
        elif changed:
            self._log('duplicate_notification_batch' if rows else 'empty_notification_batch',
                      snapshot=len(rows), duplicate=duplicates, fresh=0)
        if not baseline and self is MONITOR:
            from core.whatsapp_auto_reply import AUTO
            AUTO.offer(fresh, observed_at=observed_at)
        return count

    def show(self, player):
        with self.lock:
            rows = list(self.previews)[-10:]
        if not rows:
            return 'No new notification previews captured in this monitoring session.'
        if not callable(getattr(player, 'show_content', None)):
            return 'Local preview panel unavailable. No message contents returned to the model.'
        lines = ['Notification previews only; may be truncated, grouped, or incomplete.']
        for p in reversed(rows):
            lines.append(f'Sender preview: {p.sender}\nMessage preview: {p.message}' +
                         ('\nLayout ambiguous' if p.ambiguous else ''))
        player.show_content('WhatsApp notification previews', '\n\n'.join(lines)[:4000])
        return f'Showed up to {len(rows)} recent notification previews in the local content panel. No message contents were sent to the model.'

    async def _poll(self, player):
        source = self.source_factory()
        if isinstance(source, WindowsSource):
            source.diagnostic = self._log
        await asyncio.wait_for(source.open(), timeout=10)
        rows = await asyncio.wait_for(source.read(), timeout=10)
        self._remember(rows, baseline=True)
        with self.lock:
            if self.stop_event.is_set():
                return
            self.state = 'running'
        self._log('monitor_running', existing_toasts_baselined=True)
        while not self.stop_event.is_set():
            await asyncio.sleep(self.interval)
            if self.stop_event.is_set():
                break
            if self is MONITOR:
                from memory.config_manager import get_plugin_enabled
                if not get_plugin_enabled('whatsapp_monitor'):
                    self._log('monitor_plugin_disabled')
                    self.stop()
                    break
            rows = await asyncio.wait_for(source.read(), timeout=10)
            self._remember(rows)

    def _worker(self, player):
        try:
            asyncio.run(self._poll(player))
        except Exception as exc:
            with self.lock:
                if not self.stop_event.is_set():
                    self.state = 'error'
                    self.error = type(exc).__name__
                    self.pending = 0; self.voice = False
                    self._log('monitor_failed', **_exception_metadata(exc))
        finally:
            if self is MONITOR:
                from core.whatsapp_auto_reply import AUTO
                AUTO.disable()
            with self.lock:
                if self.stop_event.is_set():
                    self.state = 'off'
                self.pending = 0; self.voice = False
            self._log('monitor_worker_completed', state=self.state)

MONITOR = Monitor()
