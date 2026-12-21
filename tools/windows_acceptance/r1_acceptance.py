"""Native R1-only proof. No external application, telemetry or real marker."""
import argparse
import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import time
import traceback
from unittest.mock import patch

HERE = Path(__file__).resolve()
# Isolated Python (-I -S) does not add the script directory.
sys.path[:0] = [str(HERE.parent), str(HERE.parents[2])]
from test_processes import ROOT, events, publish, until
import gate_worker
from native import Native, ProcessHandle
from policy import Limits
import windows_job
from win32_gate_spawn import GateOwnershipError, GateProcess


SCENARIOS = ('normal', 'verify-fault', 'resume-fault', 'crash-before-resume', 'crash-before-go')
INCOMPATIBLE = 'incompatible-target-ui'
FIXTURE_SECONDS = 12


def require(ok, detail):
    if not ok:
        raise AssertionError(detail)


def first(directory, key):
    rows = until(lambda: events(directory, key), 8, f'no {key} evidence')
    require(len(rows) == 1, f'expected one {key} event')
    return rows[0]


def self_command(role, directory, *args):
    return [sys.executable, '-I', '-S', str(HERE), role, str(directory), *args]


def fixture(role, directory):
    if role == 'leaf':
        publish(directory, 'leaf-entry')
        time.sleep(FIXTURE_SECONDS)
        return 0
    child = subprocess.Popen(self_command('leaf', directory), stdin=subprocess.DEVNULL)
    publish(directory, 'app-entry', leaf_launcher_pid=child.pid,
            env_value=os.environ.get('LMH_R1_UNICODE'), argv=sys.argv[3:])
    print('LMH_R1_STDOUT_OK', flush=True)
    try:
        child.wait(timeout=FIXTURE_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=2)
    return 125


def gate_fixture(directory, epoch, attempt, handle, separator, *argv):
    import msvcrt
    if separator != '--' or list(argv) != self_command('app', directory, 'space and 中文', 'a"b'):
        return 96
    fd = msvcrt.open_osfhandle(int(handle), os.O_WRONLY | os.O_BINARY)
    os.set_inheritable(fd, False)
    publish(directory, 'gate-entry', exe=sys.executable)
    with os.fdopen(fd, 'wb', buffering=0) as ack:
        return gate_worker.run_gate(sys.stdin.buffer, ack, epoch, attempt, argv)


class ObservedProcess(GateProcess):
    def resume(self):
        job = self.observer
        # WindowsJob already checked membership using this exact original
        # CreateProcessW handle. Independently verify before making it runnable.
        with_watch = job.watch(self.pid, 'gate-launch')
        require(with_watch.pid == self.pid, 'independent Gate identity mismatch')
        self.verify_job(job.handle)
        publish(job.directory, 'before-resume', gate_pid=self.pid,
                native_process_handle=self.info.process, creation_filetime=with_watch.created_filetime,
                is_process_in_target_job=True)
        if job.scenario == 'resume-fault':
            raise GateOwnershipError('R1 injected resume failure before kernel call')
        if job.scenario == 'crash-before-resume':
            until(lambda: False, FIXTURE_SECONDS, 'crash observer did not stop worker')
        super().resume()
        publish(job.directory, 'after-resume', gate_pid=self.pid, previous_suspend_count=1)

    def verify_job(self, job):
        super().verify_job(job)
        if self.observer.scenario == 'verify-fault':
            raise GateOwnershipError('R1 injected membership verification failure')


