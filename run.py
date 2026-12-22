"""One-shot jobs only. Never replay interrupted requests."""
import argparse, json, math, os, sys, time, ctypes as C
from contextlib import contextmanager
from pathlib import Path
from policy import GPU_FIELDS, HOST_FIELDS, Limits, Task, Gate, pressure
from windows_job import CleanupError, WindowsJob, close_job

class EvidenceExpired(RuntimeError):
    """Fresh evidence stopped covering the release boundary."""


class AdmissionDeadlineExceeded(TimeoutError):
    """The application gate can no longer be released."""

def _gpu_sample_identity(snapshot):
    if snapshot.evidence is None:
        return None
    reading = snapshot.evidence.readings.get('gpu_pct')
    if reading is None or reading.sample_id is None:
        return None
    return (reading.source, reading.sample_id_domain,
            reading.source_epoch, reading.sample_id)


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
    def budget_ns(seconds, name):
        if type(seconds) is int and seconds >= 0:
            return seconds * 1_000_000_000
        if type(seconds) is not float or not math.isfinite(seconds) or seconds < 0:
            raise ValueError(name + ' must be finite and nonnegative')
        # Convert once, without rounding a large absolute monotonic timestamp.
        numerator, denominator = seconds.as_integer_ratio()
        whole, remainder = divmod(numerator * 1_000_000_000, denominator)
        return whole + int(2 * remainder > denominator or
                           (2 * remainder == denominator and whole % 2))

    wait_ns = budget_ns(wait_seconds, 'wait_seconds')
    run_ns = budget_ns(run_seconds, 'run_seconds')
    if run_ns == 0:
        return {'status': 'not_started', 'reason': 'runtime limit'}
    admission_deadline_ns = clock_ns() + wait_ns
    runtime_deadline_ns = None
    poll_ns = budget_ns(float(limits.poll_seconds), 'poll_seconds')
    required = tuple(getattr(sensors, 'required', ())) if isinstance(
        getattr(sensors, 'required', ()), tuple) else ()
    gate = Gate(limits, task, required)
    last_blocker = None
    isolated = callable(getattr(type(sensors), 'step', None))
    if isolated:
        from telemetry_isolation import PENDING, TelemetryFault

    def check_admission_deadline():
        remaining = admission_deadline_ns - clock_ns()
        if remaining <= 0:
            raise AdmissionDeadlineExceeded('admission timeout')
        return remaining

    def sample_before_deadline():
        nonlocal last_blocker
        try:
            if not isolated:
                return sensors.sample()
            while True:
                check_admission_deadline()
                sample = sensors.step(admission_deadline_ns)
                check_admission_deadline()
                if sample is not PENDING:
                    return sample
                delay = sensors.delay_ns(admission_deadline_ns)
                if delay:
                    sleep(delay / 1e9)
        except Exception:
            last_blocker = 'telemetry lost'
            raise
        finally:
            check_admission_deadline()

    try:
        check_admission_deadline()
        while True:
            try:
                quorum_sample = sample_before_deadline()
                ready, why = gate.observe(quorum_sample, clock_ns())
            except AdmissionDeadlineExceeded:
                raise
            except Exception:
                if isolated and sensors.recover():
                    gate = Gate(limits, task, required)
                    last_blocker = 'telemetry lost'
                    continue
                return {'status': 'not_started', 'reason': 'telemetry lost'}
            if why is not None:
                last_blocker = why
            remaining = check_admission_deadline()
            if ready:
                break
            sleep(min(limits.poll_seconds, min(poll_ns, remaining) / 1e9))
            check_admission_deadline()

        with managed_job(backend(limits)) as job:
            check_admission_deadline()
            # Re-check after establishing enforcement. A still-valid sample
            # that completed the quorum is not a new post-quorum GPU reading.
            quorum_gpu = _gpu_sample_identity(quorum_sample)
            try:
                while True:
                    final_sample = sample_before_deadline()
                    if final_sample.evidence is not None:
                        ready, why = gate.observe(final_sample, clock_ns())
                        if not ready and not why:
                            why = 'telemetry warming up'
                    else:
                        why = pressure(final_sample, limits, task, starting=True,
                                       now_ns=clock_ns(), required=required)
                    if why or quorum_gpu is None:
                        break
                    final_gpu = _gpu_sample_identity(final_sample)
                    if final_gpu is None or final_gpu[:3] != quorum_gpu[:3]:
                        why = 'GPU evidence source changed before GO'
                        break
                    if final_gpu[3] > quorum_gpu[3]:
                        break
                    if final_gpu[3] < quorum_gpu[3]:
                        why = 'GPU evidence moved backwards before GO'
                        break
                    last_blocker = 'waiting for a new GPU sample before GO'
                    remaining = check_admission_deadline()
                    sleep(min(poll_ns, 50_000_000, remaining) / 1e9)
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
                nonlocal runtime_deadline_ns
                if runtime_deadline_ns is not None:
                    raise RuntimeError('Job authorization is one-shot')
                check_admission_deadline()
                now = clock_ns()
                blocker = pressure(final_sample, limits, task, starting=True,
                                   now_ns=now, required=required)
                if blocker:
                    raise EvidenceExpired(blocker)
                expires = admission_deadline_ns
                if final_sample.evidence is not None:
                    expires = final_sample.evidence.limit(
                        now, (*HOST_FIELDS, *required, *(GPU_FIELDS if task.vram_peak_mib else ())))
                    if expires is None:
                        raise EvidenceExpired('telemetry expired before GO')
                # T0 is the final authorization point, not the start/ACK return.
                now = clock_ns()
                if now >= admission_deadline_ns:
                    raise AdmissionDeadlineExceeded('admission timeout')
                if now >= expires:
                    raise EvidenceExpired('telemetry expired before GO')
                if isolated:
                    try:
                        sensors.authorize()
                    except TelemetryFault as error:
                        raise EvidenceExpired(str(error)) from error
                    now = clock_ns()
                    if now >= admission_deadline_ns:
                        raise AdmissionDeadlineExceeded('admission timeout')
                    if now >= expires:
                        raise EvidenceExpired('telemetry expired before GO')
                runtime_deadline_ns = now + run_ns
                return min(admission_deadline_ns, expires, runtime_deadline_ns)

            def launch_outcome(launch):
                launch_status = launch['status']
                status = ('interrupted_unknown' if launch_status == 'START_UNKNOWN'
                          else 'not_started')
                return {**launch, 'launch_status': launch_status, 'status': status}

            def startup_timeout():
                return launch_outcome({'status': 'START_UNKNOWN',
                                       'reason': 'runtime limit during startup'})

            def remaining_runtime():
                return runtime_deadline_ns - clock_ns()

            launch = job.start(task.command, env, before_release=authorize)
            start_returned_ns = clock_ns()
            startup = getattr(type(job), 'startup_result', None)
            if isinstance(launch, dict) and launch['status'] != 'CREATED':
                # A definitive rejection or an unconfirmed GO remains typed,
                # even if handoff consumed the whole runtime budget.
                return launch_outcome(launch)
            if runtime_deadline_ns is None:
                raise RuntimeError('backend reported startup without authorization')
            if startup or isinstance(launch, dict):
                if start_returned_ns >= runtime_deadline_ns:
                    return startup_timeout()
            if startup and launch is None:
                while True:
                    if remaining_runtime() <= 0:
                        return startup_timeout()
                    launch = startup(job)
                    observed_ns = clock_ns()
                    if observed_ns >= runtime_deadline_ns:
                        return startup_timeout()
                    if launch is not None:
                        break
                    remaining = remaining_runtime()
                    if remaining <= 0:
                        return startup_timeout()
                    sleep(min(10_000_000, remaining) / 1e9)
            evidence = {}
            if isinstance(launch, dict):
                if launch['status'] != 'CREATED':
                    return launch_outcome(launch)
                evidence = {'launch_status': 'CREATED'}

            def runtime_timeout():
                return {'status': 'interrupted_unknown', 'reason': 'runtime limit', **evidence}

            while True:
                if remaining_runtime() <= 0:
                    return runtime_timeout()
                code = job.poll()
                if remaining_runtime() <= 0:
                    return runtime_timeout()
                if code is not None:
                    return {'status': 'completed' if code == 0 else 'failed',
                            'exit_code': code, **evidence}
                try:
                    if isolated:
                        sample = sensors.step(runtime_deadline_ns)
                        if sample is PENDING:
                            remaining = remaining_runtime()
                            if remaining <= 0:
                                return runtime_timeout()
                            delay = sensors.delay_ns(runtime_deadline_ns)
                            if delay:
                                sleep(delay / 1e9)
                            continue
                    else:
                        sample = sensors.sample()
                except Exception:
                    if remaining_runtime() <= 0:
                        return runtime_timeout()
                    return {'status': 'interrupted_unknown', 'reason': 'telemetry lost', **evidence}
                now = clock_ns()
                if now >= runtime_deadline_ns:
                    return runtime_timeout()
                try:
                    why = pressure(sample, limits, task, starting=False,
                                   now_ns=now, required=required)
                except Exception:
                    why = 'telemetry lost'
                remaining = remaining_runtime()
                if remaining <= 0:
                    return runtime_timeout()
                if why:
                    return {'status': 'interrupted_unknown', 'reason': why, **evidence}
                sleep(min(limits.poll_seconds, min(poll_ns, remaining) / 1e9))
    except EvidenceExpired as error:
        return {'status': 'not_started', 'reason': str(error)}
    except AdmissionDeadlineExceeded:
        result = {'status': 'not_started', 'reason': 'admission timeout'}
        if last_blocker is not None:
            result['last_blocker'] = last_blocker
        return result

