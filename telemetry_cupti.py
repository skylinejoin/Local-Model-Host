"""Experimental CUPTI PM device sampler with bounded independent acquisition epochs.

Requires the optional NVIDIA nvidia-cuda-cupti Windows wheel. No privileged
elevation or system-policy changes are performed by this module. The measured
metric is max(GR active cycles, SM active cycles), not NVML kernel busy percent.
The experimental caller must explicitly select this distinct measurement profile.
All GPU operations belong in the isolated telemetry worker.
"""
import ctypes as C
from ctypes import wintypes as W
import importlib.metadata
import math
import os
from pathlib import Path
import time
import uuid
from dataclasses import dataclass

GR = 'gr__cycles_active.avg.pct_of_peak_sustained_elapsed'
SM = 'sm__cycles_active.avg.pct_of_peak_sustained_elapsed'
DURATION = 'gpu__time_duration.sum'
METRICS = (GR, SM, DURATION)
INTERVAL_NS = 10_000_000
SESSION_NS = 125_000_000
TTL_NS = 400_000_000
SOURCE = 'CUPTI PM experimental'
PROFILE = 'experimental-cupti-pm-v1'
# Only the exact NVIDIA library release exercised by the native diagnostic.
PACKAGE_VERSION = '13.5.76'
NVML_PACKAGE_VERSION = '13.620.70'
CUPTI_VERSION = 130501
# Never search inherited PATH, working directory or application directories
# to resolve the system driver in the elevated sampling Worker.
LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800
LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR = 0x00000100
LOAD_LIBRARY_SEARCH_USER_DIRS = 0x00000400
SYSTEM_DRIVER_FLAGS = LOAD_LIBRARY_SEARCH_SYSTEM32 | LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR
S, V, I, U, U64, B, STR = C.c_size_t, C.c_void_p, C.c_int, C.c_uint32, C.c_uint64, C.c_uint8, C.c_char_p
STRS, DBL = C.POINTER(STR), C.POINTER(C.c_double)

class CuptiError(RuntimeError):
    pass


def system_directory():
    """Obtain the Windows system directory from Win32, not process environment."""
    k = C.WinDLL('kernel32.dll', use_last_error=True,
                 winmode=LOAD_LIBRARY_SEARCH_SYSTEM32)
    f = k.GetSystemDirectoryW
    f.argtypes, f.restype = [W.LPWSTR, W.UINT], W.UINT
    buffer = C.create_unicode_buffer(32768)
    n = f(buffer, len(buffer))
    if not 0 < n < len(buffer):
        raise CuptiError('system driver directory unavailable')
    directory = Path(buffer.value)
    if not directory.is_absolute():
        raise CuptiError('system driver directory is not absolute')
    return directory


def system_driver_path(name):
    if name not in ('nvml.dll', 'nvcuda.dll'):
        raise CuptiError('unexpected system driver name')
    return system_directory() / name


def module_path(handle):
    k = C.WinDLL('kernel32.dll', use_last_error=True,
                 winmode=LOAD_LIBRARY_SEARCH_SYSTEM32)
    f = k.GetModuleFileNameW
    f.argtypes, f.restype = [W.HMODULE, W.LPWSTR, W.DWORD], W.DWORD
    buffer = C.create_unicode_buffer(32768)
    n = f(handle, buffer, len(buffer))
    if not 0 < n < len(buffer):
        raise CuptiError('cannot verify loaded module identity')
    return Path(buffer.value).resolve(strict=True)


def verify_module_path(library, expected):
    actual = module_path(library._handle)
    expected = Path(expected).resolve(strict=True)
    if actual != expected and not os.path.samefile(actual, expected):
        raise CuptiError('loaded module path does not match qualified library')


def restrict_worker_dll_search():
    """Process-local DLL policy for the disposable GPU-only Worker.

    A vendor DLL may itself dynamically load another library by basename.
    Exclude cwd, application directory and PATH from that default search;
    enable only System32 and explicitly added trusted SDK directories.
    No registry or machine-wide setting is modified.
    """
    k = C.WinDLL('kernel32.dll', use_last_error=True,
                 winmode=LOAD_LIBRARY_SEARCH_SYSTEM32)
    f = k.SetDefaultDllDirectories
    f.argtypes, f.restype = [W.DWORD], W.BOOL
    if not f(LOAD_LIBRARY_SEARCH_SYSTEM32 | LOAD_LIBRARY_SEARCH_USER_DIRS):
        raise CuptiError('cannot restrict Worker DLL search')


