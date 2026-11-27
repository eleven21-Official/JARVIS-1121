"""WhatsApp explicit message plugin with local self-recipient resolution."""
import threading
import contextvars
import time

from plugins._whatsapp_phase3 import dispatch, resolve_target
from core import outcome
from core import whatsapp_perf as perf
from core import whatsapp_operations as operations
from plugins._whatsapp_name_search import dispatch_name

PLUGIN = {
    'name': 'whatsapp_message',
    'description': ('Send or draft WhatsApp texts only when the user explicitly asks. '
                    'For my own number, message myself, self chat, my number, or en number ku, ALWAYS set target=self and OMIT phone. '
                    'The plugin reads the configured owner number locally; do not recall, invent, or supply a phone for self. '
                    'For a saved name use target=contact with contact_name exactly as spoken; omit phone. Searches WhatsApp directly; no local registration. For an explicitly supplied international number use target=phone. Never invent a number. '
                    'Preserve English, Tamil and Tanglish names and message text verbatim. Never use a placeholder contact. If speech or visible search results are ambiguous, ask which saved chat the user means. '
                    'Explicit send uses mode=send in one call. Draft/preview uses mode=draft. '
                    'A started operation is pending, never completed. Wait for its final result. Busy or duplicate requests must not be retried or routed through another tool. '
                    'Never use other tools to bypass verification or retry uncertain sends. Never claim delivery without confirmation.'),
    'parameters': {'type': 'OBJECT', 'properties': {
        'target': {'type': 'STRING', 'enum': ['self', 'phone', 'contact'], 'description': 'self for own number; contact for saved chat name; phone for explicitly provided number'},
        'contact_name': {'type': 'STRING', 'description': 'Saved chat name exactly as spoken, in its original script; no placeholders or guessed corrections. For target=contact only; omit phone.'},
        'phone': {'type': 'STRING', 'description': 'Only for target=phone: actual international number provided by user. OMIT for self.'},
        'message': {'type': 'STRING', 'description': 'Exact text the user wants to send'},
        'mode': {'type': 'STRING', 'enum': ['draft', 'send'], 'description': 'send for an explicit send request; draft for preview only'}},
        'required': ['target', 'message', 'mode']},
}

def _validated(parameters):
    if not isinstance(parameters, dict):
        raise ValueError('Provide WhatsApp target, message and mode as an object.')
    p = dict(parameters)
    if p.get('mode') not in ('draft', 'send'):
        raise ValueError('Specify draft or send; no action taken.')
    if p.get('target') not in ('self', 'phone', 'contact'):
        raise ValueError('Choose self, phone or contact; do not guess a recipient.')
    text = p.get('message')
    if not isinstance(text, str) or not text.strip() or len(text) > 2000 or '\x00' in text:
        raise ValueError('Provide a nonempty message of at most 2000 characters.')
    if p.get('target') == 'contact':
        if p.get('phone'):
            raise ValueError('Omit phone for named chat.')
        name = p.get('contact_name')
        if not isinstance(name, str) or not name.strip() or len(name) > 100 or any(ord(c) < 32 for c in name):
            raise ValueError('Provide the exact saved WhatsApp chat name.')
    else:
        if p.get('contact_name'):
            raise ValueError('Use target=contact for a saved chat name.')
        # Resolve once before starting any UI work. Never put this local number
        # in logs or the model's result, including for the owner/self target.
        p['_resolved_phone'] = resolve_target(p.get('target'), p.get('phone'))
    return p


@perf.measure('plugin_execution')
def _execute(p):
    if p['target'] == 'contact':
        return dispatch_name(p.get('contact_name'), p.get('message'), send=p['mode']=='send')
    return dispatch(p['_resolved_phone'], p['message'], send=p['mode'] == 'send')


