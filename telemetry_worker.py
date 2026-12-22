"""Private Worker entry point; all potentially blocking Sensors calls live here."""
import os
import sys
import time
from pathlib import Path

# -I excludes the script path. Import only our fixed sibling modules.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from telemetry_wire import MAX_FRAME, check, decode, encode, identity, sample_frame, integer


def serve(channel, session, generation, uuid, profile, factory, clock=time.monotonic_ns):
    sensors = factory(uuid, nvml_sample_clock=profile)
    try:
        channel.send_bytes(encode(dict(identity(session, generation, 0), kind='ready')))
        request = 0
        while True:
            frame = decode(channel.recv_bytes(MAX_FRAME))
            request += 1
            ident = identity(session, generation, request)
            if frame.get('kind') == 'close':
                check(frame, dict(ident, kind='close'), ())
                return
            check(frame, dict(ident, kind='sample'), ('deadline',))
            integer(frame['deadline'])
            begin = clock()
            if begin >= frame['deadline']:
                channel.send_bytes(encode(dict(ident, kind='expired')))
                continue
            snap = sensors.sample()
            end = clock()
            channel.send_bytes(encode(sample_frame(snap, ident, begin, end)))
    finally:
        sensors.close()


def main():
    if os.name != 'nt' or len(sys.argv) not in (6,7):
        raise SystemExit(2)
    from multiprocessing.connection import PipeConnection
    from telemetry import Sensors
    handle, session, generation, uuid, profile = sys.argv[1:6]
    if len(sys.argv) == 7:
        from telemetry_cupti import PROFILE as CUPTI_PROFILE, restrict_worker_dll_search
        if profile != CUPTI_PROFILE or not sys.flags.no_site or not sys.flags.isolated:
            raise SystemExit(2)
        restrict_worker_dll_search()
        # Explicit dependency directory, no .pth files or sitecustomize.
        site = Path(sys.argv[6]).resolve(strict=True)
        if not site.is_dir() or site.name.lower() != 'site-packages': raise SystemExit(2)
        sys.path.append(str(site))
    # Do not inherit the private endpoint into nvidia-smi or other descendants.
    os.set_handle_inheritable(int(handle), False)
    with PipeConnection(int(handle)) as channel:
        serve(channel, session, int(generation), uuid, profile or None, Sensors)


if __name__ == '__main__':
    main()
