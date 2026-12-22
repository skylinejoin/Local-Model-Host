"""Independent prototype: conservative single-job admission and pressure guard."""
from dataclasses import dataclass
import math
from enum import Enum
from collections.abc import Mapping

HOST_FIELDS = ('cpu_pct', 'ram_free_mib', 'commit_free_mib')
GPU_FIELDS = ('gpu_pct', 'vram_free_mib')


class Quality(str, Enum):
    FRESH = 'FRESH'
    STALE = 'STALE'
    ERROR = 'ERROR'
    UNKNOWN = 'UNKNOWN'
    WARMUP = 'WARMUP'


@dataclass(frozen=True)
class Reading:
    value: float | None
    query_start_ns: int
    query_end_ns: int
    source_epoch: int
    sample_id: int | None
    expires_at_ns: int | None
    quality: Quality
    observed_at_ns: int | None = None
    detail: str = ''
    source: str = ''
    sample_id_domain: str = 'collector_sequence'

    def state(self, now_ns):
        if self.quality != Quality.FRESH:
            return self.quality
        if self.sample_id is None or self.expires_at_ns is None:
            return Quality.UNKNOWN
        if now_ns < self.query_end_ns or self.query_end_ns < self.query_start_ns:
            return Quality.UNKNOWN
        if self.observed_at_ns is not None and (
                type(self.observed_at_ns) is not int
                or not 0 <= self.observed_at_ns <= self.query_end_ns):
            return Quality.UNKNOWN
        return Quality.FRESH if now_ns < self.expires_at_ns else Quality.STALE


@dataclass(frozen=True)
class Evidence:
    readings: Mapping[str, Reading]
    required: tuple[str, ...]
    gpu_batch_peak: float | None = None

    def limit(self, now_ns, required=()):
        fields = [self.readings.get(name) for name in dict.fromkeys((*self.required, *required))]
        if not fields or any(r is None or r.state(now_ns) != Quality.FRESH for r in fields):
            return None
        return min(r.expires_at_ns for r in fields)


@dataclass(frozen=True)
class Snapshot:
    cpu_pct: float
    ram_free_mib: float
    commit_free_mib: float
    gpu_pct: float | None = None
    vram_free_mib: float | None = None
    evidence: Evidence | None = None

@dataclass(frozen=True)
class Limits:
    cpu_cap_pct: int = 15
    memory_cap_mib: int = 2048
    ram_reserve_mib: int = 4096
    commit_reserve_mib: int = 4096
    vram_reserve_mib: int = 3072
    cpu_start_pct: int = 60
    cpu_stop_pct: int = 85
    gpu_start_pct: int = 45
    gpu_stop_pct: int = 85
    stable_samples: int = 3
    poll_seconds: float = 1

    def __post_init__(self):
        for key in ('cpu_cap_pct','cpu_start_pct','cpu_stop_pct','gpu_start_pct','gpu_stop_pct'):
            v = getattr(self,key)
            if type(v) is not int or not 1 <= v <= 100: raise ValueError(key)
        for key in ('memory_cap_mib','ram_reserve_mib','commit_reserve_mib','vram_reserve_mib','stable_samples'):
            v = getattr(self,key)
            if type(v) is not int or v < 1: raise ValueError(key)
        if not self.cpu_start_pct < self.cpu_stop_pct or not self.gpu_start_pct < self.gpu_stop_pct: raise ValueError('start must be lower than stop')
        if not math.isfinite(self.poll_seconds) or self.poll_seconds < .25: raise ValueError('poll_seconds')

@dataclass(frozen=True)
class Task:
    name: str
    command: list[str]
    vram_peak_mib: int = 0
    def __post_init__(self):
        if not isinstance(self.command,list) or not self.command or not all(isinstance(x,str) and x for x in self.command): raise ValueError('command must be an argv array')
        if any('\0' in arg for arg in self.command): raise ValueError('command arguments must not contain NUL')
        if type(self.vram_peak_mib) is not int or self.vram_peak_mib < 0: raise ValueError('vram_peak_mib')

