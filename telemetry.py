"""Host telemetry with per-source evidence; unknown is never spare capacity."""
import ctypes as C
from ctypes import wintypes as W
import os
import time
import math
import subprocess
import csv
import io
from types import MappingProxyType

from policy import Evidence, GPU_FIELDS, HOST_FIELDS, Quality, Reading, Snapshot
from telemetry_cupti import (PROFILE as CUPTI_PROFILE, SOURCE as CUPTI_SOURCE,
                             CuptiError, PMCollector, preload_verified_nvml)

# Experimental hard TTL limits. They do not change the controller poll interval.
HOST_TTL_NS = 250_000_000
GPU_TTL_NS = 400_000_000
CPU_MIN_WINDOW_NS = 100_000_000
MIB = 1048576


class Memory(C.Structure):
    _fields_ = [('length', W.DWORD), ('load', W.DWORD)] + [
        (n, C.c_ulonglong) for n in ('total_phys', 'avail_phys', 'total_page',
                                    'avail_page', 'total_virtual', 'avail_virtual', 'avail_extended')]


class VerifiedUnixSampleClock:
    """Opt-in only after validating the NVML source's Unix-us clock on this driver."""

    def __init__(self, clock_ns, wall_ns=time.time_ns):
        self.clock_ns, self.wall_ns = clock_ns, wall_ns
        self.offset = None
        self.revoked = False

    def _revoke(self, reason):
        self.revoked = True
        self.offset = None
        raise ValueError(reason)

    def __call__(self, stamp_us, query_begin, query_end):
        # A contradiction invalidates the opt-in qualification, not just one
        # reading. Normal warmup cannot independently re-qualify this clock.
        if self.revoked:
            return None
        a = self.clock_ns()
        wall = self.wall_ns()
        b = self.clock_ns()
        # Reject unreliable clock correlation rather than refreshing validity.
        if not 0 <= query_begin <= query_end <= a <= b or b - a > 2_000_000:
            self._revoke('cannot bound clock correlation')
        lo, hi = a - wall, b - wall
        previous, self.offset = self.offset, (lo, hi)
        if previous is None:
            return None
        if lo > previous[1] + 5_000_000 or hi < previous[0] - 5_000_000:
            self._revoke('wall/monotonic clock correlation shifted')
        stamp_ns = stamp_us * 1000
        earliest = stamp_ns + min(lo, previous[0]) - 5_000_000
        latest = stamp_ns + max(hi, previous[1]) + 5_000_000
        # Prove the entire observation-time interval precedes API return.
        # A delayed clock correlation cannot make a future sample valid.
        if earliest < 0 or latest > query_end:
            self._revoke('NVML sample time not proven before query return')
        return earliest