def preload_verified_nvml(api):
    """Pin the qualified binding and prevent its env-derived DLL fallback.

    The tested nvidia-ml-py implementation skips _LoadNvmlLibrary's WINDIR /
    ProgramFiles lookup when nvmlLib already contains a library handle.
    Require a clean binding, load only the Windows system driver, and fail
    closed on a different binding version rather than guessing its internals.
    """
    try:
        version = importlib.metadata.version('nvidia-ml-py')
    except importlib.metadata.PackageNotFoundError as exc:
        raise CuptiError('qualified NVML binding missing') from exc
    if version != NVML_PACKAGE_VERSION or not hasattr(api, 'nvmlLib') or api.nvmlLib is not None:
        raise CuptiError('unqualified or previously loaded NVML binding')
    expected = system_driver_path('nvml.dll')
    library = C.CDLL(str(expected), winmode=SYSTEM_DRIVER_FLAGS)
    verify_module_path(library, expected)
    api.nvmlLib = library

@dataclass(frozen=True)
class Capture:
    begin: int
    end: int
    sample_id: int
    value: float
    expires_at: int

def validate_windows(*, begin, started, stopping, stopped, end, reason, overflow, complete, populated, rows):
    """Return max GR/SM across new complete windows, or refuse the epoch.

    begin is a conservative observation-time lower bound from this newly
    created hardware session, not an assertion about the GPU clock epoch.
    Empirical QPC alignment is checked only to reject contradictions.
    """
    if not all(type(t) is int for t in (begin, started, stopping, stopped, end)):
        raise CuptiError('invalid session clock')
    if not 0 < begin <= started <= stopping <= stopped <= end < begin + TTL_NS:
        raise CuptiError('invalid/expired capture session')
    if overflow != 0 or reason != 2 or complete != populated or complete != len(rows):
        raise CuptiError('incomplete/overflowed capture')
    if len(rows) < 3 or rows[0][0] != 0:
        raise CuptiError('missing partial or full sample windows')
    prev = rows[0][1]
    if not begin <= prev <= stopped or prev-begin > 2*INTERVAL_NS:
        raise CuptiError('initial sample outside session')
    peak = 0.
    for a,b,gr,sm in rows[1:]:
        if type(a) is not int or type(b) is not int or not begin <= a < b <= stopped:
            raise CuptiError('window outside session')
        if a != prev or not .95*INTERVAL_NS <= b-a <= 1.05*INTERVAL_NS:
            raise CuptiError('window gap, replay or wrong duration')
        if any(type(x) not in (float,int) or not math.isfinite(x) or not 0<=x<=100 for x in (gr,sm)):
            raise CuptiError('invalid metric')
        peak=max(peak,gr,sm)
        prev=b
    if stopping-prev>2*INTERVAL_NS:
        raise CuptiError('session tail not covered')
    return peak

