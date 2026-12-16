"""Deadline tests: real IPC, actual Spawn count, explicit synthetic equality case."""
import time

from harness import check_clean, observed_job, require
from test_processes import command, events, publish, until


def capture_live_members(job, directory, evidence, created):
    """Capture every live venv launcher and interpreter before allowing exit."""
    gate_start = until(lambda: events(directory, "gate-start"),
                       3, "Gate interpreter did not publish its identity")[0]
    gate_worker_pid = gate_start["reporter_pid"]
    expected = {job.proc.pid, gate_worker_pid}

    if gate_worker_pid != job.proc.pid:
        require(gate_start["reporter_ppid"] == job.proc.pid,
                "Gate interpreter is not a child of the Popen process")

    if created:
        spawn = until(lambda: events(directory, "spawn-return"),
                      3, "Gate did not report application Popen")[0]
        app = until(lambda: events(directory, "app"),
                    3, "application interpreter did not publish its identity")[0]
        app_launcher_pid = spawn["child_pid"]
        app_worker_pid = app["reporter_pid"]
        require(spawn["reporter_pid"] == gate_worker_pid,
                "application Popen was not issued by the observed Gate process")
        if app_worker_pid != app_launcher_pid:
            require(app["reporter_ppid"] == app_launcher_pid,
                    "application interpreter is not a child of its Popen process")
        expected.update((app_launcher_pid, app_worker_pid))

    live = job.native.pids(job.handle)
    require(set(live) == expected,
            f"live Job membership differs from observed launcher/interpreter PIDs: "
            f"expected {sorted(expected)}, got {live}")

    for pid in sorted(expected):
        job.watch(pid)

    accounting = job.accounting()
    require(accounting["active"] == len(expected),
            f"ActiveProcesses does not match live process identities: {accounting}")
    require(accounting["total"] == len(expected),
            f"TotalProcesses does not match independently observed identities: {accounting}")

    evidence["expected_member_pids"] = sorted(expected)
    evidence["members_during_execution"] = live
    evidence["accounting_during_execution"] = accounting
    return len(expected)


def exercise(directory, evidence, scenario, expected, replay=None):
    with observed_job(directory, evidence, scenario, replay) as job:
        def deadline():
            return time.monotonic_ns() + (
                1_200_000_000 if scenario.startswith("delayed") else 5_000_000_000
            )

        early = job.start(command(directory, "short"), None, before_release=deadline)
        if scenario == "delayed_go":
            # The supervisor may legitimately classify the raced handoff as UNKNOWN.
            # Independently collect the Gate's rejection of the resulting EOF.
            evidence["supervisor_go_result"] = early
            require(early and early["status"] in {"START_UNKNOWN", "REJECTED"},
                    f"expired handoff was treated as sent: {early}")
            result = until(job.startup_result, 4, "no Gate rejection after expired GO")
        else:
            result = early or until(job.startup_result, 4, "no typed startup result")
        evidence["result"] = result
        require(result["status"] == expected, f"expected {expected}, got {result}")

        created = expected == "CREATED"
        member_count = capture_live_members(job, directory, evidence, created)

        # The short application is held until all of its actual Windows processes
        # have been opened, identified and checked for Job membership.
        if created:
            publish(directory, "continue-short")

        finished = until(lambda: events(directory, "gate-finished"),
                         4, "Gate did not finish after the fixture was released")
        require(len(finished) == 1, f"unexpected Gate completion events: {finished}")
        publish(directory, "continue-gate")

        gate_code = job.proc.wait(timeout=4)
        evidence["gate_returncode"] = gate_code

    check_clean(evidence, member_count)
    spawned = events(directory, "spawn-return")
    app = events(directory, "app")
    began, sent, read = (events(directory, key)
                         for key in ("go-begin", "go-end", "gate-read"))
    d = evidence["deadline_ns"]
    evidence["application_actually_created"] = bool(spawned)
    evidence["go_send_begin_ns"] = began[0]["monotonic_ns"] if began else None
    evidence["go_sent_ns"] = sent[0]["monotonic_ns"] if sent else None
    evidence["gate_received_ns"] = read[0]["monotonic_ns"] if read else None
    evidence["gate_received_deadline_ns"] = read[0]["deadline_ns"] if read else None
    require(len(spawned) == len(app) == int(created),
            "native Spawn/start count disagrees with verdict")
    require(gate_code == (0 if created else 125),
            f"unexpected Gate return code {gate_code}")
    require(len(began) == 1, "writer invocation not captured exactly once")
    if scenario == "delayed_go":
        require(not sent and not read, "expired writer sent a GO or Gate received one")
    else:
        require(len(sent) == len(read) == 1,
                "missing or duplicate complete wire evidence")
        require(
            began[0]["monotonic_ns"] < d
            and read[0]["deadline_ns"] == began[0]["frame"]["deadline_ns"],
            "GO timeline/identity mismatch"
        )
    checks = events(directory, "gate-clock")
    if scenario == "exact":
        require(len(checks) == 1 and checks[0]["checked_ns"] == d,
                "Gate did not test exactly D")
        evidence["clock_mode"] = "one test-only override: now == D"
    if scenario == "delayed_gate":
        require(len(checks) == 1 and checks[0]["checked_ns"] > d,
                "Gate was not delayed past D")
        require(sent[0]["monotonic_ns"] < d,
                "not a Gate delay: GO did not complete before D")
    if scenario == "duplicate":
        require(sent[0]["writes"] == 2,
                "second full frame did not enter the pipe")
    if scenario == "replay":
        require(result.get("reason") == "invalid authorization" and not checks,
                "old GO was not rejected by identity ahead of the clock check")
    return began[0]["frame"] if began else None


def test(directory, evidence):
    def case(scenario, expected, replay=None):
        location = directory / scenario
        location.mkdir()
        row = evidence[scenario] = {}
        return exercise(location, row, scenario, expected, replay)

    old = case("in_time", "CREATED")
    case("replay", "REJECTED", old)
    case("exact", "REJECTED")
    case("delayed_go", "REJECTED")
    case("delayed_gate", "REJECTED")
    case("duplicate", "CREATED")
