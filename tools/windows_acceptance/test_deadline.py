"""Deadline tests: real IPC, actual Spawn count, explicit synthetic equality case."""
import time

from harness import check_clean, observed_job, require
from test_processes import command, events, until


def exercise(directory, evidence, scenario, expected, replay=None):
    with observed_job(directory, evidence, scenario, replay) as job:
        def deadline():
            return time.monotonic_ns() + (1_200_000_000 if scenario.startswith("delayed") else 5_000_000_000)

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
        gate_code = job.proc.wait(timeout=4)
        evidence["gate_returncode"] = gate_code
    created = expected == "CREATED"
    check_clean(evidence, 2 if created else 1)
    spawned = events(directory, "spawn-return")
    app = events(directory, "app")
    began, sent, read = (events(directory, key) for key in ("go-begin", "go-end", "gate-read"))
    d = evidence["deadline_ns"]
    evidence["application_actually_created"] = bool(spawned)
    evidence["go_send_begin_ns"] = began[0]["monotonic_ns"] if began else None
    evidence["go_sent_ns"] = sent[0]["monotonic_ns"] if sent else None
    evidence["gate_received_ns"] = read[0]["monotonic_ns"] if read else None
    evidence["gate_received_deadline_ns"] = read[0]["deadline_ns"] if read else None
    require(result["status"] == expected, f"expected {expected}, got {result}")
    require(len(spawned) == len(app) == int(created), "native Spawn/start count disagrees with verdict")
    require(gate_code == (0 if created else 125), f"unexpected Gate return code {gate_code}")
    require(len(began) == 1, "writer invocation not captured exactly once")
    if scenario == "delayed_go":
        require(not sent and not read, "expired writer sent a GO or Gate received one")
    else:
        require(len(sent) == len(read) == 1, "missing or duplicate complete wire evidence")
        require(began[0]["monotonic_ns"] < d and read[0]["deadline_ns"] == began[0]["frame"]["deadline_ns"],
                "GO timeline/identity mismatch")
    checks = events(directory, "gate-clock")
    if scenario == "exact":
        require(len(checks) == 1 and checks[0]["checked_ns"] == d, "Gate did not test exactly D")
        evidence["clock_mode"] = "one test-only override: now == D"
    if scenario == "delayed_gate":
        require(len(checks) == 1 and checks[0]["checked_ns"] > d, "Gate was not delayed past D")
        require(sent[0]["monotonic_ns"] < d, "not a Gate delay: GO did not complete before D")
    if scenario == "duplicate":
        require(sent[0]["writes"] == 2, "second full frame did not enter the pipe")
    if scenario == "replay":
        require(result.get("reason") == "invalid authorization" and not checks,
                "old GO was not rejected by identity ahead of the clock check")
    return began[0]["frame"]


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