def _report(p, player, queued_at=None, operation=None):
    if queued_at is not None:
        perf.event('plugin_worker_started',queue_ms=(time.perf_counter()-queued_at)*1000)
    result=outcome.unverified('whatsapp_message','Worker stopped; inspect WhatsApp before retrying.',sent='unknown')
    try:
        if operation is None:
            result=_execute(p)
        else:
            with operations.MANAGER.activate(operation):
                result = _execute(p)
    except operations.OperationCancelled:
        result=outcome.failed('whatsapp_message','Operation cancelled; any partial draft was preserved. No further input attempted.',sent=False,cancelled=True)
    except Exception as exc:
        # An unexpected exception may follow an input or invocation. Never
        # report sent=false or encourage retry when its side effects are unknown.
        result = outcome.unverified('whatsapp_message',
            'Operation stopped: ' + type(exc).__name__ + '. Inspect WhatsApp before retrying.', sent='unknown')
    finally:
        if operation is not None:
            operations.MANAGER.finish(operation,str(result))
    try:
        player.write_log('[WhatsApp] ' + result)
    except Exception:
        pass
    perf.event('plugin_worker_complete')
    if operation is not None and operation.delivery=='tool':
        # The captured Live session completes the original function-call ID.
        # Do not create a second user turn through request_say.
        return
    try:
        with perf.span('tool_result_reporting'):
            player.request_say('Report this WhatsApp result in the user\'s language. '
                               'Do not retry, invoke another tool, or claim delivery: ' + result)
    except Exception:
        # Keep the result available through the log even if the voice session
        # has disconnected. Both APIs are thread-safe JarvisUI methods.
        pass


def _run_request(parameters, player=None, session_memory=None):
    try:
        p = _validated(parameters)
    except ValueError as exc:
        return outcome.failed('whatsapp_message', str(exc), sent=False)
    except Exception as exc:
        return outcome.failed('whatsapp_message', 'Validation failed: ' + type(exc).__name__, sent=False)
    try:
        decision=operations.MANAGER.reserve(p)
    except Exception as exc:
        return outcome.failed('whatsapp_message','Operation admission failed: '+type(exc).__name__+'. No worker started.',sent=False)
    operation=decision.operation
    if decision.kind=='stopping':
        return outcome.failed('whatsapp_message','Session closed or operation cancelled; no new operation started.',sent=False,cancelled=True)
    if decision.kind=='busy':
        return outcome.failed('whatsapp_message','Another WhatsApp operation is active. No new worker or UI action was started. Wait for its final result; do not retry.',
                              sent=False,busy=True,active_operation_id=operation.operation_id if operation else 'external')
    if decision.kind=='duplicate':
        if operation.completion.done():
            return operation.result
        return outcome.unverified('whatsapp_message','The same operation is pending. No new worker started; wait for its final result and do not retry.',
                                  pending=True,duplicate_rejected=True,operation_id=operation.operation_id)
    try:
        if player is not None and callable(getattr(player, 'request_say', None)):
            context=contextvars.copy_context()
            queued_at=time.perf_counter() if perf.current() is not None else None
            threading.Thread(target=context.run, args=(_report,p,player,queued_at,operation), daemon=True,
                             name='whatsapp-message').start()
            return outcome.started('whatsapp_message', operation_id=operation.operation_id,target=p['target'], mode=p['mode'])
        # Preserve direct CLI/dashboard callers' synchronous result contract.
        with operations.MANAGER.activate(operation):
            result=_execute(p)
        operations.MANAGER.finish(operation,str(result))
        return result
    except operations.OperationCancelled:
        result=outcome.failed('whatsapp_message','Operation cancelled; any draft was preserved.',sent=False,cancelled=True)
        operations.MANAGER.finish(operation,result)
        return result
    except Exception as exc:
        result=outcome.unverified('whatsapp_message',
            'Operation stopped: ' + type(exc).__name__ + '. Inspect WhatsApp before retrying.', sent='unknown')
        operations.MANAGER.fail_start(operation,result)
        return result


def run(parameters, player=None, session_memory=None):
    with perf.traced('whatsapp_plugin'):
        return _run_request(parameters,player,session_memory)
