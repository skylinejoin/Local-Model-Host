"""Prove a surviving, original descendant is reaped by the real Job."""
import time

from harness import check_clean, observed_job, require
from test_processes import command, events, publish, until


def test(directory, evidence):
    with observed_job(directory, evidence) as job:
        early = job.start(command(directory, "tree"), None,
                          before_release=lambda: time.monotonic_ns() + 6_000_000_000)
        ack = early or until(job.startup_result, 4, "no tree startup ACK")
        require(ack["status"] == "CREATED", f"tree did not start: {ack}")
        parent = job.watch(ack["pid"])
        child_event = until(lambda: events(directory, "descendant-created"), 4, "no descendant creation event")[0]
        child = job.watch(child_event["child_pid"])
        child_events = until(lambda: [e for e in events(directory, "app") if e["role"] == "descendant"],
                             4, "descendant startup evidence not published")
        require(len(child_events) == 1 and child_events[0]["reporter_pid"] == child.pid,
                "descendant identity not proved by independent fixture output")
        live = job.native.pids(job.handle)
        evidence["members_before_parent_exit"] = live
        require(set(live) == {job.proc.pid, parent.pid, child.pid}, f"incomplete Job membership: {live}")
        publish(directory, "continue-tree")
        code = job.proc.wait(timeout=6)
        evidence["gate_returncode"] = code
        require(code == 0 and parent.exited() and events(directory, "parent-exit"),
                "parent did not exit normally")
        active = job.accounting()
        evidence["accounting_after_parent_exit"] = active
        require(not child.exited() and active["active"] == 1 and job.native.pids(job.handle) == [child.pid],
                "original descendant must still be alive and the only active Job member")
    check_clean(evidence, 3)
