"""Drop only the ACK transport, not the application's creation evidence."""
from harness import check_clean, job_run, require
from test_processes import events


def test(directory, evidence):
    result = job_run(directory, evidence, "hold", "ack_loss")
    made = events(directory, "spawn-return")
    app = events(directory, "app")
    fault = events(directory, "ack-pipe-closed")
    require(len(made) == len(app) == len(fault) == 1, "expected one Spawn, one app start and one wire fault")
    require(made[0]["child_pid"] == fault[0]["child_pid"] == app[0]["reporter_pid"], "PID evidence mismatch")
    require(made[0]["monotonic_ns"] <= fault[0]["monotonic_ns"]
            and app[0]["monotonic_ns"] <= fault[0]["monotonic_ns"], "fault must follow creation and execution")
    require(evidence.get("app_alive_when_ack_fault_observed"), "original application was not independently alive")
    require(evidence.get("start_calls") == 1, "Supervisor called start again")
    require(result.get("launch_status") == "START_UNKNOWN" and result["status"] == "interrupted_unknown"
            and result.get("reason") == "invalid or missing startup acknowledgement", f"unexpected result: {result}")
    check_clean(evidence, 2)


def exit125(directory, evidence):
    result = job_run(directory, evidence, "exit125")
    app = events(directory, "app")
    ack = evidence.get("startup_result", {})
    require(len(app) == 1 and ack.get("pid") == app[0]["reporter_pid"] and ack.get("status") == "CREATED",
            "creation was not independently corroborated by the application's PID")
    require(result.get("launch_status") == "CREATED" and result["status"] == "failed"
            and result.get("exit_code") == 125, f"exit 125 confused with Gate rejection: {result}")
    check_clean(evidence, 2)
