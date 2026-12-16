"""Shared test plumbing. The real controller, Gate and Win32 calls stay in charge."""
import ctypes as C
from contextlib import contextmanager
import os
import subprocess
import sys
import time
from unittest.mock import patch

import run
import windows_job
from native import Native, ProcessHandle
from policy import Limits, Snapshot, Task
from test_processes import HERE, command, events, publish


def require(condition, message):
    if not condition:
        raise AssertionError(message)


class FixedSensors:
    """No GPU, model or host telemetry needed for these launch/cleanup cases."""
    def __init__(self, *args, **kwargs):
        pass

    def sample(self):
        return Snapshot(0, 65536, 65536, 0, 65536)

    def close(self):
        pass


class ObservedJob(windows_job.WindowsJob):
    def __init__(self, limits, directory, evidence, scenario="native", replay=None):
        self.native = Native()
        self.directory, self.evidence, self.scenario = directory, evidence, scenario
        self.replay = replay
        self.handles = {}
        self.starts = 0
        self.last_ack = None
        super().__init__(limits)

    def note(self, key, value):
        self.evidence.setdefault(key, []).append(value)

    def watch(self, pid):
        if pid not in self.handles:
            self.handles[pid] = ProcessHandle(self.native, pid, self.handle)
            self.note("identities_in_job", dict(pid=pid, creation_filetime=self.handles[pid].created_filetime))
        return self.handles[pid]

    def accounting(self):
        info = windows_job.Accounting()
        if not self.native.k.QueryInformationJobObject(self.handle, 1, C.byref(info), C.sizeof(info), None):
            raise C.WinError(C.get_last_error())
        return dict(active=info.ActiveProcesses, total=info.TotalProcesses)

    def _launch_gate(self, epoch, attempt, args, env):
        create = subprocess.Popen

        def launch(argv, *a, **kw):
            self.note("gate_identity", dict(epoch=epoch, attempt=attempt))
            if self.scenario != "native":
                argv = [*argv[:3], str(HERE / "test_processes.py"), "gate",
                        str(self.directory), self.scenario, *argv[4:]]
            gate = create(argv, *a, **kw)
            self.note("gate_pids", gate.pid)
            return gate

        with patch.object(windows_job.subprocess, "Popen", launch):
            return super()._launch_gate(epoch, attempt, args, env)

    def start(self, args, env, *, before_release):
        self.starts += 1
        self.evidence["start_calls"] = self.starts

        def authorize():
            self.watch(self.proc.pid)  # Called only after successful production assignment.
            deadline = before_release()
            self.evidence["deadline_ns"] = deadline
            return deadline

        def write(pipe, fields, allowed):
            actual = dict(self.replay) if self.replay is not None else dict(fields)
            publish(self.directory, "go-begin", frame=actual)
            if self.scenario == "delayed_go":
                while time.monotonic_ns() < fields["deadline_ns"]:
                    time.sleep(.005)  # Case supplies a 1.2 s deadline.
            windows_job_baseline_write(pipe, actual, allowed)
            if self.scenario == "duplicate":
                windows_job_baseline_write(pipe, actual, allowed)
            publish(self.directory, "go-end", writes=2 if self.scenario == "duplicate" else 1)

        # The production writer thread invokes this wrapper. Join briefly via normal cleanup
        # if it is still finishing; gate-side instrumentation is in a separate process.
        with patch.object(windows_job, "write_frame", write):
            return super().start(args, env, before_release=authorize)

    def startup_result(self):
        ack = super().startup_result()
        if ack is not None:
            if self.scenario == "ack_loss":
                seen = events(self.directory, "spawn-return")
                require(len(seen) == 1, f"Expected one successful Spawn before ACK loss, got {seen}")
                self.evidence["app_alive_when_ack_fault_observed"] = not self.watch(seen[0]["child_pid"]).exited()
            self.last_ack = ack
            self.evidence["startup_result"] = ack
        return ack

    def _reap_assigned(self):
        if self.scenario == "native" and self.evidence.get("inject_cleanup_failure"):
            self.note("cleanup_fault", "injected accounting verification error")
            raise OSError("acceptance fault: could not confirm Job accounting")
        super()._reap_assigned()

    def close(self):
        # Save diagnostics even when the production close fails. Never clear an injected error.
        errors = []
        if self.handle and self.assigned:
            try:
                pids = self.native.pids(self.handle)
                self.note("pids_before_cleanup", pids)
                for pid in pids:
                    try:
                        self.watch(pid)
                    except OSError:
                        # A tracked/exiting process can leave between enumeration and OpenProcess.
                        if pid in self.native.pids(self.handle):
                            raise
            except Exception as exc:
                errors.append(exc)
        original_handle = self.handle
        real_close_handle = self.k.CloseHandle

        def checked_close(handle):
            if handle == original_handle:
                try:
                    snapshot = self.accounting()
                    self.note("accounting_before_handle_close", snapshot)
                    require(snapshot["active"] == 0 and not self.native.pids(handle), "Job closed while nonempty")
                except Exception as exc:
                    errors.append(exc)
            ok = real_close_handle(handle)
            if handle == original_handle and ok:
                self.evidence["job_handle_invalid_after_close"] = self.native.handle_invalid(handle)
                if not self.evidence["job_handle_invalid_after_close"]:
                    errors.append(RuntimeError("closed Job handle still resolves"))
            return ok

        try:
            with patch.object(self.k, "CloseHandle", checked_close):
                super().close()
        except Exception as exc:
            self.note("cleanup_errors", str(exc))
            errors.append(exc)
        # On failed close the handle stays available for the production retry, and
        # for an explicitly logged rescue after the injected fault is removed.
        if not self.handle:
            for pid, proc in self.handles.items():
                try:
                    gone = proc.exited(1500)
                    self.note("owned_process_exit", dict(pid=pid, signaled=gone))
                    require(gone, f"PID {pid} still alive (original process handle)")
                except Exception as exc:
                    errors.append(exc)
                finally:
                    proc.close()
            self.handles.clear()
        for exc in errors:
            self.note("cleanup_diagnostics", repr(exc))
        if errors:
            raise RuntimeError("; ".join(str(e) for e in errors)) from errors[0]


