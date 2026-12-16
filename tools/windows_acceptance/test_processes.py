"""Private, bounded Python-only fixtures. Never accept arbitrary app commands."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]

DEADLINE_SCENARIOS = {
    "in_time", "replay", "exact", "delayed_go", "delayed_gate", "duplicate"
}


def publish(directory, prefix, *, timestamp_ns=None, **data):
    now = time.monotonic_ns() if timestamp_ns is None else timestamp_ns
    # monotonic_ns can return the same value for back-to-back calls on Windows.
    # A UUID keeps evidence filenames unique without weakening atomic publication.
    name = f"{prefix}-{os.getpid()}-{now}-{uuid.uuid4().hex}"
    tmp = directory / (name + ".tmp")
    payload = dict(
        event=prefix,
        monotonic_ns=now,
        reporter_pid=os.getpid(),
        reporter_ppid=os.getppid(),
        **data,
    )
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(directory / (name + ".json"))


def events(directory, prefix):
    rows = [json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(directory.glob(f"{prefix}-*.json"))]
    return [row for row in rows if prefix == "*" or row["event"] == prefix]


def until(predicate, seconds, label):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(.01)
    raise TimeoutError(label)


def command(directory, role):
    return [sys.executable, "-I", "-S", str(Path(__file__).resolve()), role, str(directory)]


def operate(role, directory):
    if role == "exit125":
        publish(directory, "app", role=role)
        until(lambda: events(directory, "continue-exit125"), 8, "exit-125 observer did not release application")
        publish(directory, "app-exit", role=role, exit_code=125)
        return 125
    if role == "short":
        publish(directory, "app", role=role)
        until(lambda: list(directory.glob("continue-short-*.json")),
              8, "deadline observer did not release short application")
        return 0
    if role == "hold":
        publish(directory, "app", role=role)
        time.sleep(20)  # Fallback only; the test must reap it well before this.
        return 0
    if role == "descendant":
        publish(directory, "app", role=role)
        time.sleep(20)
        return 0
    if role == "tree":
        publish(directory, "app", role=role)
        child = subprocess.Popen(command(directory, "descendant"),
                                 stdin=subprocess.DEVNULL, close_fds=True)
        publish(directory, "descendant-created", child_pid=child.pid)
        # Stay alive until the observer verifies every launcher and interpreter
        # is actually a member of the target Job.
        try:
            until(lambda: list(directory.glob("continue-tree-*.json")),
                  6, "tree observer did not respond")
        except TimeoutError:
            return 99
        publish(directory, "parent-exit", child_pid=child.pid)
        return 0
    if role == "restart":
        publish(directory, "app", role=role)
        sys.path.insert(0, str(HERE))
        from test_cleanup_marker import restart_probe
        result = restart_probe(directory)
        until(lambda: events(directory, "continue-restart"), 8, "restart observer did not release application")
        return result
    raise ValueError("unknown fixture role: " + role)


def traced_gate(directory, scenario, epoch, attempt, handle, separator, *args):
    """Reuses production run_gate and real Windows pipes; exact clock injection is explicit."""
    import msvcrt
    sys.path.insert(0, str(ROOT))
    import gate_worker

    allowed = {tuple(command(directory, role)) for role in ("short", "hold", "tree", "exit125", "restart")}
    if separator != "--" or tuple(args) not in allowed:
        raise ValueError("Gate can only spawn a built-in acceptance fixture")

    publish(directory, "gate-start", scenario=scenario)

    fd = msvcrt.open_osfhandle(int(handle), os.O_WRONLY | os.O_BINARY)
    os.set_inheritable(fd, False)
    real_read = gate_worker.read_frame
    deadline = None

    def observe_read(pipe):
        nonlocal deadline
        if scenario == "duplicate":
            until(lambda: events(directory, "go-end"),
                  2, "second complete GO was not written")
        fields = real_read(pipe)
        deadline = fields["deadline_ns"]
        publish(directory, "gate-read", deadline_ns=deadline)
        if scenario == "delayed_gate":
            until(lambda: time.monotonic_ns() > deadline,
                  5, "delay did not cross deadline")
        return fields

    def clock():
        real = time.monotonic_ns()
        checked = deadline if scenario == "exact" else real
        publish(directory, "gate-clock", actual_ns=real, checked_ns=checked)
        return checked

    with os.fdopen(fd, "wb", buffering=0) as outgoing:
        def spawn(*spawn_args, **kwargs):
            before = time.monotonic_ns()
            proc = subprocess.Popen(*spawn_args, **kwargs)
            after = time.monotonic_ns()
            publish(directory, "spawn-begin", timestamp_ns=before)
            publish(directory, "spawn-return", timestamp_ns=after, child_pid=proc.pid)
            if scenario == "ack_loss":
                until(lambda: events(directory, "app"), 1.5,
                      "application did not execute before ACK fault")
                outgoing.close()  # Close the interpreter's real pipe endpoint before CREATED.
                publish(directory, "ack-pipe-closed", child_pid=proc.pid)
            return proc

        # A closed RawIO reports ValueError, which the unchanged Gate handles.
        gate_worker.read_frame = observe_read
        result = gate_worker.run_gate(
            sys.stdin.buffer, outgoing, epoch, attempt, args,
            clock_ns=clock, spawn=spawn
        )

    publish(directory, "gate-finished", returncode=result)
    if scenario in DEADLINE_SCENARIOS:
        # Keep the real Gate interpreter alive until the observer has independently
        # opened its process handle and checked IsProcessInJob.
        until(lambda: list(directory.glob("continue-gate-*.json")),
              8, "deadline observer did not release Gate")
    return result


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "gate":
        raise SystemExit(traced_gate(Path(sys.argv[2]), *sys.argv[3:]))
    if len(sys.argv) != 3:
        raise SystemExit("expected fixture role and test directory")
    raise SystemExit(operate(sys.argv[1], Path(sys.argv[2])))
