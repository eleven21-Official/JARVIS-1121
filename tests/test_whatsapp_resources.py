"""Resource accounting and privacy checks; no application input is performed."""
from collections import namedtuple
import contextlib
import json
from types import SimpleNamespace
import threading
import unittest
from unittest import mock

import psutil

from core import whatsapp_resources as resources


Cpu = namedtuple('Cpu', 'user system idle guest guest_nice')


class ResourceAccountingTests(unittest.TestCase):
    def sampler(self, *, denied=False, created=10):
        sampler = resources.ResourceSampler()
        sampler._started, sampler._ended = 0, 1
        proc = SimpleNamespace(
            create_time=mock.Mock(return_value=created),
            oneshot=contextlib.nullcontext,
            cpu_times=mock.Mock(side_effect=[SimpleNamespace(user=1, system=.5),
                                             SimpleNamespace(user=1.25, system=.75)]),
            memory_info=mock.Mock(side_effect=[SimpleNamespace(rss=20*1048576),
                                               SimpleNamespace(rss=22*1048576)]),
            io_counters=mock.Mock(side_effect=[SimpleNamespace(read_bytes=100, write_bytes=50),
                                               SimpleNamespace(read_bytes=180, write_bytes=70)]))
        if denied:
            for key in ('cpu_times', 'memory_info', 'io_counters'):
                setattr(proc, key, mock.Mock(side_effect=psutil.AccessDenied(1)))
        sampler._active = {(1, 10): ('python', proc)}
        sampler._seen = {(1, 10): {'pid': 1, 'created': 10, 'name': 'python.exe', 'role': 'python'}}
        return sampler

    def samples(self, sampler):
        with mock.patch.object(resources.time, 'perf_counter', side_effect=[0, .01, 1, 1.01]), \
                mock.patch.object(resources.psutil, 'cpu_times', side_effect=[Cpu(20, 10, 70, 0, 0), Cpu(30, 20, 90, 0, 0)]), \
                mock.patch.object(resources.psutil, 'virtual_memory', return_value=SimpleNamespace(available=512*1048576, percent=80)), \
                mock.patch.object(resources.psutil, 'disk_io_counters', side_effect=[
                    SimpleNamespace(read_bytes=1000, write_bytes=2000),
                    SimpleNamespace(read_bytes=1200, write_bytes=2300)]):
            sampler._sample(refresh=False)
            sampler._sample(refresh=False)

    def test_cpu_rss_io_and_system_deltas_have_explicit_units(self):
        sampler = self.sampler()
        self.samples(sampler)
        result = sampler.summary()
        own = result['groups']['python']
        self.assertEqual(own['cpu_seconds'], .5)
        self.assertEqual(own['cpu_percent_one_logical_cpu'], 50)
        self.assertEqual(own['peak_observed_rss_mb'], 22)
        self.assertEqual(own['io_read_bytes'], 80)
        self.assertEqual(own['io_write_bytes'], 20)
        self.assertEqual(result['observed_seconds'], 1)
        self.assertEqual(result['system']['cpu_percent'], 50)
        self.assertEqual(result['system']['minimum_available_memory_mb'], 512)
        self.assertEqual(result['system']['disk_io_delta_includes_other_apps'], {'read_bytes': 200, 'write_bytes': 300})

    def test_absent_whatsapp_is_unknown_rather_than_zero_usage(self):
        sampler = self.sampler()
        self.samples(sampler)
        group = sampler.summary()['groups']['whatsapp']
        self.assertEqual(group['availability'], 'not_observed')
        self.assertIsNone(group['cpu_seconds'])
        self.assertIsNone(group['peak_observed_rss_mb'])
        self.assertIsNone(group['io_read_bytes'])

    def test_inaccessible_counters_are_unknown_with_reason(self):
        sampler = self.sampler(denied=True)
        self.samples(sampler)
        result = sampler.summary()
        group = result['groups']['python']
        self.assertIsNone(group['cpu_seconds'])
        self.assertIsNone(group['peak_observed_rss_mb'])
        self.assertIsNone(group['io_write_bytes'])
        self.assertEqual(group['partial_rss_samples'], 2)
        self.assertEqual(result['unavailable_counters']['python:io:AccessDenied'], 2)

    def test_pid_reuse_does_not_combine_unrelated_process_counters(self):
        sampler = self.sampler(created=11)
        self.samples(sampler)
        result = sampler.summary()
        self.assertIsNone(result['groups']['python']['cpu_seconds'])
        self.assertIsNone(result['groups']['python']['peak_observed_rss_mb'])
        self.assertEqual(result['unavailable_counters']['python:identity_changed'], 2)

    def test_guest_cpu_time_is_not_double_counted(self):
        self.assertEqual(resources._cpu_parts(Cpu(20, 10, 70, 5, 1)), (100, 70))

    def test_summary_does_not_contain_command_lines_or_environment(self):
        sampler = self.sampler()
        self.samples(sampler)
        rendered = json.dumps(sampler.summary())
        self.assertNotIn('cmdline', rendered)
        self.assertNotIn('environ', rendered)
        self.assertNotIn('contact', rendered)
        self.assertNotIn('message', rendered)