class NvmlSource:
    """NVML CPU timestamp is a source cursor, not a proven monotonic time."""

    def __init__(self, api, gpu_uuid, *, verified_sample_clock=None):
        self.api = api
        self.gpu_uuid = gpu_uuid
        self.device = None
        self._initialized = False
        self.verified_sample_clock = verified_sample_clock
        self.epoch = 0
        self.cursor = 0
        self.warmed = False
        self.last = None

    def sample(self, clock_ns):
        t0 = clock_ns()
        peak = None
        try:
            if not self._initialized:
                self.api.nvmlInit()
                self._initialized = True
            if self.device is None:
                self.device = self.api.nvmlDeviceGetHandleByUUID(self.gpu_uuid)
            free = self.api.nvmlDeviceGetMemoryInfo(self.device).free / MIB
            mem_end = clock_ns()
            try:
                kind, samples = self.api.nvmlDeviceGetSamples(
                    self.device, self.api.NVML_GPU_UTILIZATION_SAMPLES, self.cursor)
            except self.api.NVMLError_NotFound:
                samples = []
            end = clock_ns()
            if samples and kind != self.api.NVML_VALUE_TYPE_UNSIGNED_INT:
                raise ValueError('unexpected NVML utilization sample type')
            ordered = sorted((int(s.timeStamp), int(s.sampleValue.uiVal)) for s in samples)
            if (any(stamp <= self.cursor or not 0 <= v <= 100 for stamp, v in ordered)
                    or len({stamp for stamp, _ in ordered}) != len(ordered)):
                raise ValueError('NVML sample identity did not advance consistently')
            if not self.warmed:
                if ordered:
                    self.cursor = ordered[-1][0]
                    self.warmed = True
                self.last = Reading(None, mem_end, end, self.epoch, None, None, Quality.WARMUP,
                                    detail='waiting for first post-baseline NVML sample', source='NVML')
            elif ordered:
                self.cursor, value = ordered[-1]
                peak = max(v for _, v in ordered)
                lower = self.verified_sample_clock(self.cursor, mem_end, end) if self.verified_sample_clock else None
                if type(lower) is int and 0 <= lower <= end:
                    self.last = Reading(value, mem_end, end, self.epoch, self.cursor,
                                        lower + GPU_TTL_NS, Quality.FRESH, source='NVML',
                                        sample_id_domain='nvml_cpu_us')
                else:
                    revoked = isinstance(self.verified_sample_clock, VerifiedUnixSampleClock) and self.verified_sample_clock.revoked
                    detail = ('NVML sample clock profile revoked' if revoked else
                              'NVML sample clock is not validated')
                    self.last = Reading(value, mem_end, end, self.epoch, self.cursor, None,
                                        Quality.UNKNOWN, detail=detail,
                                        source='NVML', sample_id_domain='nvml_cpu_us')
            return free, t0, mem_end, self.last, peak
        except (self.api.NVMLError, OSError, ValueError, AttributeError, TypeError) as error:
            self.reset()
            end = clock_ns()
            unsupported = isinstance(error, (self.api.NVMLError_NotSupported, AttributeError))
            return None, t0, end, Reading(None, t0, end, self.epoch, None, None,
                       Quality.UNKNOWN if unsupported else Quality.ERROR, detail=type(error).__name__,
                       source='NVML'), None

    def reset(self):
        self.epoch += 1
        if isinstance(self.verified_sample_clock, VerifiedUnixSampleClock):
            self.verified_sample_clock.offset = None
        self.device = self.last = None
        self.cursor = 0
        self.warmed = False

    def close(self):
        if self._initialized:
            self._initialized = False
            try:
                self.api.nvmlShutdown()
            except self.api.NVMLError:
                # Driver shutdown is separate from application tree cleanup.
                pass


