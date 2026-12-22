"""Normal-user end of the explicit read-only elevated telemetry broker.

The broker can never receive application commands. The application Job remains
under this normal-user supervisor. A UAC refusal, mismatched peer or unconfirmed
broker/Worker cleanup is a telemetry failure, not a reason to elevate the app.
"""
import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from telemetry_native import NativeWorker, IO_NAMES
from telemetry_wire import MAX_FRAME
from telemetry_cupti import PROFILE as CUPTI_PROFILE

BROKER_PROFILE='experimental-cupti-broker-v1'
# The broker watchdog considers 15s without IPC to be idle. Keep a 5s
# scheduling/query margin; never extend the watchdog or alter sample TTLs.
BROKER_MAX_POLL_SECONDS=10
START_NS=30_000_000_000
STILL_ACTIVE=259

class ShellExecuteInfo(C.Structure):
    _fields_=[('cbSize',W.DWORD),('fMask',W.ULONG),('hwnd',W.HWND),
              ('lpVerb',W.LPCWSTR),('lpFile',W.LPCWSTR),('lpParameters',W.LPCWSTR),
              ('lpDirectory',W.LPCWSTR),('nShow',C.c_int),('hInstApp',W.HINSTANCE),
              ('lpIDList',C.c_void_p),('lpClass',W.LPCWSTR),('hkeyClass',W.HKEY),
              ('dwHotKey',W.DWORD),('hIconOrMonitor',W.HANDLE),('hProcess',W.HANDLE)]

def attach_process_functions(k):
    for name,args,restype in (
        ('CloseHandle',[W.HANDLE],W.BOOL),
        ('GetCurrentProcess',[],W.HANDLE),
        ('GetProcessId',[W.HANDLE],W.DWORD),
        ('GetExitCodeProcess',[W.HANDLE,C.POINTER(W.DWORD)],W.BOOL),
        ('GetProcessTimes',[W.HANDLE,*([C.POINTER(W.FILETIME)]*4)],W.BOOL),
        ('QueryFullProcessImageNameW',[W.HANDLE,W.DWORD,W.LPWSTR,C.POINTER(W.DWORD)],W.BOOL),
        ('WaitForSingleObject',[W.HANDLE,W.DWORD],W.DWORD),
        ('OpenProcess',[W.DWORD,W.BOOL,W.DWORD],W.HANDLE),
        ('GetNamedPipeClientProcessId',[W.HANDLE,C.POINTER(W.DWORD)],W.BOOL),
        ('GetNamedPipeServerProcessId',[W.HANDLE,C.POINTER(W.DWORD)],W.BOOL),
    ):
        f=getattr(k,name);f.argtypes=args;f.restype=restype

def creation_time(k,handle):
    a,b,c,d=(W.FILETIME() for _ in range(4))
    if not k.GetProcessTimes(handle,C.byref(a),C.byref(b),C.byref(c),C.byref(d)):
        raise C.WinError(C.get_last_error())
    return (a.dwHighDateTime<<32)|a.dwLowDateTime

def process_image(k,handle):
    buf=C.create_unicode_buffer(32768); size=W.DWORD(len(buf))
    if not k.QueryFullProcessImageNameW(handle,0,buf,C.byref(size)):
        raise C.WinError(C.get_last_error())
    return Path(buf.value).resolve(strict=True)

def pipe_peer(k,handle,*,server):
    pid=W.DWORD()
    fn=k.GetNamedPipeServerProcessId if server else k.GetNamedPipeClientProcessId
    if not fn(handle,C.byref(pid)) or not pid.value:raise C.WinError(C.get_last_error())
    return pid.value

def elevate_fixed_broker(k,address,session,generation,gpu):
    # Invoke the real base interpreter (not the venv redirector) so the
    # ShellExecute process handle identifies the exact connecting broker.
    # Elevated Worker launches the same base interpreter with -I -S -B;
    # use only the explicit dependencies of the user's active venv.
    base=Path(sys._base_executable).resolve(strict=True)
    if sys.prefix == sys.base_prefix: raise RuntimeError('broker profile requires an isolated trusted venv')
    site=(Path(sys.prefix)/'Lib'/'site-packages').resolve(strict=True)
    broker=Path(__file__).resolve().with_name('telemetry_broker.py')
    parent=os.getpid();created=creation_time(k,k.GetCurrentProcess())
    args=['-I','-S','-B',str(broker),address,session,str(generation),gpu,
          str(parent),str(created),str(site),str(base)]
    s=C.WinDLL('shell32',use_last_error=True)
    s.ShellExecuteExW.argtypes=[C.POINTER(ShellExecuteInfo)];s.ShellExecuteExW.restype=W.BOOL
    info=ShellExecuteInfo()
    info.cbSize=C.sizeof(info);info.fMask=0x40|0x100|0x400  # NOCLOSEPROCESS, NOASYNC, FLAG_NO_UI
    info.lpVerb='runas';info.lpFile=str(base);info.lpParameters=subprocess.list2cmdline(args)
    info.lpDirectory=str(broker.parent);info.nShow=0
    if not s.ShellExecuteExW(C.byref(info)):
        raise C.WinError(C.get_last_error())
    if not info.hProcess:raise RuntimeError('UAC succeeded without process handle')
    return info.hProcess

