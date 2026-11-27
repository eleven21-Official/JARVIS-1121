"""Low-rate, text-free resource sampling for WhatsApp performance runs.

Process CPU percent uses psutil's convention: one busy logical CPU is 100%.
The additional host-capacity value divides this by the logical CPU count.
Process I/O is not necessarily physical disk I/O; system disk totals include
other programs. Missing counters remain unknown rather than becoming zero.
"""
from __future__ import annotations

from collections import Counter
import os
import threading
import time

import psutil


_HOST_NAMES = {'whatsapp.exe', 'whatsapp.root.exe'}


def _cpu_parts(value):
    fields = value._asdict()
    total = sum(fields.values()) - fields.get('guest', 0) - fields.get('guest_nice', 0)
    idle = fields.get('idle', 0) + fields.get('iowait', 0)
    return total, idle


def _role_inventory(infos, own_pid):
    """Select our Python process and real WhatsApp hosts/WebView descendants."""
    by_pid = {p['pid']: p for p in infos}
    roots = {pid for pid, p in by_pid.items() if (p.get('name') or '').casefold() in _HOST_NAMES}
    selected = {}
    if own_pid in by_pid:
        selected[own_pid] = 'python'
    for pid, item in by_pid.items():
        if pid in roots:
            selected[pid] = 'whatsapp'
        elif (item.get('name') or '').casefold() == 'msedgewebview2.exe':
            current, seen = item.get('ppid'), set()
            for _ in range(16):
                if not current or current in seen:
                    break
                if current in roots:
                    selected[pid] = 'whatsapp'
                    break
                seen.add(current)
                parent = by_pid.get(current)
                current = parent.get('ppid') if parent else None
    return selected