class ResourceInventoryTests(unittest.TestCase):
    def test_only_real_whatsapp_hosts_and_their_webview_descendants_are_selected(self):
        infos = [
            {'pid': 1, 'ppid': 0, 'name': 'python.exe'},
            {'pid': 10, 'ppid': 0, 'name': 'WhatsApp.Root.exe'},
            {'pid': 11, 'ppid': 10, 'name': 'msedgewebview2.exe'},
            {'pid': 12, 'ppid': 11, 'name': 'msedgewebview2.exe'},
            {'pid': 20, 'ppid': 30, 'name': 'msedgewebview2.exe'},
            {'pid': 30, 'ppid': 0, 'name': 'OtherApp.exe'},
            {'pid': 40, 'ppid': 41, 'name': 'msedgewebview2.exe'},
            {'pid': 41, 'ppid': 40, 'name': 'msedgewebview2.exe'},
            {'pid': 50, 'ppid': 0, 'name': 'not-whatsapp.exe'},
        ]
        self.assertEqual(resources._role_inventory(infos, 1),
                         {1: 'python', 10: 'whatsapp', 11: 'whatsapp', 12: 'whatsapp'})

    def test_process_inventory_refresh_is_not_per_sample(self):
        sampler = resources.ResourceSampler()
        own_pid = resources.os.getpid()
        proc = SimpleNamespace(info={'pid': own_pid, 'ppid': 0, 'name': 'python.exe', 'create_time': 10})
        with mock.patch.object(resources.psutil, 'process_iter', return_value=[proc]) as inventory, \
                mock.patch.object(resources.psutil, 'Process', return_value=object()):
            sampler._refresh(0)
            sampler._refresh(.25)
            sampler._refresh(.5)
            sampler._refresh(.75)
            inventory.assert_called_once()
            sampler._refresh(1)
            self.assertEqual(inventory.call_count, 2)

    def test_sampler_is_daemon_and_stop_has_bounded_join(self):
        sampler = resources.ResourceSampler()
        sampled = threading.Event()
        with mock.patch.object(sampler, '_sample', side_effect=lambda **kwargs: sampled.set()):
            self.assertIs(sampler.start(), sampler)
            self.assertTrue(sampled.wait(.5))
            self.assertTrue(sampler._thread.daemon)
            same_thread = sampler._thread
            sampler.start()
            self.assertIs(sampler._thread, same_thread)
            report = sampler.stop(timeout=.5)
            self.assertTrue(report['sampler_thread_stopped'])
            self.assertTrue(sampler._stop.is_set())


if __name__ == '__main__':
    unittest.main()
