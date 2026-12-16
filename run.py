"""One-shot jobs only. Never replay interrupted requests."""
import argparse, json, os, sys, time, ctypes as C
from contextlib import contextmanager
from pathlib import Path
from policy import Limits,Task,Snapshot,Gate,pressure
from windows_job import CleanupError, WindowsJob, close_job

class AdmissionDeadlineExceeded(TimeoutError):
    """The application gate can no longer be released."""

@contextmanager
def managed_job(job):
    try:
        yield job
    except BaseException as task_error:
        close_job(job, task_error)
        raise
    else:
        close_job(job)


def supervise(task,limits,sensors,backend,*,sleep=time.sleep,wait_seconds=60,run_seconds=300,env=None,clock=None,clock_ns=None):
    if clock_ns is None:
        clock_ns = time.monotonic_ns if clock is None else lambda: round(clock() * 1e9)
    if clock is None:
        clock = lambda: clock_ns() / 1e9
    admission_deadline_ns = clock_ns() + round(wait_seconds * 1e9)
    gate = Gate(limits, task)
    last_blocker = None

    def check_admission_deadline():
        remaining = (admission_deadline_ns - clock_ns()) / 1e9
        if remaining <= 0:
            raise AdmissionDeadlineExceeded('admission timeout')
        return remaining

    def sample_before_deadline():
        nonlocal last_blocker
        try:
            return sensors.sample()
        except Exception:
            last_blocker = 'telemetry lost'
            raise
        finally:
            check_admission_deadline()

    try:
        check_admission_deadline()
        while True:
            try:
                ready, why = gate.observe(sample_before_deadline())
            except AdmissionDeadlineExceeded:
                raise
            except Exception:
                return {'status': 'not_started', 'reason': 'telemetry lost'}
            if why is not None:
                last_blocker = why
            remaining = check_admission_deadline()
            if ready:
                break
            sleep(min(limits.poll_seconds, remaining))
            check_admission_deadline()

        with managed_job(backend(limits)) as job:
            check_admission_deadline()
            # Fresh sample after establishing enforcement, before releasing gate.
            try:
                why = pressure(sample_before_deadline(), limits, task, starting=True)
            except AdmissionDeadlineExceeded:
                raise
            except Exception:
                return {'status': 'not_started', 'reason': 'telemetry lost'}
            if why is not None:
                last_blocker = why
            check_admission_deadline()
            if why:
                return {'status': 'not_started', 'reason': why}
            def authorize():
                check_admission_deadline()
                return admission_deadline_ns

            early = job.start(task.command, env, before_release=authorize)
            deadline = clock() + run_seconds
            startup = getattr(type(job), 'startup_result', None)
            launch = early
            if startup and launch is None:
                while True:
                    launch = startup(job)
                    if launch is not None:
                        break
                    remaining = deadline - clock()
                    if remaining <= 0:
                        launch = {'status': 'START_UNKNOWN', 'reason': 'runtime limit during startup'}
                        break
                    sleep(min(.01, remaining))
            evidence = {}
            if isinstance(launch, dict):
                launch_status = launch['status']
                evidence = {'launch_status': launch_status}
                if launch_status != 'CREATED':
                    status = ('interrupted_unknown' if launch_status == 'START_UNKNOWN'
                              else 'not_started')
                    return {**launch, **evidence, 'status': status}
            while True:
                code=job.poll()
                if code is not None: return {'status':'completed' if code==0 else 'failed','exit_code':code, **evidence}
                if clock()>=deadline: return {'status':'interrupted_unknown','reason':'runtime limit', **evidence}
                try: why=pressure(sensors.sample(),limits,task,starting=False)
                except Exception: why='telemetry lost'
                if why: return {'status':'interrupted_unknown','reason':why, **evidence}
                sleep(limits.poll_seconds)
    except AdmissionDeadlineExceeded:
        result = {'status': 'not_started', 'reason': 'admission timeout'}
        if last_blocker is not None:
            result['last_blocker'] = last_blocker
        return result

def acquire_cleanup_marker(directory):
    """One outstanding live attempt per user, including across CLI restarts."""
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / 'live-cleanup.pending'
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise RuntimeError(
            f'Previous Job cleanup is unconfirmed: {marker}. '
            'Verify the owned process tree exited before removing the marker.'
        ) from None
    os.close(fd)
    return marker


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
        try:
            sensors = Sensors(uuid)
            data_home = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
            marker = acquire_cleanup_marker(data_home / 'LocalModelHost')
            result = supervise(task,limits,sensors,WindowsJob,env=env)
            marker.unlink()  # managed_job has verified release before returning
        except CleanupError as exc:
            if exc.task_error is not None:
                print(f'Task error: {exc.task_error}', file=sys.stderr)
            print(f'Fail closed: {exc}', file=sys.stderr)
            if exc.retry_cleanup():
                marker.unlink()
                print('Job cleanup retry completed.', file=sys.stderr)
            else:
                print(f'Job cleanup retry failed: {exc.retry_error}', file=sys.stderr)
            raise SystemExit(2) from exc
        except Exception as exc: print(f'Fail closed: {exc}',file=sys.stderr); raise SystemExit(2)
    finally: k.CloseHandle(lock)
    print(json.dumps(result)); raise SystemExit(0 if result['status']=='completed' else 1)
if __name__=='__main__': main()
