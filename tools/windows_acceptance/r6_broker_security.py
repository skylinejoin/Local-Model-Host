"""Physical read-only broker privilege check; no application or GPU load.

Run as normal user from the trusted venv with the optional pinned packages.
The broker requires a single standard UAC approval. This fixture queries only
the server thread's identification/impersonation level then immediately reverts;
it never attempts to access resources using the broker's identity.
"""
import argparse
import ctypes as C
from ctypes import wintypes as W
import json
import os
from pathlib import Path
import sys
import time
import uuid

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from run import is_elevated_windows
from telemetry_broker_native import BrokerNativeWorker
from telemetry_cupti import PROFILE
from telemetry_wire import identity,encode,decode,EpochMap
from policy import HOST_FIELDS,GPU_FIELDS


def observe_identification_level(pipe):
    k=C.WinDLL('kernel32.dll',use_last_error=True)
    adv=C.WinDLL('advapi32.dll',use_last_error=True)
    k.GetCurrentThread.argtypes=[];k.GetCurrentThread.restype=W.HANDLE
    k.CloseHandle.argtypes=[W.HANDLE];k.CloseHandle.restype=W.BOOL
    adv.ImpersonateNamedPipeClient.argtypes=[W.HANDLE];adv.ImpersonateNamedPipeClient.restype=W.BOOL
    adv.OpenThreadToken.argtypes=[W.HANDLE,W.DWORD,W.BOOL,C.POINTER(W.HANDLE)];adv.OpenThreadToken.restype=W.BOOL
    adv.GetTokenInformation.argtypes=[W.HANDLE,C.c_int,C.c_void_p,W.DWORD,C.POINTER(W.DWORD)];adv.GetTokenInformation.restype=W.BOOL
    adv.RevertToSelf.argtypes=[];adv.RevertToSelf.restype=W.BOOL
    if not adv.ImpersonateNamedPipeClient(pipe):
        error=C.get_last_error()
        return {'status':'DENIED','error':error,'level':None}
    token=W.HANDLE();level=W.DWORD();size=W.DWORD();result={}
    try:
        if not adv.OpenThreadToken(k.GetCurrentThread(),0x8,True,C.byref(token)):
            result={'status':'UNOBSERVED','error':C.get_last_error(),'level':None}
        elif not adv.GetTokenInformation(token,9,C.byref(level),C.sizeof(level),C.byref(size)):
            result={'status':'UNOBSERVED','error':C.get_last_error(),'level':None}
        else:
            result={'status':'IDENTIFICATION_ONLY' if level.value<=1 else 'UNSAFE',
                    'error':None,'level':level.value}
    finally:
        # Never continue arbitrary operations under any client token.
        if not adv.RevertToSelf():os._exit(9)
        if token:k.CloseHandle(token)
    return result


def receive(native,deadline):
    while time.monotonic_ns()<deadline:
        data=native.receive()
        if data is not None:return decode(data)
        if not native.alive():raise RuntimeError('broker exited before response')
        time.sleep(.005)
    raise TimeoutError('broker read deadline')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--uuid',required=True)
    p.add_argument('--output',type=Path,required=True)
    a=p.parse_args()
    if os.name!='nt' or is_elevated_windows():p.error('ordinary-user Windows only')
    n=BrokerNativeWorker();session=uuid.uuid4().hex;generation=1
    result={'status':'FAIL','peer_verified':False,'cleanup_confirmed':False}
    try:
        n.open(session,generation,a.uuid,PROFILE)
        ready=receive(n,time.monotonic_ns()+3_000_000_000)
        if ready!=dict(identity(session,generation,0),kind='ready'):
            raise RuntimeError('unexpected ready')
        result['peer_verified']=n.verified
        result['client_token']=observe_identification_level(n.pipe)
        if result['client_token']['status']=='UNSAFE':
            raise RuntimeError('broker client granted impersonation')
        ident=identity(session,generation,1)
        submitted=time.monotonic_ns()
        n.send(encode(dict(ident,kind='sample',deadline=submitted+1_500_000_000)))
        frame=receive(n,time.monotonic_ns()+2_000_000_000)
        now=time.monotonic_ns()
        snapshot=EpochMap().rebuild(frame,ident,HOST_FIELDS+GPU_FIELDS,now,submitted)
        gpu=snapshot.evidence.readings['gpu_pct']
        result['gpu_quality']=gpu.state(now).value;result['gpu_source']=gpu.source
        n.send(encode(dict(identity(session,generation,2),kind='close')))
        # Only an affirmative observed identification level proves the
        # level itself. A failed query remains an explicit pending result.
        if result['peer_verified'] and result['client_token']['status']=='IDENTIFICATION_ONLY' and result['gpu_quality']=='FRESH':
            result['status']='PASS'
    except Exception as e:result['error']=repr(e)
    finally:
        try:n.reap(time.monotonic_ns()+5_000_000_000);result['cleanup_confirmed']=True
        except Exception as e:result['cleanup_error']=repr(e);result['status']='FAIL'
        with a.output.open('x',encoding='utf8') as f:json.dump(result,f,indent=2)
    print(json.dumps(result,indent=2))
    return 0 if result['status']=='PASS' else 1


if __name__=='__main__':raise SystemExit(main())