class ResourceSampler:
    """Context manager with a nonblocking daemon sampler and bounded shutdown.

    Usage::

        with ResourceSampler() as resources:
            run_benchmark()
        report['resources'] = resources.summary()

    No UI, command lines, environments, window titles, chat text or credentials
    are inspected. Process inventory is refreshed at most once per second.
    """

    def __init__(self, interval=0.25, refresh_interval=1.0):
        self.interval = max(0.1, float(interval))
        self.refresh_interval = max(1.0, float(refresh_interval))
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self._started = None
        self._ended = None
        self._first_sample = None
        self._last_sample = None
        self._last_inventory = None
        self._active = {}
        self._seen = {}
        self._previous_cpu = {}
        self._previous_io = {}
        self._cpu_seconds = {'python': None, 'whatsapp': None}
        self._peak_cpu = {'python': None, 'whatsapp': None}
        self._peak_rss = {'python': None, 'whatsapp': None}
        self._io = {role: {'read_bytes': None, 'write_bytes': None} for role in ('python', 'whatsapp')}
        self._errors = Counter()
        self._samples = 0
        self._partial_rss_samples = Counter()
        self._overhead = 0.0
        self._system_previous_cpu = None
        self._system_cpu_busy = 0.0
        self._system_cpu_total = 0.0
        self._system_cpu_peak = None
        self._available_min = None
        self._memory_percent_peak = None
        self._system_disk_start = None
        self._system_disk_last = None
        self._system_disk_samples = 0
        self._logical_cpus = psutil.cpu_count(logical=True)

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc_value, traceback):
        self.stop()

    def start(self):
        if self._thread is not None:
            return self
        self._started = time.perf_counter()
        self._thread = threading.Thread(target=self._run, daemon=True, name='whatsapp-resources')
        self._thread.start()
        return self

    def stop(self, timeout=1.0):
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(max(0.0, min(2.0, float(timeout))))
        if self._ended is None:
            self._ended = time.perf_counter()
        return self.summary()

    def _run(self):
        try:
            self._sample(refresh=True)
            while not self._stop.wait(self.interval):
                self._sample(refresh=True)
            self._sample(refresh=False)
        except Exception as exc:
            with self._lock:
                self._errors['sampler:' + type(exc).__name__] += 1

    def _refresh(self, now):
        if self._last_inventory is not None and now - self._last_inventory < self.refresh_interval:
            return
        self._last_inventory = now
        try:
            infos = []
            for proc in psutil.process_iter(['pid', 'ppid', 'name', 'create_time']):
                try:
                    infos.append(dict(proc.info))
                except (psutil.Error, OSError):
                    continue
            # Some restricted process iterators omit even their own process.
            if not any(p['pid'] == os.getpid() for p in infos):
                own = psutil.Process(os.getpid())
                infos.append({'pid': own.pid, 'ppid': own.ppid(), 'name': own.name(),
                              'create_time': own.create_time()})
            roles = _role_inventory(infos, os.getpid())
            by_pid = {p['pid']: p for p in infos}
            active, seen = {}, {}
            for pid, role in sorted(roles.items(), key=lambda pair: (pair[1] != 'python', pair[0]))[:64]:
                item = by_pid[pid]
                created = item.get('create_time')
                if created is None:
                    with self._lock:
                        self._errors[role + ':identity_unavailable'] += 1
                    continue
                identity = (pid, created)
                try:
                    active[identity] = (role, psutil.Process(pid))
                except psutil.Error as exc:
                    with self._lock:
                        self._errors[role + ':inventory:' + type(exc).__name__] += 1
                    continue
                seen[identity] = {'pid': pid, 'created': created,
                                  'name': item.get('name'), 'role': role}
            self._active = active
            with self._lock:
                self._seen.update(seen)
                if len(roles) > 64:
                    self._errors['inventory:truncated'] += 1
        except Exception as exc:
            with self._lock:
                self._errors['inventory:' + type(exc).__name__] += 1

    def _sample(self, refresh=True):
        started = time.perf_counter()
        if refresh:
            self._refresh(started)
        elapsed = started - self._last_sample if self._last_sample is not None else None
        cpu_delta = {'python': None, 'whatsapp': None}
        rss = {'python': None, 'whatsapp': None}
        io_delta = {role: {'read_bytes': None, 'write_bytes': None} for role in ('python', 'whatsapp')}
        partial = set()
        errors = Counter()
        for identity, (role, proc) in tuple(self._active.items()):
            try:
                # A PID may be reused between inventory refreshes.
                if proc.create_time() != identity[1]:
                    errors[role + ':identity_changed'] += 1
                    partial.add(role)
                    continue
                with proc.oneshot():
                    try:
                        value = proc.cpu_times()
                        cpu = float(value.user + value.system)
                        old = self._previous_cpu.get(identity)
                        self._previous_cpu[identity] = cpu
                        if old is not None and cpu >= old:
                            cpu_delta[role] = (cpu_delta[role] or 0.0) + cpu - old
                    except (psutil.Error, OSError, AttributeError) as exc:
                        errors[role + ':cpu:' + type(exc).__name__] += 1
                    try:
                        memory = proc.memory_info().rss
                        rss[role] = (rss[role] or 0) + int(memory)
                    except (psutil.Error, OSError, AttributeError) as exc:
                        partial.add(role)
                        errors[role + ':rss:' + type(exc).__name__] += 1
                    try:
                        current = proc.io_counters()
                        current = (int(current.read_bytes), int(current.write_bytes))
                        previous = self._previous_io.get(identity)
                        self._previous_io[identity] = current
                        if previous is not None:
                            for index, key in enumerate(('read_bytes', 'write_bytes')):
                                if current[index] >= previous[index]:
                                    io_delta[role][key] = (io_delta[role][key] or 0) + current[index] - previous[index]
                    except (psutil.Error, OSError, AttributeError) as exc:
                        errors[role + ':io:' + type(exc).__name__] += 1
            except (psutil.Error, OSError) as exc:
                partial.add(role)
                errors[role + ':process:' + type(exc).__name__] += 1
        system = {}
        for key, getter in (('cpu', psutil.cpu_times), ('memory', psutil.virtual_memory),
                            ('disk', psutil.disk_io_counters)):
            try:
                system[key] = getter()
            except (psutil.Error, OSError, AttributeError) as exc:
                errors['system:' + key + ':' + type(exc).__name__] += 1
        with self._lock:
            self._samples += 1
            self._first_sample = started if self._first_sample is None else self._first_sample
            self._last_sample = started
            self._errors.update(errors)
            self._partial_rss_samples.update(partial)
            for role in ('python', 'whatsapp'):
                delta = cpu_delta[role]
                if delta is not None:
                    self._cpu_seconds[role] = (self._cpu_seconds[role] or 0.0) + delta
                    if elapsed and elapsed > 0:
                        percent = delta / elapsed * 100.0
                        self._peak_cpu[role] = max(self._peak_cpu[role] or 0.0, percent)
                if rss[role] is not None:
                    self._peak_rss[role] = max(self._peak_rss[role] or 0, rss[role])
                for key, delta in io_delta[role].items():
                    if delta is not None:
                        self._io[role][key] = (self._io[role][key] or 0) + delta
            if system.get('cpu') is not None:
                current = _cpu_parts(system['cpu'])
                if self._system_previous_cpu is not None:
                    total = current[0] - self._system_previous_cpu[0]
                    busy = total - (current[1] - self._system_previous_cpu[1])
                    if total > 0 and 0 <= busy <= total:
                        self._system_cpu_total += total
                        self._system_cpu_busy += busy
                        self._system_cpu_peak = max(self._system_cpu_peak or 0.0, busy / total * 100.0)
                self._system_previous_cpu = current
            if system.get('memory') is not None:
                memory = system['memory']
                self._available_min = memory.available if self._available_min is None else min(self._available_min, memory.available)
                self._memory_percent_peak = max(self._memory_percent_peak or 0.0, float(memory.percent))
            if system.get('disk') is not None:
                disk = system['disk']
                pair = (int(disk.read_bytes), int(disk.write_bytes))
                if self._system_disk_start is None:
                    self._system_disk_start = pair
                self._system_disk_last = pair
                self._system_disk_samples += 1
            self._overhead += time.perf_counter() - started

    def summary(self):
        def rounded(value, digits=3):
            return None if value is None else round(value, digits)
        with self._lock:
            observed = (self._last_sample - self._first_sample
                        if self._last_sample is not None and self._first_sample is not None else None)
            groups = {}
            for role in ('python', 'whatsapp'):
                count = sum(item['role'] == role for item in self._seen.values())
                cpu = self._cpu_seconds[role]
                average = cpu / observed * 100.0 if cpu is not None and observed and observed > 0 else None
                groups[role] = {
                    'processes_seen': count,
                    'availability': 'observed' if count else 'not_observed',
                    'cpu_seconds': rounded(cpu),
                    'cpu_percent_one_logical_cpu': rounded(average),
                    'cpu_percent_host_capacity': rounded(average / self._logical_cpus) if average is not None and self._logical_cpus else None,
                    'peak_cpu_percent_one_logical_cpu': rounded(self._peak_cpu[role]),
                    'peak_observed_rss_mb': rounded(self._peak_rss[role] / 1048576) if self._peak_rss[role] is not None else None,
                    'partial_rss_samples': self._partial_rss_samples[role],
                    'io_read_bytes': self._io[role]['read_bytes'],
                    'io_write_bytes': self._io[role]['write_bytes'],
                }
            disk_delta = None
            if self._system_disk_samples >= 2 and self._system_disk_start is not None and self._system_disk_last is not None:
                read = self._system_disk_last[0] - self._system_disk_start[0]
                write = self._system_disk_last[1] - self._system_disk_start[1]
                if read >= 0 and write >= 0:
                    disk_delta = {'read_bytes': read, 'write_bytes': write}
            end = self._ended if self._ended is not None else time.perf_counter()
            return {
                'duration_seconds': rounded(end - self._started) if self._started is not None else None,
                'observed_seconds': rounded(observed), 'samples': self._samples,
                'sample_interval_seconds': self.interval, 'logical_cpu_count': self._logical_cpus,
                'sampler_cpu_note': 'Process CPU uses one logical CPU = 100%; host capacity is normalized.',
                'sampler_rss_note': 'RSS is summed across observed processes; shared pages may be counted more than once.',
                'sampling_wall_seconds': rounded(self._overhead),
                'groups': groups,
                'system': {
                    'cpu_percent': rounded(self._system_cpu_busy / self._system_cpu_total * 100.0) if self._system_cpu_total else None,
                    'peak_cpu_percent': rounded(self._system_cpu_peak),
                    'minimum_available_memory_mb': rounded(self._available_min / 1048576) if self._available_min is not None else None,
                    'peak_used_memory_percent': rounded(self._memory_percent_peak),
                    'disk_io_delta_includes_other_apps': disk_delta,
                },
                'processes': sorted(self._seen.values(), key=lambda item: (item['role'], item['pid'], item['created'])),
                'unavailable_counters': dict(self._errors),
                'sampler_thread_stopped': self._thread is None or not self._thread.is_alive(),
            }
