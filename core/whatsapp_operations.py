"""Admission, completion and cooperative cancellation for Desktop messaging.

Only metadata is journalled. Parameters are fingerprinted with a process-local
secret and never written. The lease covers CLI and voice plugin entry points;
the original dispatcher lock remains an independent final defense.
"""
from concurrent.futures import Future, TimeoutError
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import shlex
import os
from pathlib import Path
import tempfile
import threading
import time
import uuid

from core import whatsapp_perf as perf

_request = ContextVar('whatsapp_request', default=None)
_operation = ContextVar('whatsapp_operation', default=None)
_journal_lock = threading.Lock()


class OperationCancelled(RuntimeError):
    pass


class OperationThreadViolation(RuntimeError):
    pass


@contextmanager
def request_context(session_id, request_id, user_turn, delivery='tool', cancel_event=None):
    token = _request.set({'session_id':str(session_id), 'request_id':str(request_id),
                          'user_turn':str(user_turn), 'delivery':delivery,
                          'cancel_event':cancel_event})
    try:
        yield
    finally:
        _request.reset(token)


def current_operation():
    return _operation.get()


def _journal(operation, stage, **facts):
    row = {'timestamp_utc':datetime.now(timezone.utc).isoformat(),
           'perf_counter':time.perf_counter(), 'pid':os.getpid(),
           'thread_id':threading.get_ident(), 'event':stage}
    if operation is not None:
        row['operation_id'] = operation.operation_id
        row['owner_thread_id'] = operation.owner_thread_id
    row.update({k:v for k,v in facts.items() if isinstance(v,(int,float,bool))})
    row.update({k:v for k,v in facts.items() if k in ('result_status','sent','send_invoked') and isinstance(v,str)})
    path = Path(os.environ.get('JARVIS_WHATSAPP_OPERATION_LOG') or
                (Path(__file__).resolve().parents[1]/'diagnostics/whatsapp_operations.jsonl'))
    try:
        with _journal_lock:
            path.parent.mkdir(parents=True,exist_ok=True)
            with path.open('a',encoding='utf-8') as stream:
                stream.write(json.dumps(row)+'\n')
    except OSError:
        pass
    perf.event(stage,**facts)


def record_event(stage, **facts):
    _journal(current_operation(),stage,**facts)


def diagnostic_event(stage, metadata):
    # Query diagnostics already exclude provider strings and locals. Keep a
    # separate allowlist here rather than accepting arbitrary tool parameters.
    allowed = {'origin','function','module','line','hresult','exception_type',
               'cause_type','frames','stage','thread_id','owner_thread_id','session_id',
               'causes','query_stage','captured_utc','perf_counter_s','operation_id','pid'}
    clean = {k:v for k,v in metadata.items() if k in allowed}
    op=current_operation()
    row={'timestamp_utc':datetime.now(timezone.utc).isoformat(),
         'perf_counter':time.perf_counter(),'pid':os.getpid(),
         'thread_id':threading.get_ident(),'operation_id':op.operation_id if op else None,
         'event':stage,'diagnostic':clean}
    path=Path(__file__).resolve().parents[1]/'diagnostics/whatsapp_query_failures.jsonl'
    try:
        with _journal_lock:
            path.parent.mkdir(parents=True,exist_ok=True)
            with path.open('a',encoding='utf-8') as stream:
                stream.write(json.dumps(row)+'\n')
    except OSError:
        pass


def check_cancelled():
    op=current_operation()
    if op is not None:
        op.check_cancelled()


class _FileLease:
    def __init__(self,stream):
        self.stream=stream

    def close(self):
        if self.stream is not None:
            self.stream.close()  # OS releases the byte lock, including on crash.
            self.stream=None


class FileGate:
    def __init__(self,path=None):
        self.path=Path(path) if path else Path(os.environ.get('LOCALAPPDATA',tempfile.gettempdir()))/'JarvisWhatsApp'/'desktop-operation.lock'

    def acquire(self):
        stream=None
        try:
            self.path.parent.mkdir(parents=True,exist_ok=True)
            stream=self.path.open('a+b')
            if os.fstat(stream.fileno()).st_size==0:
                stream.write(b'\0'); stream.flush()
            stream.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
            return _FileLease(stream)
        except OSError:
            if stream is not None:
                stream.close()
            return None


@dataclass
class Operation:
    operation_id: str
    fingerprint: str
    session_id: str|None
    request_id: str|None
    scope: tuple|None
    delivery: str
    mode: str
    lease: object
    completion: Future = field(default_factory=Future)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    owner_thread_id: int|None = None
    created: float = field(default_factory=time.perf_counter)
    finished: float|None = None

    def check_cancelled(self):
        if self.owner_thread_id is not None and self.owner_thread_id!=threading.get_ident():
            raise OperationThreadViolation('WhatsApp operation used on another thread.')
        if self.cancel_event.is_set():
            raise OperationCancelled('WhatsApp operation cancelled; no further input.')

    @property
    def result(self):
        return self.completion.result() if self.completion.done() else None


@dataclass
class Decision:
    kind: str
    operation: Operation|None = None


