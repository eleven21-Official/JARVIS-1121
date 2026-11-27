"""Query diagnostics/apartment ownership tests; no live UI or COM is driven."""
import contextlib
import io
import json
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from core import whatsapp_perf
from plugins import _whatsapp_uia as bulk
import test_whatsapp_uia as fixtures


class OperationCancelled(RuntimeError):
    pass


class FakeCOMError(RuntimeError):
    hresult = -2147220991


def _native_query_failure(*args):
    raise FakeCOMError('PRIVATE_CONTACT PRIVATE_MESSAGE PRIVATE_NUMBER')


class UIAQueryLifecycleTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.UIABulkQueryTests('test_one_native_query_bulk_fetches_discovery_without_current_property_calls')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture = fixture
        self.ui, self.root, self.client = fixture.ui, fixture.root, fixture.client
        self.operations = SimpleNamespace(
            current_operation=mock.Mock(return_value=None), check_cancelled=mock.Mock(),
            diagnostic_event=mock.Mock(), OperationCancelled=OperationCancelled)
        patch = mock.patch.object(bulk,'_operations',return_value=self.operations)
        patch.start()
        self.addCleanup(patch.stop)
        self.output = io.StringIO()
        redirect = contextlib.redirect_stdout(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__,None,None,None)

    def query(self, root=None):
        return bulk.query_nodes(self.ui,self.root if root is None else root,['EditControl'])

    def test_com_failure_retains_stage_hresult_origin_and_opaque_operation_id(self):
        self.operations.current_operation.return_value = SimpleNamespace(operation_id='test_operation_opaque')
        self.root.Element.FindAllBuildCache.side_effect = _native_query_failure
        with self.assertRaises(bulk.QueryUnavailable) as caught:
            self.query()
        detail = caught.exception.diagnostic
        self.assertEqual(detail['operation_id'],'test_operation_opaque')
        self.assertEqual(detail['query_stage'],'FindAllBuildCache')
        self.assertEqual(detail['origin']['function'],'_native_query_failure')
        self.assertIn(FakeCOMError.hresult,[cause['hresult'] for cause in detail['causes']])
        self.assertEqual(detail['thread_id'],threading.get_ident())
        self.assertIsInstance(detail['perf_counter_s'],float)
        self.assertIn('captured_utc',detail)
        rendered = json.dumps(detail)+self.output.getvalue()+str(caught.exception)
        self.assertNotIn('PRIVATE',rendered)
        self.assertNotIn('source_line',rendered)
        self.assertIs(bulk.last_query_failure(),detail)
        self.operations.diagnostic_event.assert_called_once_with('uia_query_failure',detail)
        self.root.Element.FindAllBuildCache.assert_called_once()

    def test_trace_id_is_used_without_a_managed_operation(self):
        trace = whatsapp_perf.Trace('test')
        self.root.Element.FindAllBuildCache.side_effect = _native_query_failure
        with trace.activate(),self.assertRaises(bulk.QueryUnavailable) as caught:
            self.query()
        self.assertEqual(caught.exception.diagnostic['operation_id'],trace.operation_id)

    def test_cancel_before_query_does_not_access_provider_or_become_queryunavailable(self):
        self.operations.check_cancelled.side_effect = OperationCancelled('cancelled')
        with self.assertRaises(OperationCancelled):
            self.query()
        self.root.Element.FindAllBuildCache.assert_not_called()
        self.assertEqual(self.output.getvalue(),'')

    def test_cancel_after_native_query_discards_result_before_metadata_reads(self):
        self.operations.check_cancelled.side_effect = [None,OperationCancelled('cancelled')]
        with self.assertRaises(OperationCancelled):
            self.query()
        self.root.Element.FindAllBuildCache.assert_called_once()
        self.fixture.array.GetElement.assert_not_called()
        self.assertEqual(self.output.getvalue(),'')

    def test_partial_stale_query_is_not_retried_or_returned_as_unique(self):
        self.fixture.array.Length=2
        self.fixture.array.GetElement.side_effect=[self.fixture.elements[0],FakeCOMError('PRIVATE')]
        with self.assertRaises(bulk.QueryUnavailable) as caught:
            self.query()
        self.assertEqual(caught.exception.diagnostic['query_stage'],'cached_element_metadata')
        self.root.Element.FindAllBuildCache.assert_called_once()
        self.assertNotIn('PRIVATE',self.output.getvalue())

    def test_cross_thread_control_is_rejected_before_any_provider_access(self):
        records=self.query()
        results=[]
        def worker():
            try:
                self.query(records[0][0])
            except bulk.QueryThreadViolation as exc:
                results.append(exc.diagnostic)
        thread=threading.Thread(target=worker)
        thread.start(); thread.join(1)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(results),1)
        self.assertEqual(results[0]['query_stage'],'thread_ownership')
        self.root.Element.FindAllBuildCache.assert_called_once()

    def test_expired_same_thread_session_reference_requires_rediscovery(self):
        with bulk.query_session():
            reference=self.query()[0][0]
        with bulk.query_session(),self.assertRaises(bulk.QueryThreadViolation):
            self.query(reference)
        self.root.Element.FindAllBuildCache.assert_called_once()

    def test_session_private_client_reused_only_inside_same_session(self):
        self.fixture.patch.stop()
        clients=[object(),object()]
        with mock.patch.object(bulk,'_create_client',side_effect=clients) as factory:
            with bulk.query_session():
                self.assertIs(bulk._get_client(),clients[0])
                with bulk.query_session():
                    self.assertIs(bulk._get_client(),clients[0])
                self.assertIs(bulk._get_client(),clients[0])
            self.assertIsNone(bulk._session.client)
            with bulk.query_session():
                self.assertIs(bulk._get_client(),clients[1])
            self.assertEqual(factory.call_count,2)

    def test_parallel_thread_sessions_do_not_share_query_client(self):
        self.fixture.patch.stop()
        barrier=threading.Barrier(2)
        seen=[]; errors=[]
        def factory():
            return object()
        def worker():
            try:
                with bulk.query_session():
                    client=bulk._get_client()
                    seen.append((threading.get_ident(),client))
                    barrier.wait(1)
                    if bulk._get_client() is not client:
                        raise AssertionError('Session did not reuse its own client.')
            except BaseException as exc:
                errors.append(type(exc).__name__)
        with mock.patch.object(bulk,'_create_client',side_effect=factory) as create:
            threads=[threading.Thread(target=worker) for _ in range(2)]
            for thread in threads: thread.start()
            for thread in threads: thread.join(2)
            self.assertTrue(all(not t.is_alive() for t in threads))
            self.assertEqual(create.call_count,2)
        self.assertEqual(len({tid for tid,_ in seen}),2)
        self.assertIsNot(seen[0][1],seen[1][1])
        self.assertEqual(errors,[])

    def test_root_selection_failure_can_be_logged_without_private_message(self):
        try:
            raise bulk.QueryUnavailable('PRIVATE provider context is not copied')
        except bulk.QueryUnavailable as exc:
            detail=bulk.record_query_failure(exc,'query_surface')
            self.assertIs(exc.diagnostic,detail)
            self.assertEqual(detail['query_stage'],'query_surface')
            bulk.record_query_failure(exc,'query_surface')
        self.operations.diagnostic_event.assert_called_once()
        self.assertNotIn('PRIVATE',self.output.getvalue())


if __name__=='__main__':
    unittest.main()
