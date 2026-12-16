"""Host telemetry; unknown data is never treated as spare capacity."""
import ctypes as C, os, subprocess, csv, io
from ctypes import wintypes as W
from policy import Snapshot
class Memory(C.Structure):
    _fields_=[('length',W.DWORD),('load',W.DWORD)]+[(n,C.c_ulonglong) for n in ('total_phys','avail_phys','total_page','avail_page','total_virtual','avail_virtual','avail_extended')]
class Sensors:
    def __init__(self,gpu_uuid=None):
        import psutil
        self.ps=psutil; self.uuid=gpu_uuid; psutil.cpu_percent(None)
        if os.name!='nt': raise RuntimeError('live mode is Windows-only')
        self.k=C.WinDLL('kernel32',use_last_error=True)
        self.k.GlobalMemoryStatusEx.argtypes=[C.POINTER(Memory)]; self.k.GlobalMemoryStatusEx.restype=W.BOOL
    def sample(self):
        cpu=self.ps.cpu_percent(None); m=Memory(); m.length=C.sizeof(m)
        if not self.k.GlobalMemoryStatusEx(C.byref(m)): raise C.WinError(C.get_last_error())
        # GlobalMemoryStatusEx available page file is conservative commit availability for caller.
        gpu=vram=None
        if self.uuid:
            try:
                r=subprocess.run(['nvidia-smi','-i',self.uuid,'--query-gpu=uuid,utilization.gpu,memory.free','--format=csv,noheader,nounits'],capture_output=True,text=True,timeout=1,check=True)
                rows=list(csv.reader(io.StringIO(r.stdout),skipinitialspace=True))
                if len(rows)!=1 or len(rows[0])!=3 or rows[0][0].strip()!=self.uuid: raise ValueError('unexpected GPU')
                gpu,vram=map(float,rows[0][1:])
            except (OSError,subprocess.SubprocessError,ValueError): gpu=vram=None
            if gpu is None: raise RuntimeError('configured GPU telemetry unavailable')
        return Snapshot(cpu,m.avail_phys/1048576,m.avail_page/1048576,gpu,vram)
