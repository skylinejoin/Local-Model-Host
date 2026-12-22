"""Native R3 evidence; no NVIDIA/AI workload. Run only on Windows."""
import argparse
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
import traceback
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT)]
from policy import Limits, Task
from run import supervise, acquire_cleanup_marker
from telemetry_isolation import IsolatedSensors
from telemetry_native import NativeWorker
from windows_job import WindowsJob, Accounting
from win32_gate_spawn import BOOL, DWORD, HANDLE
from native import Native as Inspection, ProcessHandle

FIXTURE = Path(__file__).with_name('r3_fixture.py')


def native_api():
    k = C.WinDLL('kernel32', use_last_error=True)
    for name, args, result in (
        ('GetCurrentProcess', [], HANDLE),
        ('GetProcessHandleCount', [HANDLE, C.POINTER(DWORD)], BOOL),
        ('DuplicateHandle', [HANDLE, HANDLE, HANDLE, C.POINTER(HANDLE), DWORD, BOOL, DWORD], BOOL),
        ('CloseHandle', [HANDLE], BOOL),
        ('WaitForSingleObject', [HANDLE, DWORD], DWORD),
        ('IsProcessInJob', [HANDLE, HANDLE, C.POINTER(BOOL)], BOOL),
    ):
        fn = getattr(k, name)
        fn.argtypes, fn.restype = args, result
    return k


def run_case(mode, run_seconds, query_ns):
    k = native_api()
    events = []
    owned = []
    natives = []
    retained = []
    def note(kind, **kwargs):
        events.append(dict(event=kind, ns=time.monotonic_ns(), **kwargs))
    def belongs(process, job):
        b = BOOL()
        if not k.IsProcessInJob(process, job, C.byref(b)):
            raise C.WinError(C.get_last_error())
        return bool(b.value)
    def retain(process):
        out = HANDLE()
        current = k.GetCurrentProcess()
        if not k.DuplicateHandle(current, process, current, C.byref(out), 0, False, 2):
            raise C.WinError(C.get_last_error())
        retained.append(out.value)
        return out.value
    def handles():
        n = DWORD()
        if not k.GetProcessHandleCount(k.GetCurrentProcess(), C.byref(n)):
            raise C.WinError(C.get_last_error())
        return n.value
    class Native(NativeWorker):
        def __init__(self):
            super().__init__()
            natives.append(self)
        def open(self, session, generation, gpu, profile):
            super().open(session, generation, gpu, mode, script=FIXTURE)
            owned.append(retain(self.proc.info.process))
            note('worker-created', pid=self.proc.pid,
                 exact_job=belongs(self.proc.info.process, self.job))
        def reap(self, deadline):
            note('worker-reap-enter')
            super().reap(deadline)
            note('worker-reap-confirmed')
    class AppJob(WindowsJob):
        def start(self, command, env, *, before_release):
            def authorize():
                worker = natives[-1]
                gate = self.proc.info.process
                owned.append(retain(gate))
                checks = dict(gate_in_app=belongs(gate, self.handle),
                              gate_in_worker=belongs(gate, worker.job),
                              worker_in_worker=belongs(worker.proc.info.process, worker.job),
                              worker_in_app=belongs(worker.proc.info.process, self.handle))
                note('two-jobs', **checks)
                assert checks == dict(gate_in_app=True, gate_in_worker=False,
                                      worker_in_worker=True, worker_in_app=False)
                deadline = before_release()
                note('authorized', go_deadline=deadline)
                return deadline
            return super().start(command, env, before_release=authorize)
        def close(self):
            note('app-cleanup-enter')
            super().close()
            note('app-cleanup-confirmed')
    before = handles()
    sensor = IsolatedSensors('GPU-fixture', mode, factory=Native,
                             query_ns=query_ns, start_ns=800_000_000)
    result, error, clean, marker_left = None, None, False, True
    with TemporaryDirectory(prefix='lmh-r3-') as tmp:
        marker = acquire_cleanup_marker(Path(tmp), name='telemetry-cleanup.pending')
        try:
            result = supervise(Task('fixture', [sys.executable, '-I', '-c',
                                               'import time; time.sleep(15)']),
                               Limits(stable_samples=1), sensor, AppJob,
                               wait_seconds=4, run_seconds=run_seconds)
        except BaseException:
            error = traceback.format_exc()
        finally:
            clean = sensor.close()
            if clean:
                marker.unlink()
            marker_left = marker.exists()
            if marker_left:
                try:
                    acquire_cleanup_marker(Path(tmp), name='telemetry-cleanup.pending')
                except RuntimeError:
                    note('restart-blocked')
    signals = [k.WaitForSingleObject(h, 0) for h in owned]
    for h in retained:
        k.CloseHandle(h)
    after = handles()
    ordered = [e['event'] for e in events]
    launched = 'authorized' in ordered
    expected = ('runtime limit' if mode == 'query' and run_seconds*1e9 <= query_ns
                else 'telemetry lost' if mode in ('query','half','oversize','old','late','crash')
                else 'runtime limit' if mode == 'shutdown' else None)
    pass_case = (error is None and clean and all(s == 0 for s in signals)
                 and not marker_left)
    if mode in ('init','no-read'):
        pass_case &= not launched and result is not None and result['status'] == 'not_started'
    else:
        pass_case &= (launched and result is not None and result.get('reason') == expected
                      and 'app-cleanup-confirmed' in ordered and 'worker-reap-confirmed' in ordered
                      and ordered.index('app-cleanup-confirmed') < ordered.index('worker-reap-confirmed'))
    return dict(mode=mode, run_seconds=run_seconds, query_ns=query_ns, status='PASS' if pass_case else 'FAIL',
                result=result, error=error, worker_cleanup=clean, marker_left=marker_left,
                original_process_signals=signals, handles_before=before, handles_after=after, events=events)


