"""Drop only the ACK transport, not the application's creation evidence."""
from harness import check_clean, job_run, require
from test_processes import events


def test(directory, evidence):
    result = job_run(directory, evidence, "hold", "ack_loss")
    made = events(directory, "spawn-return")
    app = events(directory, "app")
    fault = events(directory, "ack-pipe-closed")
    require(len(made) == len(app) == len(fault) == 1, "expected one Spawn, one app start and one wire fault")
    topology = evidence["process_roles"]["application"]
    require(made[0]["child_pid"] == fault[0]["child_pid"] == topology["launcher_pid"]
            and app[0]["reporter_pid"] == topology["interpreter_pid"], "PID evidence mismatch")
    require(made[0]["monotonic_ns"] <= fault[0]["monotonic_ns"]
            and app[0]["monotonic_ns"] <= fault[0]["monotonic_ns"], "fault must follow creation and execution")
    require(evidence.get("start_calls") == 1, "Supervisor called start again")
    # A venv launcher can keep a duplicate write handle open after its interpreter
    # closes the ACK endpoint. The missing frame then surfaces as a bounded timeout.
    require(result.get("launch_status") == "START_UNKNOWN" and result["status"] == "interrupted_unknown",
            f"unexpected result: {result}")
    if result.get("reason") == "startup acknowledgement timeout":
        require(evidence["process_roles"]["gate"]["has_redirector"]
                and fault[0]["monotonic_ns"] < evidence["ack_observation_deadline_ns"]
                <= evidence["ack_observation_ns"], "timeout was not preceded by loss on the redirector ACK path")
    else:
        require(result.get("reason") == "invalid or missing startup acknowledgement", f"unexpected result: {result}")
    check_clean(evidence)


def exit125(directory, evidence):
    result = job_run(directory, evidence, "exit125", "exit125")
    app = events(directory, "app")
    app_exit = events(directory, "app-exit")
    ack = evidence.get("startup_result", {})
    topology = evidence["process_roles"]["application"]
    require(len(app) == len(app_exit) == 1 and ack.get("pid") == topology["launcher_pid"]
            and app[0]["reporter_pid"] == app_exit[0]["reporter_pid"] == topology["interpreter_pid"]
            and app_exit[0]["exit_code"] == 125 and ack.get("status") == "CREATED",
            "CREATED and intentional exit 125 were not corroborated by application identity")
    require(result.get("launch_status") == "CREATED" and result["status"] == "failed"
            and result.get("exit_code") == 125, f"exit 125 confused with Gate rejection: {result}")
    check_clean(evidence)
