"""Elevated, read-only telemetry broker. Never starts the requested AI command.

Entry is a one-time user-approved UAC launch of this known checkout. External
messages have a strict sample/close schema. The broker owns a nested kill-on-
close Worker Job so blocking NVIDIA APIs cannot block the ordinary Supervisor.
"""
import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import sys
import threading
import time
import uuid

# -I -S: no user/site startup hooks in the elevated broker interpreter.
sys.path.insert(0,str(Path(__file__).resolve().parent))
from telemetry_broker_native import attach_process_functions,creation_time,pipe_peer,process_image
from telemetry_isolation import IsolatedSensors,PENDING
from telemetry_native import NativeWorker
from telemetry_cupti import PROFILE as CUPTI_PROFILE, system_directory
from telemetry_wire import MAX_FRAME,check,decode,encode,identity,sample_frame,integer
from run import is_elevated_windows

IDLE_NS=15_000_000_000
LOST_GRACE_NS=6_000_000_000
MAX_REQUEST_NS=1_500_000_000
SECURITY_SQOS_PRESENT=0x00100000
SECURITY_IDENTIFICATION=0x00010000


def connect_parent_pipe(w,address):
    # An ordinary-user server must not be able to impersonate this elevated
    # client for administrative access, even before the PID check completes.
    flags=w.FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION
    return w.CreateFile(address,w.GENERIC_READ|w.GENERIC_WRITE,0,w.NULL,w.OPEN_EXISTING,flags,w.NULL)


def privileged_worker_environment():
    # Do not propagate untrusted CUDA/NVTX injection, DLL lookup or Python
    # environment variables from the ordinary controller into this Worker.
    # All dependencies and vendor libraries already have explicit paths.
    directory=system_directory()
    return {'SystemRoot':str(directory.parent),'WINDIR':str(directory.parent),
            'PATH':str(directory),'CUDA_CACHE_DISABLE':'1'}

def serve(pipe,session,generation,gpu,site_directory,clock=time.monotonic_ns):
    # Elevated Worker uses the base interpreter, no automatic site loading
    # or executable path supplied over the pipe.
    s=IsolatedSensors(gpu,CUPTI_PROFILE,
                      factory=lambda:NativeWorker(interpreter=sys.executable,site_directory=site_directory,
                                                  environment=privileged_worker_environment()),
                      allow_recovery=False)
    clean=False
    try:
        pipe.send_bytes(encode(dict(identity(session,generation,0),kind='ready')))
        request=0
        while True:
            frame=decode(pipe.recv_bytes(MAX_FRAME));request+=1
            ident=identity(session,generation,request)
            if frame.get('kind')=='close':
                check(frame,dict(ident,kind='close'),());break
            check(frame,dict(ident,kind='sample'),('deadline',))
            integer(frame['deadline'])
            begin=clock()
            deadline=min(frame['deadline'],begin+MAX_REQUEST_NS)
            if begin>=deadline:
                pipe.send_bytes(encode(dict(ident,kind='expired')));continue
            while True:
                if clock()>=deadline:
                    pipe.send_bytes(encode(dict(ident,kind='expired')));break
                snap=s.step(deadline)
                if snap is not PENDING:
                    end=clock()
                    if end>=deadline:pipe.send_bytes(encode(dict(ident,kind='expired')))
                    else:pipe.send_bytes(encode(sample_frame(snap,ident,begin,end)))
                    break
                delay=s.delay_ns(deadline)
                if delay:time.sleep(delay/1e9)
    except (EOFError,BrokenPipeError,OSError,RuntimeError,ValueError):
        # All such errors fail closed upstream. Still require proof that
        # our specific nested GPU worker tree exited.
        pass
    finally:
        clean=s.close()
    return clean

class HeartbeatPipe:
    def __init__(self,pipe,heartbeat):
        self.pipe,self.heartbeat=pipe,heartbeat
    def recv_bytes(self,n):
        data=self.pipe.recv_bytes(n);self.heartbeat[0]=time.monotonic_ns();return data
    def send_bytes(self,data):
        self.pipe.send_bytes(data);self.heartbeat[0]=time.monotonic_ns()

def main():
    if os.name!='nt' or len(sys.argv)!=9 or not is_elevated_windows():
        return 2
    address,session,generation,gpu,parent_text,created_text,site,base=sys.argv[1:]
    # All executable paths are fixed at launch, never obtained from the IPC.
    # Do not elevate an unknown checkout or interpreter.
    if not address.startswith(r'\\.\pipe\lmh-broker-') or len(address)>100:return 2
    if uuid.UUID(hex=session).hex!=session:return 2
    generation=int(generation);parent_pid=int(parent_text);created=int(created_text)
    if not gpu.startswith('GPU-') or str(uuid.UUID(gpu[4:]))!=gpu[4:].lower():return 2
    if Path(sys.executable).resolve()!=Path(base).resolve():return 2
    site_path=Path(site).resolve(strict=True)
    if not site_path.is_dir() or site_path.name.lower()!='site-packages' or site_path.parent.name.lower()!='lib':return 2
    config=site_path.parent.parent/'pyvenv.cfg'
    if not config.is_file():return 2
    homes=[line.partition('=')[2].strip() for line in config.read_text('utf8').splitlines() if line.partition('=')[0].strip().lower()=='home']
    if len(homes)!=1 or (Path(homes[0])/'python.exe').resolve()!=Path(base).resolve():return 2
    import _winapi as w
    from multiprocessing.connection import PipeConnection
    k=C.WinDLL('kernel32',use_last_error=True);attach_process_functions(k)
    parent=k.OpenProcess(0x100000|0x1000,False,parent_pid)
    if not parent:return 3
    pipe=None
    stopped=threading.Event()
    try:
        if creation_time(k,parent)!=created or k.WaitForSingleObject(parent,0)!=258 or process_image(k,parent)!=Path(base).resolve():return 3
        h=connect_parent_pipe(w,address)
        if pipe_peer(k,h,server=True)!=parent_pid:
            w.CloseHandle(h);return 3
        w.SetNamedPipeHandleState(h,w.PIPE_READMODE_MESSAGE,None,None)
        pipe=PipeConnection(h)
        heartbeat=[time.monotonic_ns()]
        def watchdog():
            lost_at=None
            while not stopped.wait(.1):
                status=k.WaitForSingleObject(parent,0)
                now=time.monotonic_ns()
                if status!=258 or now-heartbeat[0]>=IDLE_NS:
                    if lost_at is None:lost_at=now
                    if now-lost_at>=LOST_GRACE_NS:
                        # Broker has no application Job or arbitrary commands.
                        # Exit closes our nested Worker Job even if upstream
                        # died or stopped reading. Nonzero => no cleanup proof.
                        os._exit(7)
                else:lost_at=None
        thread=threading.Thread(target=watchdog,daemon=True);thread.start()
        try:return 0 if serve(HeartbeatPipe(pipe,heartbeat),session,generation,gpu,str(site_path)) else 4
        finally:stopped.set();thread.join(.5)
    finally:
        if pipe:pipe.close()
        k.CloseHandle(parent)

if __name__=='__main__':
    try:raise SystemExit(main())
    except (OSError,ValueError,RuntimeError):raise SystemExit(5)

