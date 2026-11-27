"""Live protocol/lifecycle regressions, with fake sessions and no Windows input."""
import asyncio
import ast
import contextvars
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from google.genai import types
from core import outcome
from core import whatsapp_operations as operations
from core.whatsapp_live import LiveWhatsAppBridge
from core import whatsapp_perf as perf


class Lease:
    def close(self):
        pass


class Gate:
    def acquire(self):
        return Lease()


class Session:
    def __init__(self,fail=False):
        self.responses=[]
        self.fail=fail

    async def send_tool_response(self,**kwargs):
        self.responses.append(kwargs)
        if self.fail:
            raise RuntimeError('PRIVATE_PROVIDER_ERROR')


def fc(identifier='call-1'):
    return SimpleNamespace(id=identifier,name='whatsapp_message',args={
        'target':'contact','contact_name':'PRIVATE_CONTACT','message':'PRIVATE_MESSAGE','mode':'draft'})


def response(call,result):
    return types.FunctionResponse(id=call.id,name=call.name,response={'result':result})


class LiveBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.patch=mock.patch.dict(os.environ,{'JARVIS_WHATSAPP_OPERATION_LOG':str(Path(self.temp.name)/'operations.jsonl')})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.manager=operations.OperationManager(process_gate=Gate())

    async def admitted_bridge(self,session=None):
        session=session or Session()
        admitted=asyncio.Event()
        holder={}
        async def execute(call):
            decision=self.manager.reserve(call.args)
            self.assertEqual(decision.kind,'admitted')
            holder['op']=decision.operation
            admitted.set()
            return response(call,outcome.started('whatsapp_message',operation_id=decision.operation.operation_id))
        bridge=LiveWhatsAppBridge(session,execute,manager=self.manager)
        return bridge,session,holder,admitted

    def test_started_is_internal_and_one_final_response_matches_original_id(self):
        async def run():
            bridge,session,holder,admitted=await self.admitted_bridge()
            task=bridge.submit(fc(),user_turn=7)
            await admitted.wait()
            await asyncio.sleep(0)
            self.assertEqual(session.responses,[])
            op=holder['op']
            self.assertEqual(op.session_id,bridge.session_id)
            self.assertEqual(op.scope,(bridge.session_id,'7'))
            self.assertEqual(op.delivery,'tool')
            result=outcome.done('whatsapp_message',draft_prepared=True,sent=False)
            self.manager.finish(op,result)
            await task
            sent=session.responses[0]['function_responses'][0]
            self.assertEqual(sent.id,'call-1')
            self.assertEqual(sent.name,'whatsapp_message')
            self.assertEqual(sent.response,{'result':result})
            self.assertIsNone(sent.will_continue)
            self.assertEqual(len(session.responses),1)
            self.assertEqual(bridge.pending,())
            bridge.close()
        asyncio.run(run())

    def test_duplicate_call_id_does_not_execute_or_send_twice(self):
        async def run():
            bridge,session,holder,admitted=await self.admitted_bridge()
            first=bridge.submit(fc())
            self.assertIs(bridge.submit(fc()),first)
            await admitted.wait()
            self.manager.finish(holder['op'],'FINAL_RESULT')
            await first
            self.assertIs(bridge.submit(fc()),first)
            await asyncio.sleep(0)
            self.assertEqual(len(session.responses),1)
            bridge.close()
        asyncio.run(run())

    def test_worker_finishes_before_started_is_parsed_still_delivers_final(self):
        async def run():
            session=Session()
            async def execute(call):
                decision=self.manager.reserve(call.args)
                self.assertEqual(decision.kind,'admitted')
                self.manager.finish(decision.operation,'ALREADY_FINISHED')
                return response(call,outcome.started('whatsapp_message',operation_id=decision.operation.operation_id))
            bridge=LiveWhatsAppBridge(session,execute,manager=self.manager)
            await bridge.submit(fc())
            self.assertEqual(len(session.responses),1)
            sent=session.responses[0]['function_responses'][0]
            self.assertEqual(sent.id,'call-1')
            self.assertEqual(sent.response['result'],'ALREADY_FINISHED')
            bridge.close()
        asyncio.run(run())

    def test_busy_final_result_does_not_complete_or_cancel_first_call(self):
        async def run():
            first_admitted=asyncio.Event()
            holder={}
            session=Session()
            async def execute(call):
                decision=self.manager.reserve(call.args)
                if decision.kind=='admitted':
                    holder['op']=decision.operation
                    first_admitted.set()
                    return response(call,outcome.started('whatsapp_message',operation_id=decision.operation.operation_id))
                return response(call,outcome.failed('whatsapp_message','Another operation is active.',sent=False))
            bridge=LiveWhatsAppBridge(session,execute,manager=self.manager)
            first=bridge.submit(fc('first'))
            await first_admitted.wait()
            await bridge.submit(fc('second'))
            self.assertFalse(first.done())
            self.assertFalse(holder['op'].completion.done())
            sent=session.responses[0]['function_responses'][0]
            self.assertEqual(sent.id,'second')
            self.assertIn('status=failed',sent.response['result'])
            self.manager.finish(holder['op'],'FIRST_FINAL')
            await first
            self.assertEqual(session.responses[1]['function_responses'][0].id,'first')
            bridge.close()
        asyncio.run(run())

    def test_active_duplicate_pending_response_awaits_existing_future(self):
        async def run():
            bridge,session,holder,admitted=await self.admitted_bridge()
            first=bridge.submit(fc('first'))
            await admitted.wait()
            async def existing(call):
                return response(call,outcome.unverified('whatsapp_message','Existing operation pending.',
                    pending=True,operation_id=holder['op'].operation_id))
            bridge.execute_async=existing
            second=bridge.submit(fc('second'))
            await asyncio.sleep(0)
            self.assertEqual(session.responses,[])
            self.manager.finish(holder['op'],'FINAL_RESULT')
            await asyncio.gather(first,second)
            self.assertEqual({p['function_responses'][0].id for p in session.responses},{'first','second'})
            bridge.close()
        asyncio.run(run())

    def test_cancellation_before_executor_admission_prevents_operation(self):
        async def run():
            entered,release=asyncio.Event(),asyncio.Event()
            decisions=[]
            session=Session()
            async def execute(call):
                entered.set()
                await release.wait()
                decision=self.manager.reserve(call.args)
                decisions.append(decision.kind)
                return response(call,outcome.failed('whatsapp_message','Cancelled.',sent=False))
            bridge=LiveWhatsAppBridge(session,execute,manager=self.manager)
            task=bridge.submit(fc())
            await entered.wait()
            bridge.cancel(['call-1'])
            release.set()
            await task
            self.assertEqual(decisions,['stopping'])
            self.assertIsNone(self.manager.snapshot()['active_operation_id'])
            self.assertEqual(session.responses,[])
            bridge.close()
        asyncio.run(run())

    def test_cancel_before_submit_does_not_execute(self):
        async def run():
            execute=mock.AsyncMock()
            bridge=LiveWhatsAppBridge(Session(),execute,manager=self.manager)
            bridge.cancel(['call-1'])
            self.assertIsNone(bridge.submit(fc()))
            execute.assert_not_called()
            bridge.close()
        asyncio.run(run())

    def test_close_keeps_worker_future_authoritative_and_fences_old_session(self):
        async def run():
            bridge,session,holder,admitted=await self.admitted_bridge()
            task=bridge.submit(fc())
            await admitted.wait()
            await asyncio.sleep(0)
            bridge.close()
            await asyncio.gather(task,return_exceptions=True)
            op=holder['op']
            self.assertTrue(op.cancel_event.is_set())
            self.assertFalse(op.completion.cancelled())
            self.assertEqual(self.manager.snapshot()['active_operation_id'],op.operation_id)
            self.manager.finish(op,'CANCELLED_FINAL')
            self.assertEqual(op.completion.result(),'CANCELLED_FINAL')
            self.assertEqual(session.responses,[])
            self.assertIsNone(bridge.submit(fc('new')))
        asyncio.run(run())

    def test_server_cancellation_suppresses_final_but_does_not_cancel_future(self):
        async def run():
            bridge,session,holder,admitted=await self.admitted_bridge()
            task=bridge.submit(fc())
            await admitted.wait()
            bridge.cancel(['call-1'])
            self.assertTrue(holder['op'].cancel_event.is_set())
            self.assertFalse(holder['op'].completion.cancelled())
            self.manager.finish(holder['op'],'CANCELLED_FINAL')
            await task
            self.assertEqual(session.responses,[])
            bridge.close()
        asyncio.run(run())

    def test_transport_failure_is_not_retried_or_exposed(self):
        async def run():
            bridge,session,holder,admitted=await self.admitted_bridge(Session(fail=True))
            task=bridge.submit(fc())
            await admitted.wait()
            self.manager.finish(holder['op'],'FINAL_RESULT')
            with redirect_stdout(io.StringIO()) as captured:
                await task
            self.assertEqual(len(session.responses),1)
            self.assertNotIn('PRIVATE_PROVIDER_ERROR',captured.getvalue())
            bridge.close()
        asyncio.run(run())

    def test_missing_completion_handle_reports_unknown_without_retry(self):
        async def run():
            session=Session()
            execute=mock.AsyncMock(return_value=response(fc(),outcome.started('whatsapp_message')))
            bridge=LiveWhatsAppBridge(session,execute,manager=self.manager)
            await bridge.submit(fc())
            sent=session.responses[0]['function_responses'][0].response['result']
            self.assertIn('status=unverified',sent)
            self.assertIn('sent=unknown',sent)
            execute.assert_awaited_once()
            bridge.close()
        asyncio.run(run())

    def test_unexpected_execution_failure_still_reports_conservative_final_once(self):
        async def run():
            session=Session()
            execute=mock.AsyncMock(side_effect=RuntimeError('PRIVATE_MESSAGE'))
            bridge=LiveWhatsAppBridge(session,execute,manager=self.manager)
            with redirect_stdout(io.StringIO()) as captured:
                await bridge.submit(fc())
            result=session.responses[0]['function_responses'][0].response['result']
            self.assertIn('sent=unknown',result)
            self.assertEqual(len(session.responses),1)
            self.assertNotIn('PRIVATE_MESSAGE',captured.getvalue()+result)
            bridge.close()
        asyncio.run(run())

    def test_actual_main_executor_preserves_request_context(self):
        tree=ast.parse((Path(__file__).resolve().parents[1]/'main.py').read_text(encoding='utf-8'))
        owner_node=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='JarvisLive')
        method=next(n for n in owner_node.body if isinstance(n,ast.AsyncFunctionDef) and n.name=='_execute_tool')
        helpers=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='_wa_perf_run_plugin']
        namespace={'types':types,'time':time,'asyncio':asyncio,'contextvars':contextvars,
                   '_wa_perf':perf,'_tool_log_args':lambda name,args:{},'outcome':outcome}
        exec(compile(ast.Module(body=helpers+[method],type_ignores=[]),'main.py','exec'),namespace)
        held=[]
        def plugin_run(name,args,**kwargs):
            decision=self.manager.reserve(args)
            self.assertEqual(decision.kind,'admitted')
            held.append(decision.operation)
            return outcome.started('whatsapp_message',operation_id=decision.operation.operation_id)
        owner=SimpleNamespace(ui=SimpleNamespace(set_state=lambda state:None,muted=False),
            _action_registry=SimpleNamespace(has=lambda name:False,scheduling=lambda name:None),
            _plugin_registry=SimpleNamespace(has=lambda name:True,scheduling=lambda name:None,run=plugin_run))
        async def run():
            with operations.request_context('captured-session','call-1','utterance-3',delivery='tool'):
                return await namespace['_execute_tool'](owner,fc())
        with redirect_stdout(io.StringIO()):
            result=asyncio.run(run())
        self.assertEqual(held[0].scope,('captured-session','utterance-3'))
        self.assertEqual(held[0].request_id,'call-1')
        self.assertEqual(held[0].delivery,'tool')
        self.assertIn('status=started',result.response['result'])
        self.manager.finish(held[0],'TEST_FINAL')

    def test_close_during_reporting_callback_prevents_transport_submission(self):
        async def run():
            session=Session()
            execute=mock.AsyncMock(return_value=response(fc(),'FINAL_RESULT'))
            bridge=LiveWhatsAppBridge(session,execute,manager=self.manager)
            bridge.on_result_sending=lambda trace,started: bridge.close()
            task=bridge.submit(fc())
            await asyncio.gather(task,return_exceptions=True)
            self.assertEqual(session.responses,[])
        asyncio.run(run())

    def test_timing_callback_failure_does_not_prevent_final_result(self):
        async def run():
            session=Session()
            execute=mock.AsyncMock(return_value=response(fc(),'FINAL_RESULT'))
            bridge=LiveWhatsAppBridge(session,execute,manager=self.manager,
                on_result_sending=mock.Mock(side_effect=RuntimeError('measurement unavailable')))
            await bridge.submit(fc())
            self.assertEqual(len(session.responses),1)
            self.assertEqual(session.responses[0]['function_responses'][0].response['result'],'FINAL_RESULT')
            bridge.close()
        asyncio.run(run())


if __name__=='__main__':
    unittest.main()