class OperationManager:
    def __init__(self,process_gate=None,recent_seconds=30):
        self._lock=threading.Lock()
        self._gate=process_gate if process_gate is not None else FileGate()
        self._active=None
        self._operations={}
        self._recent={}
        self._uncertain={}
        self._uncertain_scopes={}
        self._closed_scopes=set()
        self._stopping=False
        self._secret=os.urandom(32)
        self.recent_seconds=recent_seconds

    def _fingerprint(self,parameters):
        fields={k:parameters.get(k) for k in ('target','phone','_resolved_phone','contact_name','message','mode')}
        return hashlib.blake2b(json.dumps(fields,sort_keys=True,ensure_ascii=False).encode('utf-8'),key=self._secret,digest_size=24).hexdigest()

    def reserve(self,parameters):
        context=_request.get() or {}
        fingerprint=self._fingerprint(parameters)
        scope=(context.get('session_id'),context.get('user_turn')) if context.get('session_id') is not None and context.get('user_turn') not in (None,'','0') else None
        now=time.perf_counter()
        with self._lock:
            if self._stopping or context.get('session_id') in self._closed_scopes or (context.get('cancel_event') is not None and context['cancel_event'].is_set()):
                return Decision('stopping')
            if self._active is not None:
                if scope is not None and self._active.scope==scope and self._active.fingerprint==fingerprint:
                    _journal(self._active,'duplicate_pending')
                    return Decision('duplicate',self._active)
                _journal(self._active,'overlap_rejected')
                return Decision('busy',self._active)
            for key,old in list(self._recent.items()):
                if old.finished is not None and now-old.finished>self.recent_seconds:
                    self._recent.pop(key,None)
            key=(scope,fingerprint)
            old=self._recent.get(key) if scope is not None else None
            # An explicit later user turn can authorize a new attempt. With no
            # observed user turn, uncertain sends remain fenced against retry.
            if old is None:
                if scope is None:
                    old=self._uncertain.get(fingerprint)
                else:
                    uncertain=self._uncertain.get(fingerprint)
                    if uncertain is not None and uncertain.scope==scope:
                        old=uncertain
            if old is None and parameters.get('mode')=='send':
                old=self._uncertain_scopes.get(scope)
            if old is not None:
                _journal(old,'duplicate_reused')
                return Decision('duplicate',old)
            lease=self._gate.acquire()
            if lease is None:
                _journal(None,'external_operation_busy')
                return Decision('busy')
            trace=perf.current()
            op=Operation(trace.operation_id if trace else uuid.uuid4().hex[:16],fingerprint,context.get('session_id'),
                         context.get('request_id'),scope,context.get('delivery','callback'),
                         parameters.get('mode','draft'),lease,
                         cancel_event=context.get('cancel_event') or threading.Event())
            self._active=op
            self._operations[op.operation_id]=op
            # Bound metadata while retaining live and recent operation futures.
            for oid,item in list(self._operations.items()):
                if len(self._operations)<=128:
                    break
                if item.finished is not None and now-item.finished>self.recent_seconds:
                    self._operations.pop(oid,None)
            _journal(op,'operation_admitted')
            return Decision('admitted',op)

    @contextmanager
    def activate(self,op):
        token=_operation.set(op)
        op.owner_thread_id=threading.get_ident()
        _journal(op,'worker_entered')
        try:
            op.check_cancelled()
            yield op
        finally:
            _operation.reset(token)

    def finish(self,op,result):
        with self._lock:
            if op.finished is not None:
                return False
            op.finished=time.perf_counter()
            self._recent[(op.scope,op.fingerprint)]=op
            try:
                facts=dict(part.split('=',1) for part in shlex.split(str(result)) if '=' in part)
            except ValueError:
                facts={'status':'unverified','sent':'unknown'}
            uncertain=(facts.get('send_invoked')=='true' or facts.get('sent')=='unknown'
                       or (facts.get('status')=='unverified' and facts.get('sent')!='false'))
            if op.mode=='send' and uncertain:
                self._uncertain[op.fingerprint]=op
                self._uncertain_scopes[op.scope]=op
            if self._active is op:
                self._active=None
            op.lease.close()
            _journal(op,'worker_finished',duration_s=op.finished-op.created,
                     cancelled=op.cancel_event.is_set(),result_status=facts.get('status'),
                     sent=facts.get('sent'),send_invoked=facts.get('send_invoked'))
        # Future callbacks may re-enter the coordinator; never run under lock.
        op.completion.set_result(result)
        return True

    def fail_start(self,op,result):
        return self.finish(op,result)

    def get(self,operation_id):
        with self._lock:
            return self._operations.get(operation_id)

    def cancel(self,operation_id):
        with self._lock:
            op=self._operations.get(operation_id)
            if op is None or op.finished is not None:
                return False
            op.cancel_event.set()
            _journal(op,'cancellation_requested')
            return True

    def cancel_scope(self,session_id):
        with self._lock:
            self._closed_scopes.add(str(session_id))
            for op in self._operations.values():
                if op.session_id==str(session_id) and op.finished is None:
                    op.cancel_event.set()
                    _journal(op,'session_cancellation_requested')

    def shutdown(self,timeout=.5):
        with self._lock:
            self._stopping=True
            op=self._active
            if op is not None:
                op.cancel_event.set()
                _journal(op,'shutdown_cancellation_requested')
        if op is not None:
            try:
                op.completion.result(timeout=max(0,float(timeout)))
            except TimeoutError:
                pass
        return self.snapshot()

    def reopen(self):
        with self._lock:
            if self._active is not None:
                return False
            self._stopping=False
            return True

    def snapshot(self):
        with self._lock:
            op=self._active
            return {'stopping':self._stopping,'active_operation_id':op.operation_id if op else None,
                    'owner_thread_id':op.owner_thread_id if op else None,
                    'cancel_requested':op.cancel_event.is_set() if op else False,
                    'age_seconds':time.perf_counter()-op.created if op else 0}


MANAGER=OperationManager()