class Sensors:
    def __init__(self, gpu_uuid=None, *, nvml_sample_clock=None):
        import psutil
        if os.name != 'nt':
            raise RuntimeError('live mode is Windows-only')
        self.ps, self.uuid = psutil, gpu_uuid
        self.k = C.WinDLL('kernel32', use_last_error=True)
        self.k.GlobalMemoryStatusEx.argtypes = [C.POINTER(Memory)]
        self.k.GlobalMemoryStatusEx.restype = W.BOOL
        self._configure(time.monotonic_ns)
        if nvml_sample_clock not in (None, 'verified-unix-us', CUPTI_PROFILE):
            raise ValueError('unknown NVML sample clock profile')
        self.cupti_profile = nvml_sample_clock == CUPTI_PROFILE
        if gpu_uuid:
            try:
                import pynvml
                if self.cupti_profile:
                    preload_verified_nvml(pynvml)
            except ImportError:
                pass
            except (CuptiError, OSError, AttributeError, TypeError, ValueError) as error:
                if not self.cupti_profile:
                    raise
                self.cupti_fault = str(error)[:350]
            else:
                mapping = VerifiedUnixSampleClock(self.clock_ns) if nvml_sample_clock == 'verified-unix-us' else None
                self.nvml = NvmlSource(pynvml, gpu_uuid, verified_sample_clock=mapping)

    def _configure(self, clock_ns):
        self.clock_ns = clock_ns
        self.required = HOST_FIELDS + (GPU_FIELDS if self.uuid else ())
        self.nvml = None
        self.cupti_profile = False
        self.cupti = None
        self.cupti_fault = None
        self.serial = 0
        self.cpu_last_call = None
        self.cpu = None
        self.cpu_epoch = 0
        self.host_epoch = 0
        self.host_failed = False

    def _cpu(self):
        t0 = self.clock_ns()
        if self.cpu_last_call is not None and t0 - self.cpu_last_call < CPU_MIN_WINDOW_NS:
            return self.cpu
        try:
            cpu = self.ps.cpu_percent(None)
        except (OSError, RuntimeError) as error:
            t1 = self.clock_ns()
            self.cpu_last_call = None
            self.cpu_epoch += 1
            return Reading(None, t0, t1, self.cpu_epoch, None, None, Quality.ERROR,
                           detail=type(error).__name__, source='psutil')
        t1 = self.clock_ns()
        warm = self.cpu_last_call is None
        self.cpu_last_call = t1
        self.cpu = Reading(None if warm else cpu, t0, t1, self.cpu_epoch,
                           None if warm else self.serial, None if warm else t0 + HOST_TTL_NS,
                           Quality.WARMUP if warm else Quality.FRESH, source='psutil')
        return self.cpu

    def _smi(self, t0, fallback=None):
        # CUPTI can run inside a privileged GPU-only Worker. Never launch a
        # PATH-resolved diagnostic executable there, even on an NVML failure.
        if self.cupti_profile:
            self.cupti_fault = self.cupti_fault or 'NVML unavailable; executable fallback disabled for CUPTI'
            if self.cupti is not None:
                self.cupti.close()
                self.cupti = None
            end = self.clock_ns()
            epoch = fallback.source_epoch if fallback else 0
            return (Reading(None, t0, end, 0, None, None, Quality.UNKNOWN,
                            detail=self.cupti_fault, source=CUPTI_SOURCE),
                    Reading(None, t0, end, epoch, None, None, Quality.UNKNOWN,
                            detail=self.cupti_fault, source='NVML memory'))
        gpu = vram = None
        state = Quality.UNKNOWN
        detail = 'nvidia-smi has no source sample timestamp or identity'
        try:
            r = subprocess.run(['nvidia-smi', '-i', self.uuid,
                                '--query-gpu=uuid,utilization.gpu,memory.free',
                                '--format=csv,noheader,nounits'],
                               capture_output=True, text=True, timeout=1, check=True)
            rows = list(csv.reader(io.StringIO(r.stdout), skipinitialspace=True))
            if len(rows) != 1 or len(rows[0]) != 3 or rows[0][0].strip() != self.uuid:
                raise ValueError('unexpected GPU')
            gpu, vram = map(float, rows[0][1:])
            if not (0 <= gpu <= 100 and math.isfinite(vram) and vram >= 0):
                raise ValueError('invalid GPU reading')

        except (OSError, subprocess.SubprocessError, ValueError) as error:
            state = Quality.ERROR
            gpu = vram = None
            detail = type(error).__name__
        if fallback:
            detail = f'{fallback.detail}; {detail}'
        end = self.clock_ns()
        epoch = fallback.source_epoch if fallback else 0
        return (Reading(gpu, t0, end, epoch, None, None, state, detail=detail, source='nvidia-smi'),
                Reading(vram, t0, end, epoch, None, None, state, detail=detail, source='nvidia-smi'))

    def _cupti_reading(self, nvml_peak):
        t0 = self.clock_ns()
        try:
            if self.cupti_fault:
                raise CuptiError(self.cupti_fault)
            driver = self.nvml.api.nvmlSystemGetDriverVersion()
            if isinstance(driver, bytes):
                driver = driver.decode('ascii')
            if driver != '621.47':
                raise CuptiError('unqualified NVIDIA driver for experimental CUPTI profile')
            if self.cupti is None:
                self.cupti = PMCollector(self.uuid, clock=self.clock_ns)
            sample = self.cupti.sample()
            # Old NVML values never grant freshness; they can only add a
            # conservative pressure veto to the new, bounded CUPTI reading.
            raw = self.nvml.api.nvmlDeviceGetUtilizationRates(self.nvml.device).gpu
            end = self.clock_ns()
            if not 0 <= raw <= 100 or end >= sample.expires_at:
                raise CuptiError('invalid veto or expired capture')
            value = max(sample.value, raw, nvml_peak or 0)
            return Reading(value, sample.begin, end, 0, sample.sample_id,
                           sample.expires_at, Quality.FRESH,
                           detail='experimental GR/SM device cycles; NVML busy veto only',
                           source=CUPTI_SOURCE, sample_id_domain='cupti_capture_epoch')
        except (CuptiError, OSError, ValueError, AttributeError, TypeError,
                self.nvml.api.NVMLError) as error:
            self.cupti_fault = str(error)[:350]
            # Never recover a failed privilege/sampling profile automatically.
            if self.cupti is not None:
                self.cupti.close()
                self.cupti = None
            return Reading(None, t0, self.clock_ns(), 0, None, None,
                           Quality.UNKNOWN, detail=self.cupti_fault, source=CUPTI_SOURCE)

    def _host_readings(self):
        cpu = self._cpu()
        t0 = self.clock_ns()
        memory = Memory()
        memory.length = C.sizeof(memory)
        ok = self.k.GlobalMemoryStatusEx(C.byref(memory))
        end = self.clock_ns()
        if not ok and not self.host_failed:
            self.host_epoch += 1
        self.host_failed = not ok

        def mem(v):
            return Reading(v / MIB if ok else None, t0, end, self.host_epoch,
                           self.serial if ok else None, t0 + HOST_TTL_NS if ok else None,
                           Quality.FRESH if ok else Quality.ERROR,
                           detail='' if ok else 'GlobalMemoryStatusEx failed', source='GlobalMemoryStatusEx')

        return dict(cpu_pct=cpu, ram_free_mib=mem(memory.avail_phys),
                    commit_free_mib=mem(memory.avail_page))

    def _gpu_readings(self):
        readings = {}
        peak = None
        if self.uuid:
            if self.nvml is not None:
                free, a, b, utilization, peak = self.nvml.sample(self.clock_ns)
                if free is not None:
                    memory_epoch = utilization.source_epoch
                    if self.cupti_profile:
                        utilization = self._cupti_reading(peak)
                        peak = utilization.value
                        # Capture takes ~125ms. Query VRAM afresh after the
                        # GPU session; never refresh the prior value's TTL.
                        a = self.clock_ns()
                        try:
                            free = self.nvml.api.nvmlDeviceGetMemoryInfo(self.nvml.device).free / MIB
                            if not math.isfinite(free) or free < 0: raise ValueError('invalid VRAM memory')
                        except (self.nvml.api.NVMLError, OSError, ValueError, AttributeError, TypeError) as error:
                            b = self.clock_ns()
                            readings['vram_free_mib'] = Reading(None,a,b,memory_epoch,None,None,Quality.ERROR,
                                                               detail=type(error).__name__,source='NVML memory')
                        else:
                            b = self.clock_ns()
                    readings['gpu_pct'] = utilization
                    if 'vram_free_mib' not in readings:
                        readings['vram_free_mib'] = Reading(free,a,b,memory_epoch,self.serial,a+HOST_TTL_NS,
                                                            Quality.FRESH,source='NVML memory')
                else:
                    readings['gpu_pct'], readings['vram_free_mib'] = self._smi(self.clock_ns(), utilization)
            else:
                readings['gpu_pct'], readings['vram_free_mib'] = self._smi(self.clock_ns())
        return readings, peak

    def sample(self):
        self.serial += 1
        if self.cupti_profile and self.uuid:
            # The slower profile establishes fresh host and memory evidence
            # after its independent GPU session. Preserve all actual source
            # timestamps and TTLs, including cached CPU identity.
            gpu,peak=self._gpu_readings()
            readings=self._host_readings()
        else:
            readings=self._host_readings()
            gpu,peak=self._gpu_readings()
        readings.update(gpu)
        evidence = Evidence(MappingProxyType(readings), self.required, peak)
        return Snapshot(*(readings[k].value if k in readings else None for k in (*HOST_FIELDS, *GPU_FIELDS)),
                        evidence=evidence)

    def close(self):
        try:
            if self.cupti:
                self.cupti.close()
        finally:
            if self.nvml:
                self.nvml.close()
