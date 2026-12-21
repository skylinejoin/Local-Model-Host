"""No driver access: test-only synthetic Worker, with bounded outside kill."""
import sys
from pathlib import Path
import time
import os

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from telemetry_wire import identity, encode, decode, sample_frame, MAX_FRAME
from policy import HOST_FIELDS, GPU_FIELDS, Evidence, Snapshot, Reading, Quality


def pause():
    # The Job owner must reclaim these fixtures; self-expiry is a safety net.
    time.sleep(25)


def main():
    from multiprocessing.connection import PipeConnection
    raw, session, generation, gpu, mode = sys.argv[1:]
    raw, generation = int(raw), int(generation)
    os.set_handle_inheritable(raw, False)
    with PipeConnection(raw) as pipe:
        if mode == 'init':
            pause()
        pipe.send_bytes(encode(dict(identity(session, generation, 0), kind='ready')))
        if mode == 'crash-owner':
            import subprocess
            subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(25)'],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True)
            pause()
            return
        if mode == 'no-read':
            pause()
            return
        while True:
            request = decode(pipe.recv_bytes(MAX_FRAME))
            n = request['request']
            ident = identity(session, generation, n)
            if request['kind'] == 'close':
                if mode == 'shutdown':
                    pause()
                return
            if n >= 3:
                if mode == 'query':
                    # Also prove a descendant is contained by the Worker Job.
                    import subprocess
                    subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(25)'],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, close_fds=True)
                    pause()
                elif mode == 'crash':
                    os._exit(17)
                elif mode == 'half':
                    pipe.send_bytes(b'{"v":')
                    pause()
                elif mode == 'oversize':
                    pipe.send_bytes(b'x'*(MAX_FRAME+1))
                    pause()
                elif mode == 'old':
                    pipe.send_bytes(encode(dict(identity(session, generation-1, n), kind='expired')))
                    pause()
                elif mode == 'late':
                    time.sleep(.8)
            now = time.monotonic_ns()
            required = HOST_FIELDS + (GPU_FIELDS if gpu else ())
            values = (10, 20000, 20000, 10, 20000)
            readings = {name: Reading(value, now, now, 0, n, now+250_000_000,
                                      Quality.FRESH, source='r3-fixture')
                        for name, value in zip(required, values)}
            snap = Snapshot(*values, evidence=Evidence(readings, required))
            pipe.send_bytes(encode(sample_frame(snap, ident, now, time.monotonic_ns())))


if __name__ == '__main__':
    main()
