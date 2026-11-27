"""Bulk-query/fail-closed regressions; no live Windows application is used."""
from types import SimpleNamespace
import unittest
from unittest import mock

from plugins import _whatsapp_uia as bulk


EDIT, BUTTON = 50004, 50000
PROP_TYPE, PROP_RECT, PROP_OFFSCREEN, PROP_ENABLED, PROP_NAME = 30003, 30001, 30022, 30010, 30005


class Element:
    def __init__(self, kind=EDIT, name=' Example ', rect=(10, 20, 310, 44), *, enabled=True, offscreen=False):
        self.CachedControlType = kind
        self.CachedName = name
        self.CachedBoundingRectangle = SimpleNamespace(left=rect[0], top=rect[1], right=rect[2], bottom=rect[3])
        self.CachedIsEnabled = enabled
        self.CachedIsOffscreen = offscreen
        self.live_value = ''

    @property
    def CurrentControlType(self):
        raise AssertionError('A bulk result must not request its current type again.')


class UIABulkQueryTests(unittest.TestCase):
    def setUp(self):
        self.elements = [Element()]
        self.array = SimpleNamespace(
            Length=len(self.elements), GetElement=mock.Mock(side_effect=lambda index:self.elements[index]))
        self.root = SimpleNamespace(Element=SimpleNamespace(FindAllBuildCache=mock.Mock(return_value=self.array)))
        self.request = SimpleNamespace(AddProperty=mock.Mock())
        self.client = SimpleNamespace(
            CreatePropertyCondition=mock.Mock(side_effect=lambda prop,value:('property',prop,value)),
            CreateOrCondition=mock.Mock(side_effect=lambda left,right:('or',left,right)),
            CreateCacheRequest=mock.Mock(return_value=self.request),
            RawViewCondition=object())
        def wrap(*, element):
            return SimpleNamespace(Element=element, GetValuePattern=lambda:
                                   SimpleNamespace(Value=element.live_value))
        self.ui = SimpleNamespace(
            ControlType=SimpleNamespace(EditControl=EDIT,ButtonControl=BUTTON),
            PropertyId=SimpleNamespace(ControlTypeProperty=PROP_TYPE,BoundingRectangleProperty=PROP_RECT,
                                       IsOffscreenProperty=PROP_OFFSCREEN,IsEnabledProperty=PROP_ENABLED,
                                       NameProperty=PROP_NAME),
            ControlConstructors={EDIT:wrap,BUTTON:wrap})
        self.patch = mock.patch.object(bulk,'_get_client',return_value=self.client)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_one_native_query_bulk_fetches_discovery_without_current_property_calls(self):
        result = bulk.query_nodes(self.ui,self.root,['EditControl'])
        self.root.Element.FindAllBuildCache.assert_called_once()
        scope,condition,request = self.root.Element.FindAllBuildCache.call_args.args
        self.assertEqual(scope,4)
        self.assertEqual(condition,('property',PROP_TYPE,EDIT))
        self.assertIs(request,self.request)
        self.assertEqual(self.request.TreeScope,1)
        self.assertEqual(self.request.AutomationElementMode,1)
        self.assertIs(self.request.TreeFilter,self.client.RawViewCondition)
        self.assertEqual(result[0][1:],((10,20,310,44),'example','EditControl'))
        self.assertEqual({call.args[0] for call in self.request.AddProperty.call_args_list},
                         {PROP_TYPE,PROP_RECT,PROP_OFFSCREEN,PROP_ENABLED,PROP_NAME})

    def test_returned_reference_retains_independent_live_pattern_reads(self):
        control,_,_,_ = bulk.query_nodes(self.ui,self.root,['EditControl'])[0]
        self.elements[0].live_value = 'New live value'
        self.assertEqual(control.GetValuePattern().Value,'New live value')

    def test_type_union_preserves_all_candidates_and_does_not_deduplicate_by_geometry(self):
        self.elements.append(Element(kind=BUTTON,name='Other'))
        self.array.Length=2
        result=bulk.query_nodes(self.ui,self.root,['EditControl','ButtonControl','EditControl'])
        self.assertEqual(len(result),2)
        self.client.CreateOrCondition.assert_called_once()
        self.assertEqual([record[3] for record in result],['EditControl','ButtonControl'])

    def test_name_prefetch_can_be_omitted_for_edit_discovery(self):
        self.elements[0].CachedName=object()
        result=bulk.query_nodes(self.ui,self.root,'EditControl',include_labels=False)
        self.assertEqual(result[0][2],'')
        self.assertNotIn(PROP_NAME,{call.args[0] for call in self.request.AddProperty.call_args_list})

    def test_oversized_result_is_rejected_before_accepting_any_partial_candidates(self):
        self.array.Length=513
        with self.assertRaises(bulk.QueryLimitExceeded):
            bulk.query_nodes(self.ui,self.root,['EditControl'])
        self.array.GetElement.assert_not_called()

    def test_stale_result_fails_whole_snapshot_instead_of_hiding_possible_duplicate(self):
        self.array.Length=2
        self.array.GetElement.side_effect=[self.elements[0],RuntimeError('PRIVATE PROVIDER DATA')]
        with self.assertRaises(bulk.QueryUnavailable) as caught:
            bulk.query_nodes(self.ui,self.root,['EditControl'])
        self.assertNotIn('PRIVATE',str(caught.exception))

    def test_backend_error_is_not_returned_as_empty_success(self):
        self.root.Element.FindAllBuildCache.side_effect=RuntimeError('PRIVATE PROVIDER DATA')
        with self.assertRaises(bulk.QueryUnavailable) as caught:
            bulk.query_nodes(self.ui,self.root,['EditControl'])
        self.assertNotIn('PRIVATE',str(caught.exception))

    def test_wrong_type_from_provider_fails_snapshot(self):
        self.elements[0].CachedControlType=BUTTON
        with self.assertRaises(bulk.QueryUnavailable):
            bulk.query_nodes(self.ui,self.root,['EditControl'])

    def test_offscreen_disabled_and_zero_bounds_follow_existing_discovery_filter(self):
        self.elements[:]=[Element(offscreen=True),Element(enabled=False),Element(rect=(0,0,0,0)),Element()]
        self.array.Length=4
        self.assertEqual(len(bulk.query_nodes(self.ui,self.root,['EditControl'])),1)

    def test_empty_complete_query_remains_distinct_from_failure(self):
        self.array.Length=0
        self.assertEqual(bulk.query_nodes(self.ui,self.root,['EditControl']),[])

    def test_invalid_local_limit_does_not_call_provider(self):
        for limit in (0,-1,True,1.5):
            with self.subTest(limit=limit),self.assertRaises(ValueError):
                bulk.query_nodes(self.ui,self.root,['EditControl'],limit=limit)
        self.root.Element.FindAllBuildCache.assert_not_called()


if __name__=='__main__':
    unittest.main()