def acquire_cleanup_marker(directory, *, name='live-cleanup.pending'):
    """One outstanding live attempt per user, including across CLI restarts."""
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / name
    try:
        fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise RuntimeError(
            f'Previous Job cleanup is unconfirmed: {marker}. '
            'Verify the owned process tree exited before removing the marker.'
        ) from None
    os.close(fd)
    return marker


def is_elevated_windows():
    # Query token elevation directly. Failure cannot be interpreted as
    # an unprivileged process. Do not start arbitrary jobs with an elevated
    # controller just to collect restricted hardware counters.
    from ctypes import wintypes as W
    k, adv = C.WinDLL('kernel32', use_last_error=True), C.WinDLL('advapi32', use_last_error=True)
    k.GetCurrentProcess.argtypes = []; k.GetCurrentProcess.restype = W.HANDLE
    k.CloseHandle.argtypes = [W.HANDLE]; k.CloseHandle.restype = W.BOOL
    adv.OpenProcessToken.argtypes = [W.HANDLE,W.DWORD,C.POINTER(W.HANDLE)]
    adv.OpenProcessToken.restype = W.BOOL
    adv.GetTokenInformation.argtypes = [W.HANDLE,C.c_int,C.c_void_p,W.DWORD,C.POINTER(W.DWORD)]
    adv.GetTokenInformation.restype = W.BOOL
    token = W.HANDLE()
    if not adv.OpenProcessToken(k.GetCurrentProcess(), 0x0008, C.byref(token)):
        raise OSError(C.get_last_error(), 'OpenProcessToken')
    try:
        elevated, returned = W.DWORD(), W.DWORD()
        if not adv.GetTokenInformation(token, 20, C.byref(elevated), C.sizeof(elevated), C.byref(returned)):
            raise OSError(C.get_last_error(), 'GetTokenInformation(TokenElevation)')
        if returned.value != C.sizeof(elevated) or elevated.value not in (0,1):
            raise RuntimeError('invalid TokenElevation')
        return bool(elevated.value)
    finally:
        if not k.CloseHandle(token):
            raise OSError(C.get_last_error(), 'CloseHandle(token)')


