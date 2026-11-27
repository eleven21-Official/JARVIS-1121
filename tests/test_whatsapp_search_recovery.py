import unittest
from unittest import mock
from plugins import _whatsapp_name_search as search
from plugins._whatsapp_uia import QueryUnavailable, QueryLimitExceeded, QueryThreadViolation
from core.whatsapp_operations import OperationCancelled

def stale(stage='cached_element_metadata', code=-2147220991):
    return QueryUnavailable('test',diagnostic={'query_stage':stage,'causes':[{'hresult':code}]})

class SearchRecoveryTests(unittest.TestCase):
    def setUp(self):
        for attr in ('check_cancelled',):
            patch=mock.patch.object(search.operations,attr); setattr(self,attr,patch.start()); self.addCleanup(patch.stop)
        patch=mock.patch.object(search.time,'sleep'); self.sleep=patch.start(); self.addCleanup(patch.stop)
        patch=mock.patch.object(search,'_rows_once'); self.once=patch.start(); self.addCleanup(patch.stop)
    def run_rows(self): return search._rows('ui','win','target')
    def test_healthy_path_no_wait(self):
        self.once.return_value=['row']; self.assertEqual(self.run_rows(),['row']); self.once.assert_called_once_with('ui','win','target'); self.sleep.assert_not_called()
    def test_stale_snapshot_restarts_entire_read(self):
        self.once.side_effect=[stale(),['new-row']]; self.assertEqual(self.run_rows(),['new-row']); self.assertEqual(self.once.call_count,2); self.sleep.assert_called_once_with(.12)
    def test_persistent_stale_fails_closed(self):
        self.once.side_effect=stale();
        with self.assertRaises(QueryUnavailable): self.run_rows()
        self.assertEqual(self.once.call_count,3); self.assertEqual(self.sleep.call_args_list,[mock.call(.12),mock.call(.25)])
    def test_unsigned_hresult(self):
        self.once.side_effect=[stale(code=0x80040201),[]]; self.assertEqual(self.run_rows(),[]); self.assertEqual(self.once.call_count,2)
    def test_unrelated_errors_never_retry(self):
        for error in (stale(code=-1),stale(stage='FindAllBuildCache'),QueryLimitExceeded('limit'),QueryThreadViolation('thread'),QueryUnavailable('other')):
            with self.subTest(error=error):
                self.once.reset_mock(); self.once.side_effect=error
                with self.assertRaises(QueryUnavailable): self.run_rows()
                self.once.assert_called_once(); self.sleep.assert_not_called()
    def test_cancel_before_retry(self):
        self.once.side_effect=stale(); self.check_cancelled.side_effect=[None,OperationCancelled('stop')]
        with self.assertRaises(OperationCancelled): self.run_rows()
        self.once.assert_called_once(); self.sleep.assert_not_called()
    def test_cancel_after_snapshot(self):
        self.once.return_value=['row']; self.check_cancelled.side_effect=[None,OperationCancelled('stop')]
        with self.assertRaises(OperationCancelled): self.run_rows()
        self.once.assert_called_once()
    def test_ambiguous_full_result_is_not_collapsed(self):
        self.once.side_effect=[stale(),['row1','row2']]; self.assertEqual(self.run_rows(),['row1','row2'])