def measure_case(row, *, cold=False):
    # Measure outside run_case: its CPython stack still owns references when
    # taking its diagnostic snapshot. A separate cold case initializes lazy
    # process-wide facilities; its functional assertions are still required.
    k = native_api()
    def count():
        value = DWORD()
        if not k.GetProcessHandleCount(k.GetCurrentProcess(), C.byref(value)):
            raise C.WinError(C.get_last_error())
        return value.value
    before = count()
    result = run_case(*row)
    after = count()
    result['handles_outer_before'] = before
    result['handles_outer_after'] = after
    result['handle_check'] = 'cold_baseline' if cold else ('PASS' if after <= before + 2 else 'FAIL')
    if result['handle_check'] == 'FAIL':
        result['status'] = 'FAIL'
    return result


def crash_owner(path):
    native = NativeWorker()
    native.open('crash-fixture', 1, 'GPU-fixture', 'crash-owner', script=FIXTURE)
    inspection = Inspection()
    until = time.monotonic() + 8
    while time.monotonic() < until:
        pids = inspection.pids(native.job)
        if len(pids) >= 2:
            records = []
            for pid in pids:
                with_handle = ProcessHandle(inspection, pid, native.job)
                try:
                    records.append(dict(pid=pid, created=with_handle.created_filetime))
                finally:
                    with_handle.close()
            temp = path.with_suffix('.tmp')
            temp.write_text(json.dumps(records), encoding='utf-8')
            temp.replace(path)
            # Observer intentionally terminates this known owned supervisor.
            time.sleep(20)
            break
        time.sleep(.02)
    native.reap(time.monotonic_ns()+5_000_000_000)


def abrupt_owner_case():
    import ctypes.wintypes as W
    k = native_api()
    k.OpenProcess.argtypes, k.OpenProcess.restype = [DWORD, BOOL, DWORD], HANDLE
    k.GetProcessTimes.argtypes = [HANDLE, *([C.POINTER(W.FILETIME)]*4)]
    k.GetProcessTimes.restype = BOOL
    handles, records, error, signals = [], [], None, []
    with TemporaryDirectory(prefix='lmh-r3-crash-') as tmp:
        path = Path(tmp)/'identities.json'
        owner = subprocess.Popen([sys.executable, '-I', str(Path(__file__).resolve()),
                                  '--crash-owner', str(path)])
        try:
            until = time.monotonic()+10
            while not path.exists() and time.monotonic()<until and owner.poll() is None:
                time.sleep(.02)
            records = json.loads(path.read_text(encoding='utf-8'))
            for row in records:
                h = k.OpenProcess(0x1000 | 0x100000, False, row['pid'])
                if not h:
                    raise C.WinError(C.get_last_error())
                handles.append(h)
                times = [W.FILETIME() for _ in range(4)]
                if not k.GetProcessTimes(h, *map(C.byref, times)):
                    raise C.WinError(C.get_last_error())
                created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                assert created == row['created'] and k.WaitForSingleObject(h, 0) == 258
            # No Job handle held by observer; kill only this fixture owner.
            owner.kill()
            owner.wait(timeout=5)
            deadline = time.monotonic()+5
            for h in handles:
                signals.append(k.WaitForSingleObject(h, max(0, int((deadline-time.monotonic())*1000))))
        except Exception:
            error = traceback.format_exc()
        finally:
            if owner.poll() is None:
                owner.kill()
                owner.wait(timeout=5)
            for h in handles:
                k.CloseHandle(h)
    return dict(mode='kill-on-close', run_seconds=None, status='PASS' if (
        error is None and len(records)>=2 and len(signals)==len(records)
        and all(x==0 for x in signals)) else 'FAIL',
        identities=records, process_signals=signals, error=error)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    if os.name != 'nt':
        p.exit(2, 'PENDING WINDOWS VALIDATION: native Windows required\n')
    matrix = [('query', 1, 1_500_000_000), ('query', 2, 350_000_000),
              ('init', 1, 350_000_000), ('no-read', 1, 350_000_000),
              ('crash', 2, 350_000_000), ('half', 2, 350_000_000),
              ('oversize', 2, 350_000_000), ('old', 2, 350_000_000),
              ('late', 2, 350_000_000), ('shutdown', .35, 900_000_000)]
    cold = measure_case(('shutdown', .35, 900_000_000), cold=True)
    cases = [cold, *(measure_case(row) for row in matrix)]
    cases.append(abrupt_owner_case())
    paths = ['run.py', 'telemetry_wire.py', 'telemetry_native.py', 'telemetry_isolation.py',
             'telemetry_worker.py', 'win32_gate_spawn.py', 'windows_job.py',
             str(FIXTURE.relative_to(ROOT)), str(Path(__file__).relative_to(ROOT))]
    report = dict(platform=platform.platform(), python=sys.version, executable=sys.executable,
                  head=subprocess.check_output(['git','rev-parse','HEAD'], cwd=ROOT, text=True).strip(),
                  files={p:hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in paths}, cases=cases)
    with args.output.open('x', encoding='utf-8') as f:
        json.dump(report, f, indent=2)
    for c in cases:
        print(c['status'], c['mode'], c['run_seconds'])
    return 0 if all(c['status'] == 'PASS' for c in cases) else 1


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--crash-owner' and os.name == 'nt':
        crash_owner(Path(sys.argv[2]))
    else:
        raise SystemExit(main())
