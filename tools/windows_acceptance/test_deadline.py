"""Deadline tests: real IPC, actual Spawn count, explicit synthetic equality case."""
import time

from harness import capture_live_members, check_clean, observed_job, require
from test_processes import command, events, publish, until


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
        if created:
            capture_live_members(job, "short", app_launcher=result["pid"])
        else:
            capture_live_members(job)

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

    check_clean(evidence)
    spawned = events(directory, "spawn-return")
    spawn_began = events(directory, "spawn-begin")
    app = events(directory, "app")
    attempts, writes, sent, read, faults = (events(directory, key) for key in
                                           ("go-attempt", "go-write", "go-end", "gate-read", "go-write-fault"))
    d = evidence["deadline_ns"]
    evidence["application_actually_created"] = bool(spawned)
    evidence["go_send_begin_ns"] = min(e["monotonic_ns"] for e in writes) if writes else None
    evidence["go_sent_ns"] = max(e["completed_ns"] for e in writes) if sent and writes else None
    evidence["gate_received_ns"] = read[0]["monotonic_ns"] if read else None
    evidence["gate_received_deadline_ns"] = read[0]["deadline_ns"] if read else None
    evidence["spawn_call_ns"] = spawn_began[0]["monotonic_ns"] if spawn_began else None
    evidence["spawn_return_ns"] = spawned[0]["monotonic_ns"] if spawned else None
    require(len(spawn_began) == len(spawned) == len(app) == int(created),
            "native Spawn/start count disagrees with verdict")
    require(gate_code == (0 if created else 125),
            f"unexpected Gate return code {gate_code}")
    require(len(attempts) == 1 and evidence["authorized_ns"] < d, "missing in-time parent authorization")
    if scenario == "delayed_go":
        require(not writes and not sent and not read, "expired writer sent a GO or Gate received one")
        require(len(faults) == 1 and faults[0]["error_type"] == "TimeoutError"
                and faults[0]["monotonic_ns"] >= d, "writer did not observe the injected deadline")
    else:
        require(writes and all(w["byte_count"] > 0 for w in writes) and not faults
                and len(sent) == len(read) == 1,
                "missing or duplicate complete wire evidence")
        require(
            evidence["authorized_ns"] <= evidence["go_send_begin_ns"] <= evidence["go_sent_ns"] < d
            and read[0]["deadline_ns"] == attempts[0]["frame"]["deadline_ns"],
            "GO timeline/identity mismatch"
        )
    if created:
        require(evidence["gate_received_ns"] <= evidence["spawn_call_ns"] <= evidence["spawn_return_ns"] < d,
                "application did not complete process creation within the observed Deadline")
    checks = events(directory, "gate-clock")
    if scenario == "exact":
        require(len(checks) == 1 and checks[0]["checked_ns"] == d
                and result.get("reason") == "admission timeout",
                "Gate did not test exactly D")
        evidence["clock_mode"] = "one test-only override: now == D"
    if scenario == "delayed_gate":
        require(len(checks) == 1 and checks[0]["checked_ns"] > d,
                "Gate was not delayed past D")
        require(evidence["gate_received_ns"] < d and result.get("reason") == "admission timeout",
                "Gate did not receive GO in time and then reject after the injected delay")
    if scenario == "duplicate":
        require(sent[0]["writes"] == 2,
                "second full frame did not enter the pipe")
    if scenario == "replay":
        frame = attempts[0]["frame"]
        identity = evidence["gate_identity"][0]
        require((frame["epoch"], frame["attempt"]) != (identity["epoch"], identity["attempt"])
                and result.get("reason") == "invalid authorization" and not checks,
                "old GO was not rejected by identity ahead of the clock check")
    return attempts[0]["frame"]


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
