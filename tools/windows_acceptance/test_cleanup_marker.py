"""Exercise the actual live CLI lifecycle against disposable state only."""
from contextlib import redirect_stderr, redirect_stdout
import ctypes as C
import io
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from test_processes import ROOT, command, events, publish, until


def invoke(state, fixture, factory):
    # Reject unsafe input before redirecting the CLI. Ancestors are newly allocated
    # by the harness; equality/descendant checks also catch junctions into user state.
    roots = [Path.home() / "AppData" / "Local" / "LocalModelHost"]
    if os.environ.get("LOCALAPPDATA"):
        roots.append(Path(os.environ["LOCALAPPDATA"]) / "LocalModelHost")
    target = (state / "LocalModelHost").resolve()
    if any(target == p.resolve() or p.resolve() in target.parents for p in roots):
        raise RuntimeError("refusing to touch real LocalModelHost cleanup state")
    sys.path.insert(0, str(ROOT))
    import run
    from harness import FixedSensors
    import telemetry_isolation

    class FixtureSensors(FixedSensors):
        # Exercise marker/Job lifecycle without creating a real telemetry Worker.
        def close(self):
            return True

    config = fixture / "config.json"
    config.write_text(json.dumps(dict(limits={}, task=dict(name="acceptance", command=command(fixture, "short")),
                                      gpu_uuid="GPU-acceptance-not-a-device")), encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    mutex_name = "Local\\LMH-Acceptance-" + uuid4().hex

    def isolated_kernel(*args, **kwargs):
        k = C.WinDLL(*args, **kwargs)
        orig = k.CreateMutexW
        orig.argtypes = [C.c_void_p, C.c_int, C.c_wchar_p]
        orig.restype = C.c_void_p

        def create_mutex(attrs, owned, _production_name):
            return orig(attrs, owned, mutex_name)

        return SimpleNamespace(CreateMutexW=create_mutex, CloseHandle=k.CloseHandle)

    argv = ["run.py", str(config), "--execute-experimental"]
    sandbox_ctypes = SimpleNamespace(WinDLL=isolated_kernel, c_void_p=C.c_void_p,
                                     get_last_error=C.get_last_error)
    with (patch.object(run, "C", sandbox_ctypes),
          patch.object(run, "WindowsJob", factory),
          patch.object(telemetry_isolation, "IsolatedSensors", FixtureSensors),
          patch.dict(os.environ, {"LOCALAPPDATA": str(state)}),
          patch.object(sys, "argv", argv),
          redirect_stdout(out), redirect_stderr(err)):
        try:
            run.main()
        except SystemExit as result:
            return dict(exit_code=result.code, stdout=out.getvalue(), stderr=err.getvalue())
    raise AssertionError("CLI did not return its normal exit status")


def restart_probe(directory):
    def forbidden(_):
        publish(directory, "unexpected-backend")
        raise AssertionError("blocked restart reached Job creation")

    result = invoke(directory / "state", directory, forbidden)
    publish(directory, "restart-result", result=result)
    return 0 if result["exit_code"] == 2 and "cleanup is unconfirmed" in result["stderr"] else 99


def test(directory, evidence):
    from harness import ObservedJob, capture_live_members, check_clean, observed_job, require

    # Never create or delete the user's actual marker, including on error.
    state = directory / "state"
    marker = state / "LocalModelHost" / "live-cleanup.pending"

    def attempt(label, inject=False):
        location = directory / label
        location.mkdir()
        row = evidence[label] = {"inject_cleanup_failure": inject}
        jobs = []

        def create(limits):
            row["marker_existed_before_job_creation"] = marker.is_file()
            require(row["marker_existed_before_job_creation"], "live CLI did not create the marker")
            job = ObservedJob(limits, location, row, "marker")
            jobs.append(job)
            return job

        try:
            result = invoke(state, location, create)
            row["cli"] = result
            row["marker_after_cli"] = marker.is_file()
        finally:
            for job in jobs:
                if job.handle:
                    row["test_only_rescue_attempt"] = True
                    row["inject_cleanup_failure"] = False
                    job.close()  # Genuine owned-Job cleanup. Do NOT clear marker here.
        check_clean(row)
        return row

    normal = attempt("normal")
    require(normal["cli"]["exit_code"] == 0 and not normal["marker_after_cli"], "normal CLI did not clear marker")
    failed = attempt("fault", inject=True)
    require(failed["cli"]["exit_code"] == 2 and failed["marker_after_cli"] and marker.is_file()
            and len(failed.get("cleanup_fault", [])) == 2
            and "cleanup retry failed" in failed["cli"]["stderr"], "cleanup failure was masked or marker removed")

    def forbidden(_):
        raise AssertionError("blocked controller reached Job creation")

    current = invoke(state, directory, forbidden)
    evidence["existing_marker_cli"] = current
    require(current["exit_code"] == 2 and "cleanup is unconfirmed" in current["stderr"]
            and marker.is_file(), "existing marker failed to block live admission")
    probe = evidence["new_controller"] = {}
    with observed_job(directory, probe, "restart") as job:
        first = job.start(command(directory, "restart"), None,
                          before_release=lambda: time.monotonic_ns() + 6_000_000_000)
        ack = first or until(job.startup_result, 4, "no restart probe startup acknowledgement")
        require(ack["status"] == "CREATED", f"could not start isolated restart probe: {ack}")
        capture_live_members(job, "restart", app_launcher=ack["pid"])
        result = until(lambda: events(directory, "restart-result"), 4, "new controller did not report marker check")
        publish(directory, "continue-restart")
        require(job.proc.wait(timeout=6) == 0, "new controller did not reject the retained marker")
        require(len(result) == 1 and result[0]["reporter_pid"] == probe["process_roles"]["application"]["interpreter_pid"]
                and not events(directory, "unexpected-backend") and marker.is_file(),
                "restart result ambiguous or changed persistent marker")
        probe["cli"] = result[0]["result"]
    check_clean(probe)

    # Simulate operator-approved recovery only after the failed job's rescue was independently confirmed.
    marker.unlink()
    recovered = attempt("recovered")
    require(recovered["cli"]["exit_code"] == 0 and not marker.exists(), "clean state did not allow a new run")