def resolve_gpu_profile(cfg):
    from telemetry_cupti import PROFILE as CUPTI_PROFILE
    from telemetry_broker_native import BROKER_PROFILE
    legacy, profile = cfg.get('nvml_sample_clock'), cfg.get('gpu_measurement_profile')
    if legacy not in (None, 'verified-unix-us'):
        raise ValueError('unknown NVML sample clock profile')
    if profile is not None and (profile not in (CUPTI_PROFILE,BROKER_PROFILE) or legacy is not None):
        raise ValueError('choose exactly one supported GPU measurement profile')
    return profile or legacy


def validate_profile_limits(profile, limits):
    from telemetry_broker_native import BROKER_PROFILE, BROKER_MAX_POLL_SECONDS
    if profile == BROKER_PROFILE and limits.poll_seconds > BROKER_MAX_POLL_SECONDS:
        raise ValueError(f'poll_seconds must be <= {BROKER_MAX_POLL_SECONDS} for {BROKER_PROFILE}')


def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('config',type=Path); p.add_argument('--execute-experimental',action='store_true'); a=p.parse_args()
    cfg=json.loads(a.config.read_text(encoding='utf8')); uuid=cfg.get('gpu_uuid')
    try:
        limits=Limits(**cfg['limits']); task=Task(**cfg['task'])
        profile = resolve_gpu_profile(cfg)
        validate_profile_limits(profile, limits)
    except ValueError as exc: p.error(str(exc))
    if not a.execute_experimental:
        result = {'mode':'dry-run','task':task.name,'limits':cfg['limits'],'command_executed':False}
        if profile is not None: result['gpu_measurement_profile'] = profile
        print(json.dumps(result,indent=2)); return
    if os.name!='nt': p.error('Live enforcement is Windows-only; use dry-run or simulation on other platforms.')
    if not uuid or not isinstance(uuid,str) or not uuid.startswith('GPU-'): p.error('Set explicit NVIDIA GPU UUID even for CPU-only tasks')
    from telemetry_isolation import IsolatedSensors
    from telemetry_cupti import PROFILE as CUPTI_PROFILE
    from telemetry_broker_native import BROKER_PROFILE, BrokerNativeWorker, START_NS as BROKER_START_NS
    if profile in (CUPTI_PROFILE, BROKER_PROFILE):
        try: elevated = is_elevated_windows()
        except (OSError, RuntimeError) as exc: p.error(f'Cannot establish controller privilege: {exc}')
        if elevated:
            p.error('Do not run arbitrary workloads elevated for CUPTI counter access; use a non-elevated controller with preauthorized counters')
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
            data_home = Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local')
            directory = data_home / 'LocalModelHost'
            if profile == BROKER_PROFILE:
                sensors = IsolatedSensors(uuid,CUPTI_PROFILE,factory=BrokerNativeWorker,
                                          start_ns=BROKER_START_NS,allow_recovery=False)
            else:
                sensors = IsolatedSensors(uuid, profile)
            worker_marker = acquire_cleanup_marker(directory, name='telemetry-cleanup.pending')
            try:
                marker = acquire_cleanup_marker(directory)
                try:
                    result = supervise(task,limits,sensors,WindowsJob,env=env)
                    marker.unlink()  # managed_job verified release before returning.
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
            finally:
                # The application Job has already entered cleanup (and any retry).
                if sensors.close():
                    worker_marker.unlink()
                else:
                    print('Fail closed: telemetry Worker cleanup unconfirmed; the controller may stay active to retain pending native I/O', file=sys.stderr)
                    if sys.exc_info()[0] is None:
                        raise SystemExit(2)
        except Exception as exc: print(f'Fail closed: {exc}',file=sys.stderr); raise SystemExit(2)
    finally: k.CloseHandle(lock)
    print(json.dumps(result)); raise SystemExit(0 if result['status']=='completed' else 1)
if __name__=='__main__': main()
