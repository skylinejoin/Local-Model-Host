"""Private, bounded Python-only fixtures. Never accept arbitrary app commands."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def publish(directory, prefix, **data):
    now = time.monotonic_ns()
    name = f"{prefix}-{os.getpid()}-{now}"
    tmp = directory / (name + ".tmp")
    tmp.write_text(json.dumps(dict(event=prefix, monotonic_ns=now, reporter_pid=os.getpid(), **data)), encoding="utf-8")
    tmp.rename(directory / (name + ".json"))


def events(directory, prefix):
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(directory.glob(f"{prefix}-*.json"))]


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
        return 125
    if role == "short":
        publish(directory, "app", role=role)
        time.sleep(.25)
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
        child = subprocess.Popen(command(directory, "descendant"), stdin=subprocess.DEVNULL, close_fds=True)
        publish(directory, "descendant-created", child_pid=child.pid)
        # Stay alive until the observer verifies all three processes are actually in the Job.
        try:
            until(lambda: list(directory.glob("continue-tree-*.json")), 6, "tree observer did not respond")
        except TimeoutError:
            return 99
        publish(directory, "parent-exit", child_pid=child.pid)
        return 0
    if role == "restart":
        sys.path.insert(0, str(HERE))
        from test_cleanup_marker import restart_probe
        return restart_probe(directory)
    raise ValueError("unknown fixture role: " + role)


def traced_gate(directory, scenario, epoch, attempt, handle, separator, *args):
    """Reuses production run_gate and real Windows pipes; exact clock injection is explicit."""
    import msvcrt
    sys.path.insert(0, str(ROOT))
    import gate_worker

    if separator != "--" or args not in (tuple(command(directory, "short")), tuple(command(directory, "hold"))):
        raise ValueError("Gate can only spawn the built-in fixture")
    fd = msvcrt.open_osfhandle(int(handle), os.O_WRONLY | os.O_BINARY)
    os.set_inheritable(fd, False)
    real_read = gate_worker.read_frame
    deadline = None

    def observe_read(pipe):
        nonlocal deadline
        if scenario == "duplicate":
            until(lambda: events(directory, "go-end"), 2, "second complete GO was not written")
        fields = real_read(pipe)
        deadline = fields["deadline_ns"]
        publish(directory, "gate-read", deadline_ns=deadline)
        if scenario == "delayed_gate":
            until(lambda: time.monotonic_ns() >= deadline, 5, "delay did not cross deadline")
        return fields

    def clock():
        real = time.monotonic_ns()
        checked = deadline if scenario == "exact" else real
        publish(directory, "gate-clock", actual_ns=real, checked_ns=checked)
        return checked

    with os.fdopen(fd, "wb", buffering=0) as outgoing:
        def spawn(*spawn_args, **kwargs):
            proc = subprocess.Popen(*spawn_args, **kwargs)
            publish(directory, "spawn-return", child_pid=proc.pid)
            if scenario == "ack_loss":
                until(lambda: events(directory, "app"), 1.5, "application did not execute before ACK fault")
                publish(directory, "ack-pipe-closed", child_pid=proc.pid)
                outgoing.close()  # EOF on an actual pipe, before run_gate can write CREATED.
            return proc

        # A closed RawIO reports ValueError, which the unchanged Gate handles.
        gate_worker.read_frame = observe_read
        return gate_worker.run_gate(sys.stdin.buffer, outgoing, epoch, attempt, args, clock_ns=clock, spawn=spawn)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "gate":
        raise SystemExit(traced_gate(Path(sys.argv[2]), *sys.argv[3:]))
    if len(sys.argv) != 3:
        raise SystemExit("expected fixture role and test directory")
    raise SystemExit(operate(sys.argv[1], Path(sys.argv[2])))
