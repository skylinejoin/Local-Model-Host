"""Dependency-free native regression for local telemetry Worker startup."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == 'nt', 'Windows native pipe required')
class NativePipeStartup(unittest.TestCase):
    def test_worker_ready_sample_and_clean_reap(self):
        script = """
import sys
import time
from pathlib import Path
from telemetry_native import NativeWorker
from telemetry_wire import decode, encode, identity
native = NativeWorker()
def read():
    end = time.monotonic() + 2
    while time.monotonic() < end:
        data = native.receive()
        if data is not None:
            return decode(data)
        time.sleep(.005)
    raise TimeoutError('Worker response')
try:
    fixture = Path('tools/windows_acceptance/r3_fixture.py').resolve()
    native.open('regression', 1, '', 'normal', script=fixture)
    assert read() == dict(identity('regression', 1, 0), kind='ready')
    native.send(encode(dict(identity('regression', 1, 1), kind='sample',
                            deadline=time.monotonic_ns()+2_000_000_000)))
    frame = read()
    assert frame['kind'] == 'sample' and frame['request'] == 1, frame
finally:
    native.reap(time.monotonic_ns() + 5_000_000_000)
assert native.job is None and native.pipe is None and native.connect_op is None
"""
        result = subprocess.run([sys.executable, '-B', '-c', script], cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
