"""Prove a surviving, original descendant is reaped by the real Job."""
import time

from harness import capture_live_members, check_clean, observed_job, one_event, require
from test_processes import command, publish, until


def test(directory, evidence):
    with observed_job(directory, evidence, "tree") as job:
        early = job.start(command(directory, "tree"), None,
                          before_release=lambda: time.monotonic_ns() + 6_000_000_000)
        ack = early or until(job.startup_result, 4, "no tree startup ACK")
        require(ack["status"] == "CREATED", f"tree did not start: {ack}")
        capture_live_members(job, "tree", app_launcher=ack["pid"], tree=True)
        descendant = evidence["process_roles"]["descendant"]
        children = {descendant["launcher_pid"], descendant["interpreter_pid"]}
        publish(directory, "continue-tree")
        code = job.proc.wait(timeout=6)
        evidence["gate_returncode"] = code
        parent = one_event(directory, "parent-exit")
        require(code == 0 and parent["reporter_pid"] == evidence["process_roles"]["application"]["interpreter_pid"]
                and parent["child_pid"] == descendant["launcher_pid"], "parent did not exit normally")
        for pid in set(job.handles) - children:
            require(job.handles[pid].exited(1500), f"original Gate or parent PID {pid} survived")
        live = job.native.pids(job.handle)
        accounting = job.accounting()
        evidence["members_after_parent_exit"] = live
        evidence["accounting_after_parent_exit"] = accounting
        require(set(live) == children and accounting["active"] == len(children),
                f"after parent exit, expected exactly original descendants {children}, got {live}, {accounting}")
        require(accounting["total"] == len(job.handles), "TotalProcesses changed after parent exit")
        for pid in sorted(children):
            job.handles[pid].verify_live_membership(job.handle)
        evidence["original_descendants_reverified_in_job"] = sorted(children)
    check_clean(evidence)