class ObservedJob(windows_job.WindowsJob):
    def __init__(self, directory, scenario):
        super().__init__(Limits())
        self.directory, self.scenario = directory, scenario
        self.native = Native()
        self.watched = {}

    def _gate_argv(self, epoch, attempt, args, ack_handle):
        return self_command('gate', self.directory, epoch, attempt, str(ack_handle), '--', *args)

    def watch(self, pid, role):
        if pid not in self.watched:
            self.watched[pid] = ProcessHandle(self.native, pid, self.handle)
        p = self.watched[pid]
        p.verify_live_membership(self.handle)
        publish(self.directory, 'membership', role=role, pid=p.pid, image=p.exe, ppid=p.ppid,
                creation_filetime=p.created_filetime, is_process_in_target_job=True)
        return p

    def _reap_assigned(self):
        super()._reap_assigned()
        info = windows_job.Accounting()
        if not self.k.QueryInformationJobObject(self.handle, 1, C.byref(info), C.sizeof(info), None):
            raise C.WinError(C.get_last_error())
        require(info.ActiveProcesses == 0, 'target Job still has active processes')
        publish(self.directory, 'job-empty', active=info.ActiveProcesses, members=self.native.pids(self.handle))

    def observe_tree(self, reply):
        gate = first(self.directory, 'gate-entry')
        app = first(self.directory, 'app-entry')
        leaf = first(self.directory, 'leaf-entry')
        self.watch(gate['reporter_pid'], 'gate-interpreter')
        self.watch(reply['pid'], 'application-launch')
        self.watch(app['reporter_pid'], 'application-interpreter')
        self.watch(app['leaf_launcher_pid'], 'descendant-launch')
        self.watch(leaf['reporter_pid'], 'descendant-interpreter')
        for pid in self.native.pids(self.handle):
            self.watch(pid, 'job-enumeration')
        require(app['env_value'] == 'R1 中文', f'incorrect child environment: {app}')
        require(app['argv'] == ['space and 中文', 'a"b'], f'incorrect child argv: {app}')

    def close_watches(self):
        errors = []
        for pid, p in self.watched.items():
            try:
                signaled = p.exited(1500)
                publish(self.directory, 'original-handle-exit', pid=pid, signaled=signaled)
                require(signaled, f'PID {pid} did not exit on its original handle')
            except Exception as error:
                errors.append(error)
            finally:
                try:
                    p.close()
                except Exception as error:
                    errors.append(error)
        if errors:
            raise ExceptionGroup('owned process evidence/cleanup', errors)


def worker(directory, scenario, stdio, nesting):
    outer = None
    k = None
    try:
        if nesting == 'outer':
            k = C.WinDLL('kernel32', use_last_error=True)
            k.CreateJobObjectW.argtypes = [C.c_void_p, C.c_wchar_p]
            k.CreateJobObjectW.restype = C.c_void_p
            k.AssignProcessToJobObject.argtypes = [C.c_void_p, C.c_void_p]
            k.AssignProcessToJobObject.restype = C.c_int32
            k.GetCurrentProcess.restype = C.c_void_p
            k.CloseHandle.argtypes = [C.c_void_p]
            k.CloseHandle.restype = C.c_int32
            outer = k.CreateJobObjectW(None, None)
            if not outer or not k.AssignProcessToJobObject(outer, k.GetCurrentProcess()):
                raise C.WinError(C.get_last_error())
            publish(directory, 'outer-job-assigned')
        return worker_in_job(directory, scenario, stdio)
    finally:
        # The outer fixture has no KILL_ON_JOB_CLOSE and contains only this
        # worker and its descendants; the inner production Job owns termination.
        if outer and not k.CloseHandle(outer):
            raise C.WinError(C.get_last_error())


def worker_in_job(directory, scenario, stdio):
    job = ObservedJob(directory, scenario)
    # Save the numeric value only for checking invalidity after production close.
    target_handle = job.handle
    class ProcessForFixture(ObservedProcess):
        observer = job

    def authorize():
        publish(directory, 'before-go', gate_pid=job.proc.pid)
        if scenario == 'crash-before-go':
            gate = first(directory, 'gate-entry')
            job.watch(gate['reporter_pid'], 'gate-interpreter')
            publish(directory, 'crash-ready', gate_pid=job.proc.pid,
                    interpreter_pid=gate['reporter_pid'])
            until(lambda: False, FIXTURE_SECONDS, 'crash observer did not stop worker')
        return time.monotonic_ns() + 4_000_000_000

    env = {**os.environ, 'LMH_R1_UNICODE': 'R1 中文'}
    with patch.object(windows_job, 'GateProcess', ProcessForFixture):
        try:
            if stdio == 'headless':
                k = job.k
                k.SetStdHandle.argtypes = [C.c_uint32, C.c_void_p]
                k.SetStdHandle.restype = C.c_int32
                for slot in (-11, -12):
                    if not k.SetStdHandle(slot & 0xFFFFFFFF, None):
                        raise C.WinError(C.get_last_error())
            if scenario == INCOMPATIBLE:
                # Test-only nested Job conflict: a UI-restricted target cannot
                # be assigned inward once the worker is already in an outer Job.
                restrictions = C.c_uint32(1)  # JOB_OBJECT_UILIMIT_HANDLES
                job._set(4, restrictions)    # JobObjectBasicUIRestrictions
            publish(directory, 'worker-start', exe=sys.executable, stdio=stdio,
                    base_exe=getattr(sys, '_base_executable', None), python=sys.version)
            early = job.start(self_command('app', directory, 'space and 中文', 'a"b'),
                              env, before_release=authorize)
            if scenario == 'normal':
                require(early is None, f'normal GO rejected: {early}')
                reply = until(job.startup_result, 5, 'no Gate startup result')
                require(reply['status'] == 'CREATED', f'unexpected startup result: {reply}')
                publish(directory, 'startup-result', **reply)
                job.observe_tree(reply)
            else:
                reason = '' if early is None else early.get('reason', '')
                expected = 'CreateProcessW(Gate JOB_LIST)' if scenario == INCOMPATIBLE else 'R1 injected'
                require(early is not None and early['status'] == 'REJECTED'
                        and expected in reason, f'wrong fault result: {early}')
                publish(directory, 'startup-result', **early)
        finally:
            try:
                windows_job.close_job(job)
                require(job.native.handle_invalid(target_handle), 'closed target Job handle still valid')
                publish(directory, 'job-handle-released')
            finally:
                job.close_watches()
    return 0


