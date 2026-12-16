import io
import os
import queue
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from gate_worker import read_frame, run_gate, write_frame
from policy import Limits, Snapshot, Task
from run import supervise
from windows_job import Accounting, CleanupError, Startup, WindowsJob


def frame(epoch='e', attempt='a', deadline=10):
    pipe = io.BytesIO()
    write_frame(pipe, dict(v=1, epoch=epoch, attempt=attempt, deadline_ns=deadline))
    return pipe.getvalue()


class DeadlineV1Tests(unittest.TestCase):
    def gate(self, values, data=None, *, spawn=None):
        child = Mock(pid=42)
        child.wait.return_value = 125
        spawn = spawn or Mock(return_value=child)
        out = io.BytesIO()
        code = run_gate(io.BytesIO(frame() if data is None else data), out, 'e', 'a',
                        ['app'], clock_ns=lambda: next(values), spawn=spawn)
        return read_frame(io.BytesIO(out.getvalue())), code, spawn

    def test_d_minus_one_and_app_125(self):
        reply, code, spawn = self.gate(iter((9, 9, 9)))
        self.assertEqual((reply['status'], code), ('CREATED', 125))
        spawn.assert_called_once()

    def test_exact_deadline_on_receipt(self):
        reply, _, spawn = self.gate(iter((10,)))
        self.assertEqual(reply['status'], 'REJECTED')
        spawn.assert_not_called()

    def test_d_plus_one_on_receipt(self):
        reply, _, spawn = self.gate(iter((11,)))
        self.assertEqual(reply['status'], 'REJECTED')
        spawn.assert_not_called()

    def test_deadline_rechecked_before_spawn(self):
        reply, _, spawn = self.gate(iter((9, 10)))
        self.assertEqual(reply['status'], 'REJECTED')
        spawn.assert_not_called()

    def test_truncated_frame(self):
        reply, _, spawn = self.gate(iter(()), frame()[:-1])
        self.assertEqual(reply['status'], 'REJECTED')
        spawn.assert_not_called()

    def test_old_or_wrong_authorization(self):
        for data in (frame(epoch='previous'), frame(attempt='wrong'), b'GO\n'):
            with self.subTest(data=data):
                reply, _, spawn = self.gate(iter(()), data)
                self.assertEqual(reply['status'], 'REJECTED')
                spawn.assert_not_called()

    def test_duplicate_go_does_not_spawn_twice(self):
        _, _, spawn = self.gate(iter((9, 9, 9)), frame()*2)
        spawn.assert_called_once()

    def test_partial_write_stops_when_deadline_crosses(self):
        pipe = Mock()
        pipe.write.return_value = 1
        clock = iter((9, 10))
        with self.assertRaises(TimeoutError):
            write_frame(pipe, {'v': 1}, lambda: next(clock) < 10)
        pipe.write.assert_called_once()

    def test_partial_write_completes_same_frame(self):
        out = io.BytesIO()

        class OneByte:
            def write(self, data):
                return out.write(data[:1])

        write_frame(OneByte(), {'v': 1})
        self.assertEqual(read_frame(io.BytesIO(out.getvalue())), {'v': 1})

    def test_spawn_failure_is_typed(self):
        # A Windows CreateProcess failure carries a native winerror. Populate it
        # explicitly so this synthetic exception matches the platform contract.
        error = FileNotFoundError(2, 'not found', None, 2)
        reply, _, _ = self.gate(iter((9, 9)), spawn=Mock(side_effect=error))
        self.assertEqual((reply['status'], reply['error_code']), ('SPAWN_FAILED', 2))

    def test_late_creation_return_is_unknown(self):
        reply, _, _ = self.gate(iter((9, 9, 10)))
        observer = Startup.__new__(Startup)
        observer.replies = queue.Queue()
        observer.replies.put(reply)
        observer.identity = dict(v=1, epoch='e', attempt='a')
        observer.deadline_ns = 10
        self.assertEqual(observer.result()['status'], 'START_UNKNOWN')

    def test_ack_loss_never_retries_start(self):
        class Backend:
            close = Mock()
            start = Mock(side_effect=lambda *args, before_release: before_release() and None)
            poll = Mock()
            def startup_result(self):
                return {'status':'START_UNKNOWN', 'reason':'missing ACK'}

        job = Backend()
        sensor = Mock()
        sensor.sample.return_value = Snapshot(10, 20000, 20000, 10, 20000)
        result = supervise(Task('task', ['app']), Limits(stable_samples=1), sensor, lambda _:job)
        self.assertEqual(result['launch_status'], 'START_UNKNOWN')
        self.assertEqual(result['status'], 'interrupted_unknown')
        job.start.assert_called_once()
        job.close.assert_called_once()
        job.poll.assert_not_called()

    def test_failed_tree_confirmation_retains_handle(self):
        job = WindowsJob.__new__(WindowsJob)
        job.handle, job.proc, job.assigned = 10, None, True
        job.k = Mock()
        job._reap_assigned = Mock(side_effect=TimeoutError('active tree'))
        with self.assertRaises(TimeoutError):
            job.close()
        self.assertEqual(job.handle, 10)
        job.k.CloseHandle.assert_not_called()

    @unittest.skipIf(os.name == 'nt', 'POSIX pass_fds test; Windows IPC needs separate validation')
    def test_real_portable_gate_control_pipe_and_stdout(self):
        r, w = os.pipe()
        gate = Path(__file__).resolve().parents[1] / 'gate_worker.py'
        try:
            proc = subprocess.Popen(
                [sys.executable,'-I','-S',str(gate),'e','a',str(w),'--',
                 sys.executable,'-c','print("child-output"); raise SystemExit(125)'],
                pass_fds=(w,),stdin=subprocess.PIPE,stdout=subprocess.PIPE)
            os.close(w)
            w = None
            stdout, _ = proc.communicate(frame(deadline=time.monotonic_ns() + 3_000_000_000), timeout=5)
            with os.fdopen(r, 'rb') as inp:
                r = None
                self.assertEqual(read_frame(inp)['status'], 'CREATED')
            self.assertIn(b'child-output', stdout)
            self.assertEqual(proc.returncode, 125)
        finally:
            for fd in (r,w):
                if fd is not None:
                    os.close(fd)

    def test_restart_marker_rejects_new_attempt_until_cleared(self):
        from tempfile import TemporaryDirectory
        from run import acquire_cleanup_marker

        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            marker = acquire_cleanup_marker(directory)
            with self.assertRaisesRegex(RuntimeError, 'cleanup is unconfirmed'):
                acquire_cleanup_marker(directory)
            marker.unlink()
            self.assertTrue(acquire_cleanup_marker(directory).is_file())

    def test_delayed_go_writer_does_not_send(self):
        tx = Startup.__new__(Startup)
        tx.deadline_ns, tx.clock_ns = 10, lambda: 10
        stream = Mock()
        tx.proc = Mock(stdin=io.BytesIO())
        from contextlib import nullcontext
        tx.proc.stdin = nullcontext(stream)
        tx.writes = queue.Queue()
        tx._write()
        stream.write.assert_not_called()
        self.assertEqual(tx.writes.get_nowait(), 'REJECTED')