def valid(n, maximum=None):
    return isinstance(n,(float,int)) and not isinstance(n,bool) and math.isfinite(n) and n >= 0 and (maximum is None or n <= maximum)

def pressure(s, l, t, *, starting, now_ns=None, required=()):
    if required or s.evidence is not None:
        names = tuple(dict.fromkeys((*HOST_FIELDS, *required,
                      *(s.evidence.required if s.evidence else ()),
                      *(GPU_FIELDS if t.vram_peak_mib else ()))))
        if s.evidence is None or now_ns is None:
            return 'telemetry UNKNOWN: missing evidence'
        for name in names:
            reading = s.evidence.readings.get(name)
            state = reading.state(now_ns) if reading else Quality.UNKNOWN
            if state != Quality.FRESH or reading.value != getattr(s, name):
                detail = f' ({reading.detail})' if reading and reading.detail else ''
                return f'{name} telemetry {state.value}{detail}'
        peak = s.evidence.gpu_batch_peak
        if peak is not None and peak >= (l.gpu_start_pct if starting else l.gpu_stop_pct):
            return 'GPU pressure'

    if not all((valid(s.cpu_pct,100),valid(s.ram_free_mib),valid(s.commit_free_mib))): return 'invalid host telemetry'
    ram_extra = l.memory_cap_mib if starting else 0
    if s.ram_free_mib < l.ram_reserve_mib + ram_extra: return 'RAM reserve'
    if s.commit_free_mib < l.commit_reserve_mib + ram_extra: return 'commit reserve'
    if s.cpu_pct >= (l.cpu_start_pct if starting else l.cpu_stop_pct): return 'CPU pressure'
    # GPU pressure applies even to CPU-only jobs: shared desktop remains priority.
    if t.vram_peak_mib or s.gpu_pct is not None or s.vram_free_mib is not None:
        if not valid(s.gpu_pct,100) or not valid(s.vram_free_mib): return 'GPU telemetry unavailable'
        if s.vram_free_mib < l.vram_reserve_mib + (t.vram_peak_mib if starting else 0): return 'VRAM reserve'
        if s.gpu_pct >= (l.gpu_start_pct if starting else l.gpu_stop_pct): return 'GPU pressure'
    return None

class Gate:
    def __init__(self, limits, task, required=()):
        self.limits, self.task, self.streak = limits, task, 0
        self.required = required
        self.seen = {}
        self.voted = {}
        self.last = {}

    def observe(self, s, now_ns=None):
        why = pressure(s, self.limits, self.task, starting=True, now_ns=now_ns, required=self.required)
        if s.evidence is None:
            self.streak = 0 if why else self.streak + 1
            return self.streak >= self.limits.stable_samples, why

        ids = {}
        advanced_epoch = False
        for name in dict.fromkeys((*HOST_FIELDS, *self.required, *s.evidence.required)):
            r = s.evidence.readings.get(name)
            if r is None or r.sample_id is None:
                continue
            key = (r.source_epoch, r.sample_id)
            old = self.seen.get(name)
            if old is not None:
                if key < old:
                    why = why or f'{name} telemetry UNKNOWN (out of order)'
                    continue
                if key == old and r != self.last[name]:
                    why = why or f'{name} telemetry UNKNOWN (conflicting duplicate)'
                    continue
                advanced_epoch |= key[0] > old[0]
            ids[name] = key
            self.last[name] = r
            self.seen[name] = key
        if advanced_epoch:
            self.streak = 0
            self.voted = dict(self.seen)
        if why:
            self.streak = 0
            # Sample IDs already seen during a fault cannot kick off recovery.
            self.voted = dict(self.seen)
        elif ids and all(key > self.voted.get(name, (-1, -1)) for name, key in ids.items()):
            self.streak += 1
            self.voted = ids
        return self.streak >= self.limits.stable_samples, why
