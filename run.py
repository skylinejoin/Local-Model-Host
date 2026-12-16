"""One-shot jobs only. Never replay interrupted requests."""
import argparse, json, os, sys, time, ctypes as C
from pathlib import Path
from policy import Limits,Task,Snapshot,Gate,pressure
from windows_job import WindowsJob

def supervise(task,limits,sensors,backend,*,sleep=time.sleep,wait_seconds=60,run_seconds=300,env=None,clock=time.monotonic):
    gate=Gate(limits,task); end=clock()+wait_seconds
    while clock()<end:
        try: ready,why=gate.observe(sensors.sample())
        except Exception: return {'status':'not_started','reason':'telemetry lost'}
        if ready: break
        sleep(limits.poll_seconds)
    else: return {'status':'not_started','reason':why if 'why' in locals() else 'admission timeout'}
    job=backend(limits)
    try:
        # Fresh sample after establishing enforcement, before releasing gate.
        try: why=pressure(sensors.sample(),limits,task,starting=True)
        except Exception: return {'status':'not_started','reason':'telemetry lost'}
        if why: return {'status':'not_started','reason':why}
        job.start(task.command,env)
        deadline=clock()+run_seconds
        while True:
            code=job.poll()
            if code is not None: return {'status':'completed' if code==0 else 'failed','exit_code':code}
            if clock()>=deadline: return {'status':'interrupted_unknown','reason':'runtime limit'}
            try: why=pressure(sensors.sample(),limits,task,starting=False)
            except Exception: why='telemetry lost'
            if why: return {'status':'interrupted_unknown','reason':why}
            sleep(limits.poll_seconds)
    finally: job.close()

def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('config',type=Path); p.add_argument('--execute-experimental',action='store_true'); a=p.parse_args()
    cfg=json.loads(a.config.read_text(encoding='utf8')); limits=Limits(**cfg['limits']); task=Task(**cfg['task']); uuid=cfg.get('gpu_uuid')
    if not a.execute_experimental:
        print(json.dumps({'mode':'dry-run','task':task.name,'limits':cfg['limits'],'command_executed':False},indent=2)); return
    if os.name!='nt': p.error('Live enforcement is Windows-only and has not been validated on Windows yet.')
    if not uuid or not isinstance(uuid,str) or not uuid.startswith('GPU-'): p.error('Set explicit NVIDIA GPU UUID even for CPU-only tasks')
    from telemetry import Sensors
    env=os.environ.copy(); env['CUDA_VISIBLE_DEVICES']=uuid if task.vram_peak_mib else '-1'
    # Advisory for cooperative numerical libraries; OS job cap is authoritative.
    env['OMP_NUM_THREADS']=env['MKL_NUM_THREADS']='1'
    # Prevent two controllers in the same Windows session from independently admitting jobs.
    from ctypes import wintypes as W
    k=C.WinDLL('kernel32',use_last_error=True)
    k.CreateMutexW.argtypes=[C.c_void_p,W.BOOL,W.LPCWSTR]; k.CreateMutexW.restype=W.HANDLE
    k.CloseHandle.argtypes=[W.HANDLE]; k.CloseHandle.restype=W.BOOL
    lock=k.CreateMutexW(None,False,r'Local\LocalModelHostPrototype')
    err=C.get_last_error()
    if not lock: p.error(f'Cannot establish controller lock: {err}')
    try:
        if err==183: p.error('Another controller is active in this Windows session.')
        try: result=supervise(task,limits,Sensors(uuid),WindowsJob,env=env)
        except Exception as exc: print(f'Fail closed: {exc}',file=sys.stderr); raise SystemExit(2)
    finally: k.CloseHandle(lock)
    print(json.dumps(result)); raise SystemExit(0 if result['status']=='completed' else 1)
if __name__=='__main__': main()