class PMCollector:
    def __init__(self, gpu_uuid, *, clock=time.monotonic_ns, qpc=time.perf_counter_ns, sleep=time.sleep, dll_directory=None):
        self.clock,self.qpc,self.sleep=clock,qpc,sleep
        # Python 3.11 Windows monotonic is GetTickCount64 (coarse), whereas
        # perf_counter is QPC. Do not compare native sample timestamps with
        # the policy clock. Charge one conservative policy-clock tick.
        self.policy_margin=max(1, math.ceil(time.get_clock_info('monotonic').resolution*1e9))
        self.counter=0
        self.host=None
        self.dll_handle=None
        self.failed=False
        if os.name!='nt':
            raise CuptiError('Windows-only CUPTI profile')
        restrict_worker_dll_search()
        if dll_directory is None:
            try:
                dist=importlib.metadata.distribution('nvidia-cuda-cupti')
            except importlib.metadata.PackageNotFoundError as exc:
                raise CuptiError('optional nvidia-cuda-cupti package not installed') from exc
            if dist.version!=PACKAGE_VERSION:
                raise CuptiError('unqualified CUPTI package version')
            dll_directory=dist.locate_file('nvidia/cu13/bin/x86_64')
        directory=Path(dll_directory).resolve(strict=True)
        self.dll_handle=os.add_dll_directory(str(directory))
        try:
            sdk_path=directory/'cupti64_13.dll'
            cuda_path=system_driver_path('nvcuda.dll')
            self.p=C.WinDLL(str(sdk_path),winmode=SYSTEM_DRIVER_FLAGS)
            verify_module_path(self.p,sdk_path)
            self.cu=C.WinDLL(str(cuda_path),winmode=SYSTEM_DRIVER_FLAGS)
            verify_module_path(self.cu,cuda_path)
            if self.cu.cuInit(0)!=0:raise CuptiError('CUDA initialization')
            version=U()
            if self.p.cuptiGetVersion(C.byref(version))!=0 or version.value!=CUPTI_VERSION:
                raise CuptiError('unqualified CUPTI ABI version')
            n=I()
            if self.cu.cuDeviceGetCount(C.byref(n))!=0 or not 0<n.value<=64:
                raise CuptiError('CUDA device enumeration')
            expected=uuid.UUID(gpu_uuid.removeprefix('GPU-'))
            matches=[]
            for idx in range(n.value):
                dev=I();raw=(C.c_ubyte*16)()
                if self.cu.cuDeviceGet(C.byref(dev),idx)!=0:raise CuptiError('CUDA device identity')
                query=getattr(self.cu,'cuDeviceGetUuid_v2',None) or self.cu.cuDeviceGetUuid
                if query(C.byref(raw),dev)!=0:raise CuptiError('CUDA UUID query')
                if uuid.UUID(bytes=bytes(raw))==expected:matches.append((idx,dev.value))
            if len(matches)!=1:raise CuptiError('ambiguous/mismatched GPU UUID')
            self.idx,device=matches[0]
            a=self._call('cuptiProfilerDeviceSupported',[(k,I) for k in ('device','supported','arch','sli','vgpu','confidential','cmp','wsl','api','sku')],device=device,api=3)
            if a.supported!=3 or a.sku!=3:raise CuptiError('PM Sampling unavailable')
            chip=self._call('cuptiDeviceGetChipName',[('idx',S),('chip',STR)],idx=self.idx).chip
            # Restrict this first experimental profile to tested architecture.
            if chip!=b'GB205':raise CuptiError('unqualified GPU architecture for this profile')
            self.host=self._call('cuptiProfilerHostInitialize',[('kind',I),('chip',STR),('av',V),('obj',V),('setname',STR)],kind=1,chip=chip,av=None).obj
            self.names=(STR*len(METRICS))(*(m.encode() for m in METRICS))
            for name in self.names:
                a=self._call('cuptiProfilerHostGetMetricProperties',[('obj',V),('metric',STR),('desc',STR),('hw',STR),('dim',STR),('type',I),('scope',I)],obj=self.host,metric=name)
                if a.scope!=1:raise CuptiError('metric not device scope')
            self._call('cuptiProfilerHostConfigAddMetrics',[('obj',V),('names',STRS),('count',S)],obj=self.host,names=self.names,count=len(METRICS))
            self.size=self._call('cuptiProfilerHostGetConfigImageSize',[('obj',V),('size',S)],obj=self.host).size
            self.cfg=self._buf(self.size)
            self._call('cuptiProfilerHostGetConfigImage',[('obj',V),('size',S),('data',V)],obj=self.host,size=self.size,data=C.cast(self.cfg,V))
            p=self._call('cuptiProfilerHostGetNumOfPasses',[('size',S),('data',V),('passes',S)],size=self.size,data=C.cast(self.cfg,V))
            if p.passes!=1:raise CuptiError('metrics are not single-pass')
        except BaseException:
            self.close()
            raise

    def _call(self,name,fields,**kwargs):
        class Params(C.Structure):
            _fields_=[('structSize',S),('pPriv',V)]+fields
        p=Params()
        last,kind=Params._fields_[-1]
        p.structSize=getattr(Params,last).offset+C.sizeof(kind)
        for k,v in kwargs.items():setattr(p,k,v)
        f=getattr(self.p,name);f.argtypes=[C.POINTER(Params)];f.restype=I
        r=f(C.byref(p))
        if r:
            st=STR();self.p.cuptiGetResultString(r,C.byref(st))
            raise CuptiError(f'{name}: {r} {st.value!r}')
        return p

    @staticmethod
    def _buf(size):
        if not 0<size<=64*1024*1024:raise CuptiError('invalid CUPTI buffer size')
        return C.create_string_buffer(size)

    def _pm(self,name,obj):
        return self._call('cuptiPmSampling'+name,[('obj',V)],obj=obj)

    def sample(self):
        if self.failed or not self.host:raise CuptiError('collector closed or revoked')
        self.counter+=1
        obj=self._call('cuptiPmSamplingEnable',[('idx',S),('obj',V)],idx=self.idx).obj
        started=False
        try:
            self._call('cuptiPmSamplingSetConfig',[('obj',V),('size',S),('cfg',V),('hardwareBufferSize',S),('samplingInterval',U64),('triggerMode',I),('appendMode',I)],obj=obj,size=self.size,cfg=C.cast(self.cfg,V),hardwareBufferSize=4*1024*1024,samplingInterval=INTERVAL_NS,triggerMode=1,appendMode=0)
            ds=self._call('cuptiPmSamplingGetCounterDataSize',[('obj',V),('names',STRS),('count',S),('maxSamples',U),('size',S)],obj=obj,names=self.names,count=len(METRICS),maxSamples=256).size
            data=self._buf(ds);dp=C.cast(data,V)
            self._call('cuptiPmSamplingCounterDataImageInitialize',[('obj',V),('size',S),('data',V)],obj=obj,size=ds,data=dp)
            policy_begin=self.clock();begin=self.qpc();self._pm('Start',obj);started=True
            t1=self.qpc();self.sleep(SESSION_NS/1e9);t2=self.qpc()
            self._pm('Stop',obj);started=False;t3=self.qpc()
            q=self._call('cuptiPmSamplingDecodeData',[('obj',V),('data',V),('size',S),('reason',I),('overflow',B)],obj=obj,data=dp,size=ds)
            k=self._call('cuptiPmSamplingGetCounterDataInfo',[('data',V),('size',S),('total',S),('populated',S),('completed',S)],data=dp,size=ds)
            if not 0<=k.completed<=256:raise CuptiError('invalid sample count')
            rows=[]
            for i in range(k.completed):
                a=self._call('cuptiPmSamplingCounterDataGetSampleInfo',[('obj',V),('data',V),('size',S),('index',S),('start',U64),('end',U64)],obj=obj,data=dp,size=ds,index=i)
                values=(C.c_double*len(METRICS))()
                self._call('cuptiProfilerHostEvaluateToGpuValues',[('obj',V),('data',V),('size',S),('index',S),('names',STRS),('count',S),('values',DBL)],obj=self.host,data=dp,size=ds,index=i,names=self.names,count=len(METRICS),values=values)
                rows.append((a.start,a.end,values[0],values[1]))
            end=self.qpc()
            peak=validate_windows(begin=begin,started=t1,stopping=t2,stopped=t3,end=end,
                                  reason=q.reason,overflow=q.overflow,complete=k.completed,populated=k.populated,rows=rows)
            policy_end=self.clock(); expiry=policy_begin+TTL_NS-self.policy_margin
            if not 0<policy_begin<=policy_end<expiry:raise CuptiError('policy clock capture already expired')
            return Capture(policy_begin,policy_end,self.counter,peak,expiry)
        except BaseException:
            self.failed=True
            raise
        finally:
            try:
                if started:self._pm('Stop',obj)
            finally:
                try:self._pm('Disable',obj)
                except BaseException:
                    self.failed=True
                    raise

    def close(self):
        try:
            if self.host:
                obj,self.host=self.host,None
                self._call('cuptiProfilerHostDeinitialize',[('obj',V)],obj=obj)
        finally:
            if self.dll_handle:
                self.dll_handle.close();self.dll_handle=None