class Observer:
    """Holds only process handles; must never keep the crashed worker's Job alive."""

    def __init__(self):
        self.native = Native()
        k = self.native.k
        k.TerminateProcess.argtypes = [C.c_void_p, C.c_uint32]
        k.TerminateProcess.restype = C.c_int32
        k.GetExitCodeProcess.argtypes = [C.c_void_p, C.POINTER(C.c_uint32)]
        k.GetExitCodeProcess.restype = C.c_int32

    def open(self, pid, terminate=False, expected_creation=None):
        k = self.native.k
        handle = k.OpenProcess(0x1000 | 0x100000 | (1 if terminate else 0), False, pid)
        if not handle:
            raise C.WinError(C.get_last_error())
        try:
            require(k.GetProcessId(handle) == pid, f'process identity mismatch for {pid}')
            if expected_creation is not None:
                from ctypes.wintypes import FILETIME
                times = [FILETIME() for _ in range(4)]
                if not k.GetProcessTimes(handle, *[C.byref(x) for x in times]):
                    raise C.WinError(C.get_last_error())
                created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
                require(created == expected_creation, f'process creation time changed for {pid}')
        except BaseException:
            k.CloseHandle(handle)
            raise
        return handle

    def crash_and_check(self, directory, scenario):
        ready = first(directory, 'before-resume' if scenario == 'crash-before-resume' else 'crash-ready')
        gate_info = first(directory, 'before-resume')
        started = first(directory, 'worker-start')
        handles = {}
        try:
            # The worker is the process emitting events, not necessarily Popen.pid:
            # for uv/venv that immediate PID can be the redirector.
            worker_handle = self.open(started['reporter_pid'], terminate=True)
            handles['worker'] = worker_handle
            handles['gate-launch'] = self.open(ready['gate_pid'],
                                               expected_creation=gate_info['creation_filetime'])
            if ready.get('interpreter_pid') not in (None, ready['gate_pid']):
                handles['gate-interpreter'] = self.open(ready['interpreter_pid'])
            require(not events(directory, 'app-entry'), 'application started before crash')
            if scenario == 'crash-before-resume':
                require(not events(directory, 'after-resume') and not events(directory, 'gate-entry'),
                        'Gate ran before the pre-resume crash point')
            k = self.native.k
            if not k.TerminateProcess(worker_handle, 19):
                raise C.WinError(C.get_last_error())
            for role, handle in handles.items():
                signaled = k.WaitForSingleObject(handle, 6000) == 0
                publish(directory, 'crash-original-handle-exit', role=role, signaled=signaled)
                require(signaled, f'{role} survived Supervisor loss')
            code = C.c_uint32()
            if not k.GetExitCodeProcess(worker_handle, C.byref(code)):
                raise C.WinError(C.get_last_error())
            require(code.value == 19, f'wrong actual Supervisor exit code: {code.value}')
        finally:
            for handle in handles.values():
                if not self.native.k.CloseHandle(handle):
                    raise C.WinError(C.get_last_error())


