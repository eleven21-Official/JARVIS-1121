"""Correlate one final WhatsApp result with its original Live tool call.

The plugin's local `started` acknowledgement is never sent as a terminal model
result. The receive loop remains free while this bridge awaits the authoritative
worker future. Sessions, cancellation and duplicate call IDs are fenced here.
"""
import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, field
import re
import threading
import time
import uuid

from google.genai import types

from core import outcome, whatsapp_operations as operations


@dataclass
class _Call:
    call_id: str | None
    name: str
    request_id: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    operation_id: str | None = None
    task: asyncio.Task | None = None
    response: object = None
    sent: bool = False
    send_attempted: bool = False
    trace: object = None


class LiveWhatsAppBridge:
    def __init__(self, session, execute_async, *, on_result_sending=None, manager=None):
        self.session = session
        self.execute_async = execute_async
        self.session_id = uuid.uuid4().hex
        self.loop = asyncio.get_running_loop()
        self.on_result_sending = on_result_sending
        self.manager = manager if manager is not None else operations.MANAGER
        self._calls = {}
        self._cancelled_ids = set()
        self._closed = threading.Event()
        self._lock = threading.Lock()

    @property
    def pending(self):
        with self._lock:
            return tuple(call.task for call in self._calls.values()
                         if call.task is not None and not call.task.done())

    def submit(self, fc, *, user_turn=0, trace=None):
        """Schedule once on the receive loop; duplicates do not execute or send."""
        call_id = getattr(fc, 'id', None)
        key = call_id if call_id else uuid.uuid4().hex
        with self._lock:
            if self._closed.is_set() or call_id in self._cancelled_ids:
                return None
            if key in self._calls:
                if trace is not None:
                    trace.event('duplicate_live_call_ignored')
                return self._calls[key].task
            call = _Call(call_id, fc.name, str(key), trace=trace)
            self._calls[key] = call
            call.task = self.loop.create_task(self._run(call, fc, user_turn), name='whatsapp-live-result')
            call.task.add_done_callback(self._consume_exception)
            return call.task

    @staticmethod
    def _consume_exception(task):
        if not task.cancelled():
            # _run handles application/network failures; consuming any remaining
            # failure avoids unobserved background-task exception warnings.
            task.exception()

    async def _run(self, call, fc, user_turn):
        trace = call.trace
        try:
            with operations.request_context(self.session_id, call.request_id, user_turn,
                                            delivery='tool', cancel_event=call.cancel_event):
                with trace.activate() if trace is not None else nullcontext():
                    if call.cancel_event.is_set() or self._closed.is_set():
                        return
                    with trace.span('gemini_tool_execution') if trace is not None else nullcontext():
                        response = await self.execute_async(fc)
                    result = (response.response or {}).get('result', '')
                    if isinstance(result, str) and (result.startswith('status=started ')
                                                    or re.search(r'(?:^|\s)pending=true(?:\s|$)',result)):
                        match = re.search(r'(?:^|\s)operation_id=([A-Za-z0-9_-]+)(?:\s|$)', result)
                        operation = self.manager.get(match.group(1)) if match else None
                        if operation is None:
                            result = outcome.unverified('whatsapp_message',
                                'Completion handle unavailable. Inspect WhatsApp; do not retry automatically.', sent='unknown')
                        else:
                            call.operation_id = operation.operation_id
                            if call.cancel_event.is_set() or self._closed.is_set():
                                self.manager.cancel(operation.operation_id)
                            # A cancelled Live task must not cancel the shared,
                            # authoritative worker result future.
                            result = await asyncio.shield(asyncio.wrap_future(operation.completion))
                        response = types.FunctionResponse(id=call.call_id, name=call.name,
                                                          response={'result': result})
                    call.response = response
                    if self._closed.is_set() or call.cancel_event.is_set():
                        if trace is not None:
                            trace.event('live_result_suppressed_cancelled')
                        return
                    await self._deliver(call,response)
        except asyncio.CancelledError:
            call.cancel_event.set()
            if call.operation_id:
                self.manager.cancel(call.operation_id)
            raise
        except Exception as exc:
            # Do not retry a network send or expose provider/message contents.
            if trace is not None:
                trace.event('live_result_failed')
            print('[WhatsApp Live] operation='+(call.operation_id or 'not-admitted')
                  +' stage=result error='+type(exc).__name__, flush=True)
            if not call.send_attempted and not self._closed.is_set() and not call.cancel_event.is_set():
                response=types.FunctionResponse(id=call.call_id,name=call.name,response={
                    'result':outcome.unverified('whatsapp_message',
                        'Completion reporting stopped. Inspect WhatsApp; do not retry automatically.',sent='unknown')})
                call.response=response
                try:
                    await self._deliver(call,response)
                except Exception:
                    pass  # A failed transport submission is never retried.

    async def _deliver(self,call,response):
        if self._closed.is_set() or call.cancel_event.is_set() or call.send_attempted:
            return
        started=time.perf_counter()
        trace=call.trace
        if trace is not None:
            trace.event('tool_result_send_started')
        if self.on_result_sending is not None:
            try:
                self.on_result_sending(trace,started)
            except Exception:
                pass  # Timing metadata must never prevent final tool delivery.
        if self._closed.is_set() or call.cancel_event.is_set():
            return
        call.send_attempted=True
        # Always the captured session, never a replacement owner.session.
        await self.session.send_tool_response(function_responses=[response])
        call.sent=True
        if trace is not None:
            trace.event('tool_result_sent',send_ms=(time.perf_counter()-started)*1000)

    def cancel(self, ids):
        """SDK cancellation is cooperative; the operation retains its UI gate."""
        ids = tuple(ids or ())
        with self._lock:
            self._cancelled_ids.update(ids)
            calls = [self._calls[key] for key in ids if key in self._calls]
        for call in calls:
            call.cancel_event.set()
            if call.operation_id:
                self.manager.cancel(call.operation_id)

    def close(self):
        """Fence sends immediately; callable from the Qt shutdown thread too."""
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            calls = tuple(self._calls.values())
        for call in calls:
            call.cancel_event.set()
        self.manager.cancel_scope(self.session_id)
        def cancel_tasks():
            for call in calls:
                if call.task is not None and not call.task.done():
                    call.task.cancel()
        if self.loop.is_running():
            self.loop.call_soon_threadsafe(cancel_tasks)
