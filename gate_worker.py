"""Trusted, one-shot gate. The application never inherits the reply pipe."""
import json
import os
import subprocess
import sys
import time

VERSION = 1
MAX_FRAME = 512
REJECT_EXIT = 125


def read_frame(pipe):
    line = pipe.readline(MAX_FRAME + 1)
    if not line.endswith(b'\n') or len(line) > MAX_FRAME:
        raise ValueError('missing, truncated or oversized control frame')
    def unique(fields):
        obj = dict(fields)
        if len(obj) != len(fields):
            raise ValueError('duplicate control field')
        return obj
    obj = json.loads(line, object_pairs_hook=unique)
    if type(obj) is not dict:
        raise ValueError('invalid control frame')
    return obj


def write_frame(pipe, fields, allowed=lambda: True):
    frame = json.dumps(fields, separators=(',', ':')).encode('ascii') + b'\n'
    if len(frame) > MAX_FRAME:
        raise ValueError('control frame too large')
    for_left = memoryview(frame)
    while for_left:
        if not allowed():
            raise TimeoutError('control frame deadline')
        n = pipe.write(for_left)
        if type(n) is not int or not 0 < n <= len(for_left):
            raise OSError('incomplete control write')
        for_left = for_left[n:]


def run_gate(incoming, outgoing, epoch, attempt, command, *,
             clock_ns=time.monotonic_ns, spawn=subprocess.Popen):
    identity = {'v': VERSION, 'epoch': epoch, 'attempt': attempt}

    def report(status, **extra):
        try:
            write_frame(outgoing, dict(identity, status=status, **extra))
        except (OSError, ValueError):
            # The supervisor owns the Job and treats a missing reply as unknown.
            pass

    try:
        fields = read_frame(incoming)
        d = fields.get('deadline_ns')
        if (set(fields) != {*identity, 'deadline_ns'} or
                type(fields.get('v')) is not int or
                any(fields.get(k) != v for k, v in identity.items()) or
                type(d) is not int or not 0 < d < 2**63 or not command):
            raise ValueError('invalid authorization')
    except (ValueError, OSError):
        report('REJECTED', reason='invalid authorization')
        return REJECT_EXIT

    if clock_ns() >= d:
        report('REJECTED', reason='admission timeout')
        return REJECT_EXIT
    # This invocation consumes its only frame; it cannot start a second app.
    before = clock_ns()
    if before >= d:
        report('REJECTED', reason='admission timeout')
        return REJECT_EXIT
    try:
        proc = spawn(command, stdin=subprocess.DEVNULL, close_fds=True)
    except OSError as error:
        report('SPAWN_FAILED', error_code=error.winerror if hasattr(error, 'winerror') else error.errno)
        return REJECT_EXIT
    after = clock_ns()
    report('CREATED', pid=proc.pid, before_ns=before, after_ns=after)
    return proc.wait()


def main():
    if len(sys.argv) < 6 or sys.argv[4] != '--':
        return REJECT_EXIT
    epoch, attempt, handle = sys.argv[1:4]
    try:
        fd = int(handle)
        if os.name == 'nt':
            import msvcrt
            fd = msvcrt.open_osfhandle(fd, os.O_WRONLY | os.O_BINARY)
        os.set_inheritable(fd, False)
    except (ValueError, OSError, OverflowError):
        return REJECT_EXIT
    with os.fdopen(fd, 'wb', buffering=0) as outgoing:
        return run_gate(sys.stdin.buffer, outgoing, epoch, attempt, sys.argv[5:])


if __name__ == '__main__':
    raise SystemExit(main())
