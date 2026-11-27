"""Provider-side UIA discovery with one bulk metadata fetch per query.

The returned metadata is a point-in-time discovery snapshot, not authorization
to type or send. Callers must check live recipient, identity, draft and focus
before input. No control/reference cache persists across queries or requests.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import threading
import time
import uuid


_session = threading.local()
_PROJECT = Path(__file__).resolve().parents[1]


def _operations():
    # Lazy import keeps standalone diagnostic consumers independent of a voice
    # session; the operation module contains no GUI/COM initialization.
    from core import whatsapp_operations
    return whatsapp_operations


class QueryUnavailable(RuntimeError):
    """A complete targeted discovery snapshot could not be obtained."""

    def __init__(self, message, *, diagnostic=None):
        super().__init__(message)
        self.diagnostic = diagnostic


class QueryLimitExceeded(QueryUnavailable):
    """The complete result exceeds the caller's processing limit."""


class QueryThreadViolation(QueryUnavailable):
    """A query attempted to reuse a control from another thread/session."""


def _frame_path(filename):
    try:
        return Path(filename).resolve().relative_to(_PROJECT).as_posix()
    except (OSError, ValueError):
        return Path(filename).name


def _failure_metadata(exc, stage):
    """No exception messages, locals, source lines, control names or values."""
    chain, seen = [], set()
    current = exc
    while current is not None and id(current) not in seen and len(chain) < 5:
        seen.add(id(current))
        frames = []
        tb = current.__traceback__
        while tb is not None and len(frames) < 20:
            frames.append({'path':_frame_path(tb.tb_frame.f_code.co_filename),
                           'function':tb.tb_frame.f_code.co_name,'line':tb.tb_lineno})
            tb = tb.tb_next
        hresult = getattr(current, 'hresult', None)
        if not isinstance(hresult, int):
            hresult = None
        winerror = getattr(current, 'winerror', None)
        if not isinstance(winerror, int):
            winerror = None
        chain.append({'error_type':type(current).__name__, 'hresult':hresult, 'winerror':winerror,
                      'frames':frames})
        current = current.__cause__ or (current.__context__ if not current.__suppress_context__ else None)
    operation_id = None; owner_thread_id = None
    try:
        operation = _operations().current_operation()
        operation_id = operation.operation_id if operation is not None else None
        owner_thread_id = getattr(operation, 'owner_thread_id', None)
    except ImportError:
        pass
    try:
        from core import whatsapp_perf
        trace = whatsapp_perf.current()
        if operation_id is None:
            operation_id = trace.operation_id if trace is not None else None
    except Exception:
        pass
    deepest = next((item['frames'][-1] for item in reversed(chain) if item['frames']), None)
    return {'event':'uia_query_failure','captured_utc':datetime.now(timezone.utc).isoformat(),
            'perf_counter_s':time.perf_counter(),'pid':os.getpid(),'thread_id':threading.get_ident(),
            'operation_id':operation_id,'owner_thread_id':owner_thread_id,
            'query_stage':stage,'origin':deepest,'causes':chain}


def _record_failure(exc, stage):
    diagnostic = getattr(exc, 'diagnostic', None) or _failure_metadata(exc, stage)
    _session.last_failure = diagnostic
    try:
        print('[WhatsApp UIA] '+json.dumps(diagnostic, ensure_ascii=True), flush=True)
    except Exception:
        pass
    try:
        _operations().diagnostic_event('uia_query_failure',diagnostic)
    except Exception:
        pass
    return diagnostic


def record_query_failure(exc, stage='query_surface'):
    """Attach/log diagnostics for failures raised while selecting a query root."""
    if isinstance(exc, QueryUnavailable) and exc.diagnostic is not None:
        return exc.diagnostic
    diagnostic = _record_failure(exc,stage)
    if isinstance(exc, QueryUnavailable):
        exc.diagnostic = diagnostic
    return diagnostic


def last_query_failure():
    """Return this thread's sanitized last failure for its final tool result log."""
    return getattr(_session, 'last_failure', None)


@contextmanager
def query_session():
    """Keep a private query client in the current initialized COM apartment.

    Enter after UIAutomationInitializerInThread and exit before it uninitializes
    COM. No control references or COM clients leave the operation/session.
    """
    _operations().check_cancelled()
    depth = getattr(_session, 'depth', 0)
    if depth == 0:
        _session.token = uuid.uuid4().hex
        _session.client = None
        _session.last_failure = None
    _session.depth = depth + 1
    try:
        yield
    finally:
        _session.depth -= 1
        if _session.depth == 0:
            _session.client = None  # Release before the enclosing CoUninitialize.
            _session.token = None


def _create_client():
    import comtypes.client
    interface = comtypes.client.GetModule('UIAutomationCore.dll').IUIAutomation
    return comtypes.client.CreateObject('{ff48dba4-60ef-4201-aa87-54103eef594e}',interface=interface)


def _get_client():
    # The public wrapper lacks FindAllBuildCache. Its installed COM client
    # exposes that documented native API. The caller initializes COM/UIA on
    # this same worker thread, as it already does for normal UIA discovery.
    if getattr(_session, 'depth', 0):
        if _session.client is None:
            _session.client = _create_client()
        return _session.client
    # Preserve standalone read-only/legacy callers. The messaging dispatcher
    # uses query_session, so operation workers never share this legacy client.
    from uiautomation import uiautomation as implementation
    return implementation._AutomationClient.instance().IUIAutomation