windows_job_baseline_write = windows_job.write_frame


def check_clean(evidence, total=None):
    acct = evidence.get("accounting_before_handle_close", [])
    require(bool(acct) and acct[-1]["active"] == 0, "missing ActiveProcesses==0 evidence")
    if total is not None:
        require(acct[-1]["total"] == total, f"expected {total} lifetime Job processes; got {acct[-1]}")
    require(evidence.get("job_handle_invalid_after_close") is True, "Job handle release not verified")
    require(bool(evidence.get("owned_process_exit")), "no independently observed Windows process exit")
    good = {item["pid"] for item in evidence["owned_process_exit"] if item["signaled"]}
    expected = {item["pid"] for item in evidence["identities_in_job"]}
    require(good == expected, f"owned PID exit evidence incomplete: expected {expected}, got {good}")


@contextmanager
def observed_job(directory, evidence, scenario="native", replay=None):
    job = ObservedJob(Limits(), directory, evidence, scenario, replay)
    try:
        with run.managed_job(job):
            yield job
    except windows_job.CleanupError as exc:
        evidence["cleanup_unconfirmed"] = not exc.retry_cleanup()
        evidence["cleanup_retry_error"] = repr(exc.retry_error)
        raise


def job_run(directory, evidence, role, scenario="native"):
    def factory(limits):
        return ObservedJob(limits, directory, evidence, scenario)

    try:
        result = run.supervise(Task("harmless acceptance fixture", command(directory, role)),
                               Limits(), FixedSensors(), factory, wait_seconds=12, run_seconds=5,
                               env=os.environ.copy())
    except windows_job.CleanupError as exc:
        evidence["cleanup_unconfirmed"] = not exc.retry_cleanup()
        evidence["cleanup_retry_error"] = repr(exc.retry_error)
        raise
    evidence["supervisor_result"] = result
    return result
