"""Opt-in, content-free WhatsApp timings using the monotonic performance clock."""
from contextlib import contextmanager
from contextvars import ContextVar
import functools
import json
import os
from pathlib import Path
import threading
import time
import uuid

_active = ContextVar('whatsapp_perf', default=None)
_stack = ContextVar('whatsapp_perf_stack', default=())
_file_lock = threading.Lock()


def enabled():
    return bool(os.environ.get('JARVIS_WHATSAPP_PERF_LOG'))


def current():
    return _active.get()


class Trace:
    def __init__(self, source, operation_id=None):
        self.source = source
        self.operation_id = operation_id or uuid.uuid4().hex[:12]
        self.origin = time.perf_counter()
        self.records = []
        self.lock = threading.Lock()
        self.path = os.environ.get('JARVIS_WHATSAPP_PERF_LOG')

    @contextmanager
    def activate(self):
        token = _active.set(self)
        stack_token = _stack.set(())
        try:
            yield self
        finally:
            _stack.reset(stack_token)
            _active.reset(token)

    def event(self, stage, **facts):
        record = {'operation_id': self.operation_id, 'source': self.source,
                  'stage': stage, 'at_s': time.perf_counter()-self.origin,
                  'pid': os.getpid(), 'thread_id': threading.get_ident()}
        # Call sites may pass numeric observations only; never serialize tool
        # arguments, message/name/phone text, model responses or exceptions.
        record.update({k: v for k, v in facts.items() if isinstance(v, (int, float, bool))})
        with self.lock:
            self.records.append(record)
        if self.path:
            try:
                path = Path(self.path)
                with _file_lock:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open('a', encoding='utf-8') as stream:
                        stream.write(json.dumps(record, ensure_ascii=True)+'\n')
            except OSError:
                pass  # Profiling must never change whether an action runs.
        return record

    @contextmanager
    def span(self, stage):
        frame = {'start': time.perf_counter(), 'children': 0.0}
        parents = _stack.get()
        token = _stack.set(parents+(frame,))
        failed = False
        try:
            yield
        except BaseException:
            failed = True
            raise
        finally:
            duration = time.perf_counter()-frame['start']
            _stack.reset(token)
            if parents:
                parents[-1]['children'] += duration
            self.event(stage, duration_s=duration,
                       self_s=max(0.0,duration-frame['children']), failed=failed)

    def summary(self):
        groups = {}
        with self.lock:
            records = list(self.records)
        for record in records:
            if 'duration_s' not in record:
                continue
            row = groups.setdefault(record['stage'], {'calls':0, 'total_s':0., 'self_s':0., 'max_s':0.})
            row['calls'] += 1
            row['total_s'] += record['duration_s']
            row['self_s'] += record['self_s']
            row['max_s'] = max(row['max_s'], record['duration_s'])
        return {'operation_id': self.operation_id, 'elapsed_s': time.perf_counter()-self.origin,
                'stages':groups, 'events':records,
                'timing_note':'Nested stage totals overlap; self_s excludes nested spans. Not speech recognition server timing.'}


def event(stage, **facts):
    trace = current()
    if trace is not None:
        return trace.event(stage, **facts)


@contextmanager
def span(stage):
    trace = current()
    if trace is None:
        yield
    else:
        with trace.span(stage):
            yield


@contextmanager
def traced(source, operation_id=None):
    trace = current()
    if trace is not None:
        yield trace
    elif enabled():
        trace = Trace(source, operation_id)
        with trace.activate():
            yield trace
    else:
        yield None


def measure(stage):
    def decorate(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            if current() is None:
                return fn(*args, **kwargs)
            label=stage(*args,**kwargs) if callable(stage) else stage
            with span(label):
                return fn(*args, **kwargs)
        return wrapped
    return decorate