def _check_owner(root):
    owner = getattr(root, '_jarvis_uia_owner_thread', None)
    if owner is not None and owner != threading.get_ident():
        raise QueryThreadViolation('UIA reference belongs to another thread; rediscovery required.')
    token = getattr(root, '_jarvis_uia_session', None)
    if token is not None and token != getattr(_session, 'token', None):
        raise QueryThreadViolation('UIA reference belongs to an expired query session; rediscovery required.')


def query_nodes(ui, root, kinds, limit=512, *, include_labels=True):
    """Return ``(live_control, rect, label, kind)`` discovery records.

    ``kinds`` is a nonempty iterable of UIA names such as ``EditControl``.
    The provider filters by control type; a single BuildCache call fetches
    requested metadata rather than making a remote call for every property of
    every node. Raw-view caching retains embedded WebView representations.

    Limits bound local result processing, not a provider's COM call duration.
    Oversize or unreadable snapshots fail closed rather than returning an
    apparently unique partial set. Full element references retain live reads
    and patterns for subsequent independent verification.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError('UIA result limit must be a positive integer.')
    if isinstance(kinds, str):
        kinds = (kinds,)
    kinds = tuple(dict.fromkeys(kinds))
    if not kinds:
        raise ValueError('Specify at least one UIA control type.')
    operations = _operations()
    operations.check_cancelled()
    stage = 'thread_ownership'
    try:
        _check_owner(root)
        stage = 'control_type_condition'
        kind_ids = {}
        for kind in kinds:
            if not isinstance(kind, str):
                raise ValueError('UIA control types must be names.')
            type_id = getattr(ui.ControlType, kind)
            if type_id not in ui.ControlConstructors:
                raise ValueError('Unsupported UIA control type.')
            kind_ids[type_id] = kind
        stage = 'client_creation'
        client = _get_client()
        stage = 'control_type_condition'
        conditions = [client.CreatePropertyCondition(ui.PropertyId.ControlTypeProperty, type_id)
                      for type_id in kind_ids]
        condition = conditions[0]
        for alternative in conditions[1:]:
            condition = client.CreateOrCondition(condition, alternative)
        stage = 'cache_request'
        request = client.CreateCacheRequest()
        request.TreeScope = 1                    # TreeScope_Element
        request.TreeFilter = client.RawViewCondition
        request.AutomationElementMode = 1        # AutomationElementMode_Full
        properties = [ui.PropertyId.ControlTypeProperty,
                      ui.PropertyId.BoundingRectangleProperty,
                      ui.PropertyId.IsOffscreenProperty,
                      ui.PropertyId.IsEnabledProperty]
        if include_labels:
            properties.append(ui.PropertyId.NameProperty)
        for property_id in properties:
            request.AddProperty(property_id)
        stage = 'FindAllBuildCache'
        array = root.Element.FindAllBuildCache(4, condition, request)  # Descendants
        operations.check_cancelled()
        stage = 'result_length'
        count = int(array.Length)
        if count < 0:
            raise QueryUnavailable('UIA returned an invalid result length.')
        if count > limit:
            raise QueryLimitExceeded(f'Targeted UIA results exceed limit {limit}; no partial results accepted.')
        records = []
        for index in range(count):
            operations.check_cancelled()
            stage = 'cached_element_metadata'
            element = array.GetElement(index)
            type_id = int(element.CachedControlType)
            if type_id not in kind_ids:
                raise QueryUnavailable('UIA returned a control outside the requested type set.')
            # Read cached properties directly. CreateControlFromElement would
            # make another CurrentControlType cross-process call per result.
            q = element.CachedBoundingRectangle
            rect = (int(q.left), int(q.top), int(q.right), int(q.bottom))
            offscreen = bool(element.CachedIsOffscreen)
            enabled = bool(element.CachedIsEnabled)
            label = element.CachedName if include_labels else ''
            if include_labels and label is not None and not isinstance(label, str):
                raise QueryUnavailable('UIA returned invalid name metadata.')
            if offscreen or not enabled or rect[2] <= rect[0] or rect[3] <= rect[1]:
                continue
            stage = 'control_wrapper'
            control = ui.ControlConstructors[type_id](element=element)
            control._jarvis_uia_owner_thread = threading.get_ident()
            control._jarvis_uia_session = getattr(_session, 'token', None)
            records.append((control, rect, (label or '').strip().casefold(), kind_ids[type_id]))
        return records
    except QueryUnavailable as exc:
        if exc.diagnostic is None:
            exc.diagnostic = _record_failure(exc, stage)
        raise
    except Exception as exc:
        if isinstance(exc, operations.OperationCancelled):
            raise
        # Exception text may contain provider data; expose only its type.
        wrapped = QueryUnavailable('Targeted UIA query unavailable: ' + type(exc).__name__)
        try:
            raise wrapped from exc
        except QueryUnavailable:
            wrapped.diagnostic = _record_failure(wrapped, stage)
            raise