class BrokerNativeWorker(NativeWorker):
    """Normal parent owns the IPC; elevated broker owns a nested Worker Job."""
    def __init__(self):
        super().__init__()
        self.broker_process=None
        self.broker_pid=None

    def open(self,session,generation,gpu,profile,*,script=None):
        if profile!=CUPTI_PROFILE or script is not None:
            raise RuntimeError('invalid broker profile or script')
        # Do not accept a profile argument as arbitrary executable input.
        if not gpu.startswith('GPU-') or str(uuid.UUID(gpu[4:])).lower()!=gpu[4:].lower():
            raise ValueError('GPU UUID')
        import _winapi as w
        self.w=w;self.k=C.WinDLL('kernel32',use_last_error=True)
        attach_process_functions(self.k)
        address=r'\\.\pipe\lmh-broker-'+uuid.uuid4().hex
        self.pipe=w.CreateNamedPipe(address,w.PIPE_ACCESS_DUPLEX|w.FILE_FLAG_OVERLAPPED|
                    w.FILE_FLAG_FIRST_PIPE_INSTANCE,w.PIPE_TYPE_MESSAGE|w.PIPE_READMODE_MESSAGE|
                    w.PIPE_WAIT|8,1,MAX_FRAME,MAX_FRAME,0,w.NULL)
        self.connect_op=w.ConnectNamedPipe(self.pipe,overlapped=True)
        deadline=time.monotonic_ns()+START_NS
        self.broker_process=elevate_fixed_broker(self.k,address,session,generation,gpu)
        self.broker_pid=self.k.GetProcessId(self.broker_process)
        if not self.broker_pid:raise C.WinError(C.get_last_error())
        while True:
            if time.monotonic_ns()>=deadline:raise TimeoutError('broker connection timeout')
            done=self._finish('connect_op')
            if done is not None:
                _,_,err=done
                if err:raise OSError(err,'broker connection failed')
                break
            if not self.alive():raise RuntimeError('elevated broker exited before connection')
            if time.monotonic_ns()>=deadline:raise TimeoutError('broker connection timeout')
            time.sleep(.005)
        if pipe_peer(self.k,self.pipe,server=False)!=self.broker_pid:
            raise RuntimeError('unexpected elevated pipe client')
        self.verified=True

    def alive(self):
        if self.broker_process is None:return False
        status=self.k.WaitForSingleObject(self.broker_process,0)
        if status==0:return False
        if status==258:return True
        raise C.WinError(C.get_last_error())

    def reap(self,deadline):
        # Normal process cannot force-kill an arbitrary elevated process.
        # Disconnect only after all overlapped I/O is completed; broker
        # then closes its private GPU Worker Job and exits with a proof code.
        for name in IO_NAMES:
            op=getattr(self,name)
            if op is not None:
                try:op.cancel()
                except OSError:pass
        while any(getattr(self,name) is not None for name in IO_NAMES):
            for name in IO_NAMES:
                if getattr(self,name) is not None:self._finish(name)
            if time.monotonic_ns()>=deadline:raise TimeoutError('broker pipe cleanup unconfirmed')
            time.sleep(.005)
        self._close('pipe')
        if self.broker_process is None:return
        while self.alive():
            if time.monotonic_ns()>=deadline:raise TimeoutError('elevated broker cleanup unconfirmed')
            time.sleep(.01)
        code=W.DWORD()
        if not self.k.GetExitCodeProcess(self.broker_process,C.byref(code)):
            raise C.WinError(C.get_last_error())
        if not self.k.CloseHandle(self.broker_process):
            raise C.WinError(C.get_last_error())
        self.broker_process=None
        if not self.verified or code.value!=0:
            raise RuntimeError(f'elevated broker cleanup unconfirmed (exit {code.value})')

