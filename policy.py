"""Independent prototype: conservative single-job admission and pressure guard."""
from dataclasses import dataclass
import math

@dataclass(frozen=True)
class Snapshot:
    cpu_pct: float
    ram_free_mib: float
    commit_free_mib: float
    gpu_pct: float | None = None
    vram_free_mib: float | None = None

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
        if type(self.vram_peak_mib) is not int or self.vram_peak_mib < 0: raise ValueError('vram_peak_mib')

def valid(n, maximum=None):
    return isinstance(n,(float,int)) and not isinstance(n,bool) and math.isfinite(n) and n >= 0 and (maximum is None or n <= maximum)

def pressure(s, l, t, *, starting):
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
    def __init__(self, limits, task): self.limits, self.task, self.streak = limits, task, 0
    def observe(self,s):
        why = pressure(s,self.limits,self.task,starting=True)
        self.streak = 0 if why else self.streak + 1
        return self.streak >= self.limits.stable_samples, why
