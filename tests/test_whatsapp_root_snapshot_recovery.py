import unittest
from unittest.mock import patch, Mock, call
from types import SimpleNamespace
from plugins import _whatsapp_name_search as ns
from plugins._whatsapp_uia import QueryUnavailable, QueryLimitExceeded, QueryThreadViolation
from core.whatsapp_operations import OperationCancelled


def stale(stage='cached_element_metadata', code=-2147220991):
    return QueryUnavailable('test', diagnostic={'query_stage': stage, 'causes': [{'hresult': code}]})

class RootRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.host=SimpleNamespace(NativeWindowHandle=100)
        self.r1=object(); self.r2=object(); self.r3=object()
        for name, obj, attr in [('surface',ns,'_query_surface'),('query',ns,'query_nodes'),('sleep',ns.time,'sleep'),('cancel',ns.operations,'check_cancelled'),('record',ns,'record_query_failure')]:
            p=patch.object(obj,attr); setattr(self,name,p.start()); self.addCleanup(p.stop)
        self.surface.side_effect=[self.r1,self.r2,self.r3]
        self.query.return_value=['snapshot']
    def run_query(self, **kw): return ns._typed_nodes('ui',self.host,('EditControl',),limit=64,include_labels=False,**kw)
    def test_healthy_path_no_extra_reads_or_wait(self):
        self.assertEqual(self.run_query(),['snapshot']); self.surface.assert_called_once(); self.query.assert_called_once_with('ui',self.r1,('EditControl',),limit=64,include_labels=False); self.sleep.assert_not_called()
    def test_stale_root_reacquired_before_edit_discovery(self):
        self.query.side_effect=[stale(), ['new']]; self.assertEqual(self.run_query(),['new']); self.assertEqual([c.args[1] for c in self.query.call_args_list],[self.r1,self.r2]); self.sleep.assert_called_once_with(.12)
    def test_two_recoveries(self):
        self.query.side_effect=[stale(),stale(code=0x80040201),['new']]; self.assertEqual(self.run_query(),['new']); self.assertEqual(self.surface.call_count,3); self.assertEqual(self.sleep.call_args_list,[call(.12),call(.25)])
    def test_persistent_stale_fails_closed(self):
        self.query.side_effect=stale()
        with self.assertRaises(QueryUnavailable): self.run_query()
        self.assertEqual(self.query.call_count,3)
    def test_unrelated_failures_no_retry(self):
        for exc in [stale(code=-1),stale(stage='FindAllBuildCache'),QueryLimitExceeded('limit'),QueryThreadViolation('thread'),QueryUnavailable('no surface')]:
            with self.subTest(exc=type(exc).__name__):
                self.surface.side_effect=[self.r1,self.r2,self.r3]; self.query.reset_mock(); self.query.side_effect=exc
                with self.assertRaises(QueryUnavailable): self.run_query()
                self.query.assert_called_once(); self.sleep.assert_not_called()
    def test_grid_snapshot_no_nested_retry(self):
        self.query.side_effect=stale()
        with self.assertRaises(QueryUnavailable): self.run_query(recover_stale=False)
        self.query.assert_called_once(); self.sleep.assert_not_called()
    def test_handleless_subtree_no_retry(self):
        self.host.NativeWindowHandle=0; self.query.side_effect=stale()
        with self.assertRaises(QueryUnavailable): self.run_query()
        self.surface.assert_not_called(); self.query.assert_called_once(); self.sleep.assert_not_called()
    def test_cancel_before_recovery(self):
        self.query.side_effect=stale(); self.cancel.side_effect=[None,None,OperationCancelled('stop')]
        with self.assertRaises(OperationCancelled): self.run_query()
        self.query.assert_called_once(); self.sleep.assert_not_called()
    def test_initial_search_edit_discovery_recovers(self):
        edit=object(); rect=(10,60,200,90)
        self.query.side_effect=[stale(),[(edit,rect,'','EditControl')]]
        with patch.object(ns.wa,'_rect',return_value=(0,0,1000,700)):
            self.assertEqual(ns._edit_groups('ui',self.host,'search'),{rect:[edit]})
    def test_ambiguous_edit_controls_not_collapsed(self):
        self.query.side_effect=[stale(),[(object(),(10,60,200,90),'','EditControl'),(object(),(15,95,200,120),'','EditControl')]]
        with patch.object(ns.wa,'_rect',return_value=(0,0,1000,700)):
            self.assertIsNone(ns._edit('ui',self.host,'search'))
    def test_full_snapshot_header_discovery_recovered(self):
        self.query.side_effect=[stale(),[]]
        self.assertEqual(ns._typed_nodes('ui',self.host,('ButtonControl',)),[])
        self.assertEqual(self.surface.call_count,2)

if __name__=='__main__': unittest.main()
