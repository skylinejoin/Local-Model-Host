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
from test_processes import HERE, command, events, publish, until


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
        self.identities = {}
        self.starts = 0
        self.last_ack = None
        super().__init__(limits)

    def note(self, key, value):
        self.evidence.setdefault(key, []).append(value)

    def watch(self, pid):
        if pid not in self.handles:
            proc = self.handles[pid] = ProcessHandle(self.native, pid, self.handle)
            identity = self.identities[pid] = dict(
                pid=pid, ppid=proc.ppid, exe=proc.exe, creation_filetime=proc.created_filetime,
                observed_ns=time.monotonic_ns(), live=True, is_process_in_target_job=True,
                target_job_handle=self.handle, process_handle=proc.handle, roles=[],
            )
            self.note("identities_in_job", identity)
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
            self.evidence["authorized_ns"] = time.monotonic_ns()
            self.evidence["deadline_ns"] = deadline
            return deadline

        def write(pipe, fields, allowed):
            actual = dict(self.replay) if self.replay is not None else dict(fields)
            publish(self.directory, "go-attempt", frame=actual)
            if self.scenario == "delayed_go":
                while time.monotonic_ns() < fields["deadline_ns"]:
                    time.sleep(.005)  # Case supplies a 1.2 s deadline.

            class ObservedPipe:
                def write(inner, payload):
                    begin = time.monotonic_ns()
                    count = pipe.write(payload)
                    end = time.monotonic_ns()
                    publish(self.directory, "go-write", timestamp_ns=begin, completed_ns=end, byte_count=count)
                    return count

            writes = 2 if self.scenario == "duplicate" else 1
            try:
                for _ in range(writes):
                    windows_job_baseline_write(ObservedPipe(), actual, allowed)
            except OSError as error:
                publish(self.directory, "go-write-fault", error_type=type(error).__name__, detail=str(error),
                        winerror=getattr(error, "winerror", None))
                raise
            publish(self.directory, "go-end", writes=writes)

        # The production writer thread invokes this wrapper. Join briefly via normal cleanup
        # if it is still finishing; gate-side instrumentation is in a separate process.
        with patch.object(windows_job, "write_frame", write):
            return super().start(args, env, before_release=authorize)

    def startup_result(self):
        ack = super().startup_result()
        if ack is not None:
            self.last_ack = ack
            self.evidence["startup_result"] = ack
            if self.scenario == "ack_loss":
                self.evidence["ack_reader_alive_at_unknown"] = self.startup.threads[0].is_alive()
                self.evidence["ack_observation_ns"] = time.monotonic_ns()
                self.evidence["ack_observation_deadline_ns"] = self.startup.observation_end
                one_event(self.directory, "ack-pipe-closed")
                capture_live_members(self, "hold")
            elif self.scenario in {"exit125", "marker"} and ack["status"] == "CREATED":
                role = "exit125" if self.scenario == "exit125" else "short"
                capture_live_members(self, role, app_launcher=ack["pid"])
                publish(self.directory, f"continue-{role}")
        return ack

    def _reap_assigned(self):
        if self.evidence.get("inject_cleanup_failure"):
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
                self.note("accounting_before_cleanup", self.accounting())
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
            if handle == original_handle:
                self.evidence["job_close_handle_result"] = bool(ok)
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
                    self.note("owned_process_exit", dict(pid=pid, signaled=gone,
                                                        creation_filetime=proc.created_filetime,
                                                        process_handle=proc.handle))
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


def one_event(directory, name, role=None):
    def matching():
        return [e for e in events(directory, name) if role is None or e.get("role") == role]
    matches = until(matching, 4, f"no {name} evidence for {role}")
    require(len(matches) == 1, f"expected a single {name} event for {role}: {matches}")
    return matches[0]


def capture_live_members(job, app_role=None, *, app_launcher=None, tree=False):
    directory, evidence = job.directory, job.evidence
    expected = set()
    topology = evidence["process_roles"] = {}

    def pair(role, launcher, expected_ppid, event):
        interpreter = event["reporter_pid"]
        topology[role] = dict(launcher_pid=launcher, interpreter_pid=interpreter,
                              has_redirector=launcher != interpreter)
        lp, ip = job.watch(launcher), job.watch(interpreter)
        require(lp.ppid == expected_ppid, f"{role} launcher {launcher} has unexpected PPID {lp.ppid}")
        require(ip.ppid == event["reporter_ppid"], f"{role} interpreter PPID disagrees with fixture event")
        require(ip.ppid == (launcher if launcher != interpreter else expected_ppid),
                f"{role} interpreter {interpreter} is not from the expected launch")
        require(os.path.samefile(lp.exe, sys.executable),
                f"{role} launcher image differs from configured Python: {lp.exe}")
        require(os.path.samefile(ip.exe, sys._base_executable),
                f"{role} interpreter image differs from base Python: {ip.exe}")
        for kind, proc in (("launcher", lp), ("interpreter", ip)):
            proc.verify_live_membership(job.handle)
            job.identities[proc.pid]["roles"].append(f"{role}.{kind}")
            expected.add(proc.pid)
        return interpreter

    gate = pair("gate", job.proc.pid, os.getpid(), one_event(directory, "gate-start"))
    if app_role:
        spawn = one_event(directory, "spawn-return")
        require(spawn["reporter_pid"] == gate, "Spawn was not issued by the observed Gate interpreter")
        launcher = spawn["child_pid"]
        require(app_launcher is None or app_launcher == launcher, "CREATED PID differs from Spawn PID")
        app = pair("application", launcher, gate, one_event(directory, "app", app_role))
    if tree:
        child = one_event(directory, "descendant-created")
        require(child["reporter_pid"] == app, "descendant was not created by the observed tree parent")
        pair("descendant", child["child_pid"], app, one_event(directory, "app", "descendant"))

    live = job.native.pids(job.handle)
    accounting = job.accounting()
    evidence.update(expected_member_pids=sorted(expected), members_during_execution=live,
                    accounting_during_execution=accounting)
    require(set(live) == expected, f"unexpected live Job membership: expected {sorted(expected)}, got {live}")
    require(accounting["active"] == len(live), f"ActiveProcesses differs from live membership: {accounting}")
    require(accounting["total"] == len(expected), f"unexplained lifetime Job processes: {accounting}")


def check_clean(evidence):
    acct = evidence.get("accounting_before_handle_close", [])
    require(bool(acct) and acct[-1]["active"] == 0, "missing ActiveProcesses==0 evidence")
    expected = set(evidence["expected_member_pids"])
    require(acct[-1]["total"] == len(expected), f"unexplained final TotalProcesses: {acct[-1]}")
    require(evidence.get("job_close_handle_result") and evidence.get("job_handle_invalid_after_close"),
            "Job handle release not verified")
    ids = evidence["identities_in_job"]
    require({item["pid"] for item in ids} == expected, "handle identity set differs from independently known roles")
    require(all(item["roles"] and item["live"] and item["is_process_in_target_job"] for item in ids),
            "missing live native Job membership evidence")
    original = {(item["pid"], item["creation_filetime"], item["process_handle"]) for item in ids}
    exited = {(item["pid"], item["creation_filetime"], item["process_handle"])
              for item in evidence.get("owned_process_exit", [])
              if item["signaled"]}
    require(exited == original, f"original process-handle exit evidence incomplete: {exited} != {original}")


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