def run_case(directory, scenario, stdio, nesting):
    path = directory / 'worker.log'
    directory.mkdir()
    status, problem = 'FAIL', None
    worker_result = None
    crash = scenario.startswith('crash-')
    try:
        with path.open('wb') as log:
            config = ({'stdout': log, 'stderr': subprocess.STDOUT} if stdio == 'redirected'
                      else {'creationflags': subprocess.CREATE_NO_WINDOW} if stdio == 'headless' else {})
            proc = subprocess.Popen(self_command('worker', directory, scenario, stdio, nesting), **config)
            try:
                if crash:
                    Observer().crash_and_check(directory, scenario)
                worker_result = proc.wait(timeout=20)
                if not crash:
                    require(worker_result == 0, f'worker exit {worker_result}')
            finally:
                if proc.poll() is None:
                    # Only the owned Popen handle, never a kill-by-PID command.
                    proc.kill()
                    proc.wait(timeout=5)
        if scenario != 'normal':
            require(not events(directory, 'app-entry'), 'unexpected app start')
        if not crash:
            job_empty = first(directory, 'job-empty')
            require(job_empty['active'] == 0 and not job_empty['members'], 'Job not empty')
            first(directory, 'job-handle-released')
        if scenario == 'normal':
            pre = first(directory, 'before-resume')
            resumed = first(directory, 'after-resume')
            entered = first(directory, 'gate-entry')
            require(pre['monotonic_ns'] <= resumed['monotonic_ns']
                    and pre['monotonic_ns'] <= entered['monotonic_ns'], 'invalid Gate start evidence')
            if stdio == 'redirected':
                require(b'LMH_R1_STDOUT_OK' in path.read_bytes(), 'redirected stdout was not preserved')
        status = 'PASS'
    except Exception:
        problem = traceback.format_exc()
    evidence = sorted((json.loads(p.read_text(encoding='utf-8'))
                       for p in directory.glob('*.json')), key=lambda row: row['monotonic_ns'])
    return dict(scenario=scenario, stdio=stdio, nesting=nesting, status=status, error=problem,
                worker_exit=worker_result, evidence=evidence,
                redirected_output=path.read_text(encoding='utf-8', errors='replace'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--patch-sha256', required=True)
    parser.add_argument('--stdio', choices=('redirected', 'inherit', 'headless'), default='redirected')
    parser.add_argument('--nesting', choices=('default', 'outer'), default='default',
                        help='outer enables explicit nested Job and UI restriction cases')
    args = parser.parse_args()
    if len(args.patch_sha256) != 64 or any(c not in '0123456789abcdefABCDEF' for c in args.patch_sha256):
        parser.error('supply the hex SHA-256 of the applied patch')
    if os.name != 'nt':
        parser.exit(2, 'PENDING WINDOWS VALIDATION: native Windows required\n')
    args.output = args.output.resolve()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    paths = ['windows_job.py', 'win32_gate_spawn.py', str(HERE.relative_to(ROOT))]
    hashes = {p: hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in paths}
    base = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    with tempfile.TemporaryDirectory(prefix='lmh-r1-') as tmp:
        scenarios = (*SCENARIOS, INCOMPATIBLE) if args.nesting == 'outer' else SCENARIOS
        cases = [run_case(Path(tmp) / case, case, args.stdio, args.nesting) for case in scenarios]
    report = dict(head=base, applied_patch_sha256=args.patch_sha256.lower(), file_sha256=hashes,
                  platform=platform.platform(), windows_build=sys.getwindowsversion().build,
                  python=sys.version, executable=sys.executable,
                  base_executable=getattr(sys, '_base_executable', None), scenarios=cases)
    # Preserve existing evidence; never overwrite a prior acceptance file.
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    for case in cases:
        print(f"{case['status']} {case['scenario']}")
    return 0 if all(case['status'] == 'PASS' for case in cases) else 1


if __name__ == '__main__':
    if len(sys.argv) >= 3 and sys.argv[1] in {'worker', 'gate', 'app', 'leaf'}:
        if os.name != 'nt':
            raise SystemExit('PENDING WINDOWS VALIDATION: native Windows required')
        role, directory = sys.argv[1], Path(sys.argv[2])
        if role == 'worker':
            raise SystemExit(worker(directory, *sys.argv[3:]))
        if role == 'gate':
            raise SystemExit(gate_fixture(directory, *sys.argv[3:]))
        raise SystemExit(fixture(role, directory))
    raise SystemExit(main())
