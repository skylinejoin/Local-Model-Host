"""Deterministic regressions for policy, supervisor, and the telemetry adapter."""
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from random import Random
from types import SimpleNamespace
from unittest.mock import Mock, patch

from policy import Limits, Snapshot, Task, pressure
from resource_stress import Clock as StressClock, Trace, make_episode, measure, new_stats
from run import supervise
from telemetry import Sensors
from test_policy import Clock, GOOD, Job, Sensor
from windows_job import CleanupError, WindowsJob


class ResourcePolicyTests(unittest.TestCase):
    def test_exact_policy_boundaries(self):
        limits = Limits()
        task = Task("gpu", ["unused"], 2048)
        for starting, cpu, gpu, memory, vram in (
            (True, 60, 45, 6144, 5120),
            (False, 85, 85, 4096, 3072),
        ):
            safe = Snapshot(cpu - 1, memory, memory, gpu - 1, vram)
            self.assertIsNone(pressure(safe, limits, task, starting=starting))
            for field, value, reason in (
                ("cpu_pct", cpu, "CPU pressure"),
                ("gpu_pct", gpu, "GPU pressure"),
                ("ram_free_mib", memory - 1, "RAM reserve"),
                ("commit_free_mib", memory - 1, "commit reserve"),
                ("vram_free_mib", vram - 1, "VRAM reserve"),
            ):
                with self.subTest(starting=starting, field=field):
                    sample = replace(safe, **{field: value})
                    self.assertEqual(pressure(sample, limits, task, starting=starting), reason)

    def test_anomalous_telemetry(self):
        limits = Limits()
        task = Task("gpu", ["unused"], 2048)
        for starting in (True, False):
            for field, values, reason in (
                ("cpu_pct", (None, True, -1, 101, float("inf")), "invalid host telemetry"),
                ("ram_free_mib", ("8000", float("nan")), "invalid host telemetry"),
                ("commit_free_mib", (-1, float("inf")), "invalid host telemetry"),
                ("gpu_pct", (True, 101, float("nan")), "GPU telemetry unavailable"),
                ("vram_free_mib", (None, -1, float("inf")), "GPU telemetry unavailable"),
            ):
                for value in values:
                    with self.subTest(starting=starting, field=field, value=value):
                        sample = replace(GOOD, **{field: value})
                        self.assertEqual(pressure(sample, limits, task, starting=starting), reason)

    def test_cpu_only_with_optional_gpu_fields(self):
        task = Task("cpu", ["unused"])
        limits = Limits()
        for starting in (True, False):
            self.assertIsNone(pressure(Snapshot(20, 10000, 10000), limits, task, starting=starting))
            self.assertEqual(
                pressure(replace(GOOD, gpu_pct=None), limits, task, starting=starting),
                "GPU telemetry unavailable",
            )
            self.assertEqual(
                pressure(replace(GOOD, gpu_pct=90), limits, task, starting=starting),
                "GPU pressure",
            )


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.limits = Limits(stable_samples=2)
        self.task = Task("gpu", ["unused"], 2048)

    def test_threshold_oscillation_before_and_after_start(self):
        clock = Clock()
        boundary = replace(GOOD, cpu_pct=60, gpu_pct=45)
        stop = replace(GOOD, gpu_pct=85)
        for index in range(10):
            task = Task(f"task-{index}", ["unused"], 2048 * (index % 2))
            cycle_start = clock()
            job = Job()
            samples = Sensor(GOOD, boundary, GOOD, GOOD, GOOD, GOOD, boundary, GOOD, stop)
            result = supervise(task, self.limits, samples, lambda _: job, sleep=clock.sleep, clock=clock)
            self.assertEqual(result, {"status": "interrupted_unknown", "reason": "GPU pressure"})
            self.assertEqual((job.starts, job.closes, clock() - cycle_start), (1, 1, 6))

    def test_runtime_burst_closes_once(self):
        for field, value, reason in (
            ("cpu_pct", 98, "CPU pressure"),
            ("ram_free_mib", 1024, "RAM reserve"),
            ("commit_free_mib", 1024, "commit reserve"),
            ("gpu_pct", 98, "GPU pressure"),
            ("vram_free_mib", 512, "VRAM reserve"),
        ):
            with self.subTest(field=field):
                clock = Clock()
                job = Job()
                sensor = Sensor(GOOD, GOOD, GOOD, GOOD, replace(GOOD, **{field: value}))
                result = supervise(self.task, self.limits, sensor, lambda _: job, sleep=clock.sleep, clock=clock)
                self.assertEqual(result, {"status": "interrupted_unknown", "reason": reason})
                self.assertEqual((job.starts, job.closes, clock()), (1, 1, 2))

    def test_nonzero_exit_and_poll_error_close_once(self):
        for exit_code in (7, -9):
            with self.subTest(exit_code=exit_code):
                clock = Clock()
                job = Job(exit_code)
                result = supervise(self.task, self.limits, Sensor(GOOD), lambda _: job, sleep=clock.sleep, clock=clock)
                self.assertEqual(result, {"status": "failed", "exit_code": exit_code})
                self.assertEqual((job.starts, job.closes), (1, 1))

        job = Job()
        job.poll = Mock(side_effect=RuntimeError("poll failed"))
        clock = Clock()
        with self.assertRaisesRegex(RuntimeError, "poll failed"):
            supervise(self.task, self.limits, Sensor(GOOD), lambda _: job, sleep=clock.sleep, clock=clock)
        self.assertEqual((job.starts, job.closes), (1, 1))

    def test_zero_admission_budget_does_not_sample(self):
        clock = Clock()
        sensor = Mock()
        backend = Mock()
        result = supervise(self.task, self.limits, sensor, backend, wait_seconds=0, clock=clock)
        self.assertEqual(result, {"status": "not_started", "reason": "admission timeout"})
        sensor.sample.assert_not_called()
        backend.assert_not_called()

    def test_gate_propagates_child_failure(self):
        from io import BytesIO
        from gate_worker import run_gate, write_frame
        inp, out = BytesIO(), BytesIO()
        write_frame(inp, dict(v=1, epoch='e', attempt='a', deadline_ns=10))
        inp.seek(0)
        child = Mock(pid=22)
        child.wait.return_value = 7
        code = run_gate(inp, out, 'e', 'a', ['app'], clock_ns=lambda: 1, spawn=Mock(return_value=child))
        self.assertEqual(code, 7)


class AdmissionDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.sensor = Mock()
        self.job = Mock(wraps=Job(0))
        self.backend = Mock(return_value=self.job)
        self.task = Task("gpu", ["unused"], 2048)
        self.limits = Limits(stable_samples=2)

    def run_supervisor(self):
        return supervise(
            self.task, self.limits, self.sensor, self.backend,
            sleep=self.clock.sleep, clock=self.clock, wait_seconds=5,
        )

    def timed_sample(self, delay, sample=GOOD):
        def deliver():
            self.clock.sleep(delay)
            if isinstance(sample, Exception):
                raise sample
            return sample
        return deliver

    def assert_timeout(self, result, **details):
        self.assertEqual(result, {"status": "not_started", "reason": "admission timeout", **details})

    def test_ready_sample_delivered_after_deadline(self):
        samples = iter((self.timed_sample(0), self.timed_sample(5)))
        self.sensor.sample.side_effect = lambda: next(samples)()
        self.assert_timeout(self.run_supervisor())
        self.assertEqual(self.sensor.sample.call_count, 2)
        self.backend.assert_not_called()
        self.job.start.assert_not_called()

    def test_sample_failure_at_deadline(self):
        self.sensor.sample.side_effect = self.timed_sample(5, TimeoutError("sample lost"))
        self.assert_timeout(self.run_supervisor(), last_blocker="telemetry lost")
        self.backend.assert_not_called()

    def test_sleep_ends_at_deadline_after_healthy_sample(self):
        self.sensor.sample.side_effect = self.timed_sample(4)
        self.assert_timeout(self.run_supervisor())
        self.assertEqual(self.clock(), 5)
        self.sensor.sample.assert_called_once_with()
        self.backend.assert_not_called()

    def test_admission_sleep_is_capped_by_remaining_budget(self):
        self.sensor.sample.side_effect = self.timed_sample(4.75)
        sleep = Mock(wraps=self.clock.sleep)
        result = supervise(
            self.task, self.limits, self.sensor, self.backend,
            sleep=sleep, clock=self.clock, wait_seconds=5,
        )
        self.assert_timeout(result)
        sleep.assert_called_once_with(0.25)
        self.sensor.sample.assert_called_once_with()
        self.backend.assert_not_called()

    def test_job_creation_exhausts_deadline(self):
        self.sensor.sample.return_value = GOOD

        def create_job(_):
            self.clock.sleep(4)
            return self.job

        self.backend.side_effect = create_job
        self.assert_timeout(self.run_supervisor())
        self.assertEqual(self.sensor.sample.call_count, 2)
        self.job.start.assert_not_called()
        self.job.close.assert_called_once_with()

    def test_preflight_sample_exhausts_deadline(self):
        samples = iter((self.timed_sample(0), self.timed_sample(0), self.timed_sample(4)))
        self.sensor.sample.side_effect = lambda: next(samples)()
        self.assert_timeout(self.run_supervisor())
        self.assertEqual(self.sensor.sample.call_count, 3)
        self.job.start.assert_not_called()
        self.job.close.assert_called_once_with()

    def run_mock_windows_job(self, spawn_delay, assignment_delay, *, allow):
        self.sensor.sample.return_value = GOOD
        job = WindowsJob.__new__(WindowsJob)
        job.handle = 11
        job.proc = None
        job.k = Mock()
        job.k.OpenProcess.return_value = 12
        from io import BytesIO
        job.epoch = 'test'
        job.assigned = job.start_used = False
        job.startup = None
        self.backend.return_value = job
        proc = Mock(pid=99)
        proc.stdin.closed = False
        proc.poll.return_value = 0

        def spawn(*args):
            self.clock.sleep(spawn_delay)
            job.proc = proc
            return BytesIO()

        def assign(*args):
            self.clock.sleep(assignment_delay)
            return True

        job.k.AssignProcessToJobObject.side_effect = assign
        proc.stdin.close.side_effect = lambda: setattr(proc.stdin, "closed", True)
        with patch.object(job, '_launch_gate', side_effect=spawn), patch(
            "windows_job.Startup", return_value=None,
        ) as tx:
            tx.return_value = Mock()
            tx.return_value.sent.return_value = 'SENT'
            tx.return_value.result.return_value = {'status':'CREATED'}
            tx.return_value.threads = [Mock(), Mock()]
            for thread in tx.return_value.threads:
                thread.is_alive.return_value = False
            result = self.run_supervisor()
        job.k.AssignProcessToJobObject.assert_called_once_with(11, 12)
        if allow:
            self.assertEqual(result, {"status": "completed", "exit_code": 0, "launch_status":"CREATED"})
            self.assertEqual(tx.call_args.args[2], 5_000_000_000)
        else:
            self.assert_timeout(result)
            tx.assert_not_called()
            proc.poll.assert_not_called()
        self.assertEqual([call.args for call in job.k.CloseHandle.call_args_list], [(12,), (11,)])
        proc.stdin.close.assert_called_once_with()
        proc.wait.assert_called_once_with(timeout=10)
        proc.kill.assert_not_called()

    def test_windows_gate_spawn_exhausts_deadline(self):
        self.run_mock_windows_job(4.25, 0, allow=False)

    def test_windows_job_assignment_reaches_deadline_exactly(self):
        self.run_mock_windows_job(1, 3, allow=False)

    def test_windows_gate_releases_just_before_deadline(self):
        self.run_mock_windows_job(1, 2.999, allow=True)


class ReleaseTimingTests(unittest.TestCase):
    def run_episode(self, *, scheduling=0, write=0, receive=0, preparation=0, run_seconds=300):
        episode, field = make_episode(Random(1), "healthy", 0)
        episode.scheduling_delay = scheduling
        episode.go_write_delay = write
        episode.gate_receive_delay = receive
        episode.runtime = round(run_seconds * 1000)
        clock = StressClock()
        trace = Trace(episode, "healthy", clock)
        start = trace.start

        def prepare_gate(command, env, *, before_release):
            clock.ms += preparation
            start(command, env, before_release=before_release)

        trace.start = prepare_gate
        result = supervise(
            episode.task, Limits(), trace, trace.backend, sleep=clock.sleep, clock=clock,
            wait_seconds=episode.wait / 1000, run_seconds=episode.runtime / 1000,
        )
        stats = new_stats()
        measure(stats, episode, field, trace, result)
        return episode.wait, trace, result, stats

    def test_post_authorization_delays_cross_deadline_separately(self):
        for delays, expected in (
            ({"scheduling": 2}, (-1, 1, 1)),
            ({"write": 2}, (-1, 1, 1)),
            ({"receive": 2}, (-1, -1, 1)),
            ({"write": 1}, (-1, 0, 0)),
            ({}, (-1, -1, -1)),
        ):
            with self.subTest(delays=delays):
                deadline, trace, result, stats = self.run_episode(**delays)
                self.assertEqual(result["status"], "completed")
                self.assertEqual(trace.authorization_checked_at, trace.authorized_at)
                self.assertEqual(trace.go_write_started_at, trace.authorized_at + delays.get("scheduling", 0))
                self.assertEqual(
                    (trace.authorized_at - deadline, trace.go_written_at - deadline,
                     trace.gate_received_at - deadline), expected,
                )
                for event, offset in zip(("authorization", "go_write", "gate_receive"), expected):
                    self.assertEqual(stats["counts"][f"{event}_at_or_after_deadline"], int(offset >= 0))
                    self.assertEqual(dict(stats[f"{event}_overrun_ms"]), {offset: 1} if offset >= 0 else {})

    def test_final_authorization_check_at_or_after_deadline_is_denied(self):
        for preparation in (1, 2):
            with self.subTest(preparation=preparation):
                deadline, trace, result, stats = self.run_episode(preparation=preparation)
                self.assertEqual(result, {"status": "not_started", "reason": "admission timeout"})
                self.assertEqual(trace.authorization_checked_at, deadline + preparation - 1)
                self.assertIsNone(trace.authorized_at)
                self.assertIsNone(trace.go_write_started_at)
                self.assertIsNone(trace.go_written_at)
                self.assertIsNone(trace.gate_received_at)
                self.assertEqual(stats["counts"]["authorization_check_at_or_after_deadline"], 1)
                self.assertEqual(stats["counts"]["authorization_at_or_after_deadline"], 0)
                self.assertEqual((trace.starts, trace.closes), (0, 1))

    def test_runtime_expires_before_delayed_gate_receipt(self):
        _, trace, result, stats = self.run_episode(receive=2000, run_seconds=1)
        self.assertEqual(result, {"status": "interrupted_unknown", "reason": "runtime limit"})
        sample_start, sample_end = trace.samples[-1]
        self.assertEqual(sample_start, trace.go_written_at)
        sample_cost = sample_end - sample_start
        # The next runtime check follows the sample and the existing one-second poll sleep.
        self.assertEqual(trace.closed, trace.go_written_at + sample_cost + 1000)
        self.assertLess(trace.closed, trace.gate_receive_due)
        self.assertIsNone(trace.gate_received_at)
        self.assertEqual(stats["runtime_overrun_ms"], {sample_cost: 1})
        self.assertEqual(stats["counts"]["gate_receive_at_or_after_deadline"], 0)


class WindowsJobCleanupTests(unittest.TestCase):
    def setUp(self):
        self.job = WindowsJob.__new__(WindowsJob)
        self.job.handle = 11
        self.job.k = Mock()
        self.proc = self.job.proc = Mock()
        self.proc.stdin.closed = False
        self.proc.stdin.close.side_effect = lambda: setattr(self.proc.stdin, "closed", True)
        self.native_error = OSError("CloseHandle failed")
        win_error = patch("windows_job.C.WinError", return_value=self.native_error, create=True)
        last_error = patch("windows_job.C.get_last_error", return_value=6, create=True)
        self.win_error = win_error.start()
        self.addCleanup(win_error.stop)
        last_error.start()
        self.addCleanup(last_error.stop)

    def test_failed_close_terminates_job_and_retries_only_retained_handle(self):
        self.job.k.CloseHandle.side_effect = (False, True)
        with self.assertRaises(OSError) as caught:
            self.job.close()
        self.assertIs(caught.exception, self.native_error)
        self.win_error.assert_called_once_with(6)
        self.job.k.TerminateJobObject.assert_called_once_with(11, 1)
        self.assertEqual(self.job.handle, 11)
        self.assertIsNone(self.job.proc)

        self.job.close()
        self.job.close()
        self.assertIsNone(self.job.handle)
        self.assertEqual([call.args for call in self.job.k.CloseHandle.call_args_list], [(11,), (11,)])
        self.proc.stdin.close.assert_called_once_with()
        self.proc.wait.assert_called_once_with(timeout=10)

    def test_failed_close_and_failed_termination_preserve_both_errors(self):
        self.job.k.CloseHandle.return_value = False
        self.job.k.TerminateJobObject.return_value = False
        self.win_error.side_effect = (self.native_error, OSError("TerminateJobObject failed"))
        with self.assertRaisesRegex(RuntimeError, "CloseHandle failed\nTerminateJobObject failed") as caught:
            self.job.close()
        self.assertIs(caught.exception.__cause__, self.native_error)
        self.assertEqual(self.job.handle, 11)
        self.proc.wait.assert_called_once_with(timeout=10)

    def test_wait_timeout_kills_gate_and_reaps_it(self):
        self.proc.wait.side_effect = (subprocess.TimeoutExpired("gate", 10), 1)
        self.job.close()
        self.job.close()
        self.assertIsNone(self.job.proc)
        self.proc.kill.assert_called_once_with()
        self.assertEqual([call.kwargs for call in self.proc.wait.call_args_list], [{"timeout": 10}] * 2)
        self.job.k.CloseHandle.assert_called_once_with(11)

    def test_repeated_wait_timeout_retains_process_for_retry(self):
        first = subprocess.TimeoutExpired("gate", 10)
        second = subprocess.TimeoutExpired("gate", 10)
        self.proc.wait.side_effect = (first, second, 1)
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            self.job.close()
        self.assertIs(caught.exception, second)
        self.assertIs(caught.exception.__context__, first)
        self.assertIs(self.job.proc, self.proc)
        self.assertIsNone(self.job.handle)

        self.job.close()
        self.job.close()
        self.assertIsNone(self.job.proc)
        self.proc.kill.assert_called_once_with()
        self.proc.stdin.close.assert_called_once_with()
        self.assertEqual(self.proc.wait.call_count, 3)
        self.job.k.CloseHandle.assert_called_once_with(11)

    def test_failed_stdin_close_retains_process_even_after_successful_wait(self):
        pipe_error = OSError("stdin close failed")
        self.proc.stdin.close.side_effect = pipe_error
        with self.assertRaises(OSError) as caught:
            self.job.close()
        self.assertIs(caught.exception, pipe_error)
        self.assertIs(self.job.proc, self.proc)
        self.assertIsNone(self.job.handle)
        self.proc.wait.assert_called_once_with(timeout=10)

        self.proc.stdin.close.side_effect = lambda: setattr(self.proc.stdin, "closed", True)
        self.job.close()
        self.assertIsNone(self.job.proc)
        self.job.k.CloseHandle.assert_called_once_with(11)

    def supervise_to_cleanup_failure(self):
        clock = Clock()
        with patch.object(self.job, "start", side_effect=lambda *args, before_release: before_release()):
            with self.assertRaises(CleanupError) as caught:
                supervise(
                    Task("cleanup", ["unused"]), Limits(stable_samples=1), Sensor(GOOD),
                    lambda _: self.job, clock=clock, sleep=clock.sleep,
                )
        return caught.exception

    def test_supervisor_completion_exposes_job_for_cleanup_retry(self):
        self.proc.poll.return_value = 0
        self.job.k.CloseHandle.side_effect = (False, True)
        self.job.k.TerminateJobObject.return_value = False
        terminate_error = OSError("TerminateJobObject failed")
        self.win_error.side_effect = (self.native_error, terminate_error)

        failure = self.supervise_to_cleanup_failure()
        self.proc.poll.assert_called_once_with()
        self.assertIs(failure.job, self.job)
        self.assertEqual(failure.job.handle, 11)
        self.assertTrue(failure.cleanup_pending)
        self.assertIsNone(failure.task_error)
        self.assertIn(str(self.native_error), str(failure.cleanup_error))
        self.assertIn(str(terminate_error), str(failure.cleanup_error))
        self.job.k.TerminateJobObject.assert_called_once_with(11, 1)

        self.assertTrue(failure.retry_cleanup())
        self.assertFalse(failure.cleanup_pending)
        self.assertIsNone(failure.job.handle)
        self.assertEqual(self.job.k.CloseHandle.call_count, 2)
        self.proc.wait.assert_called_once_with(timeout=10)

    def test_supervisor_preserves_task_error_and_bounds_failed_retry(self):
        task_error = RuntimeError("poll failed")
        self.proc.poll.side_effect = task_error
        self.job.k.CloseHandle.return_value = False

        failure = self.supervise_to_cleanup_failure()
        self.assertIs(failure.task_error, task_error)
        self.assertIs(failure.cleanup_error, self.native_error)
        self.assertIs(failure.job, self.job)
        self.assertFalse(failure.retry_cleanup())
        self.assertIs(failure.retry_error, self.native_error)
        self.assertTrue(failure.cleanup_pending)
        self.assertEqual(failure.job.handle, 11)
        with self.assertRaisesRegex(RuntimeError, "retry already attempted"):
            failure.retry_cleanup()
        self.assertEqual(self.job.k.CloseHandle.call_count, 2)
        self.proc.wait.assert_called_once_with(timeout=10)


class TelemetryAdapterTests(unittest.TestCase):
    def setUp(self):
        # Bypass Windows-only construction. The native call and NVIDIA output are synthetic.
        self.sensor = Sensors.__new__(Sensors)
        self.sensor.ps = SimpleNamespace(cpu_percent=lambda _: 25)
        self.sensor.k = SimpleNamespace(GlobalMemoryStatusEx=self.fill_memory)
        self.sensor.uuid = "GPU-test"
        self.sensor._configure(self.clock_ns)
        self.now = 0

    def clock_ns(self):
        self.now += 100_000_000
        return self.now

    @staticmethod
    def fill_memory(pointer):
        pointer._obj.avail_phys = 8192 * 1048576
        pointer._obj.avail_page = 12288 * 1048576
        return True

    def test_gpu_csv_and_memory_units(self):
        with patch("telemetry.subprocess.run", return_value=SimpleNamespace(stdout="GPU-test, 31, 8192\n")) as query:
            self.sensor.sample()  # CPU counter warmup is not evidence.
            s = self.sensor.sample()
            self.assertEqual((s.cpu_pct,s.ram_free_mib,s.commit_free_mib,s.gpu_pct,s.vram_free_mib),
                             (25,8192,12288,31,8192))
            self.assertEqual(s.evidence.readings['gpu_pct'].quality.value, 'UNKNOWN')
        self.assertEqual(query.call_args.args[0][1:3], ["-i", "GPU-test"])
        self.assertEqual(query.call_args.kwargs["timeout"], 1)
        self.assertTrue(query.call_args.kwargs["check"])

    def test_gpu_query_failures(self):
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("nvidia-smi", 1),
                      subprocess.CalledProcessError(1, "nvidia-smi")):
            with self.subTest(error=type(error).__name__):
                with patch("telemetry.subprocess.run", side_effect=error):
                    s = self.sensor.sample()
                    self.assertEqual(s.evidence.readings['gpu_pct'].quality.value, 'ERROR')

    def test_gpu_query_rejects_bad_rows(self):
        for output in ("", "GPU-other, 31, 8192\n", "GPU-test, 31\n",
                       "GPU-test, N/A, 8192\n", "GPU-test, 31, 8192\nGPU-test, 32, 8192\n"):
            with self.subTest(output=output):
                with patch("telemetry.subprocess.run", return_value=SimpleNamespace(stdout=output)):
                    s = self.sensor.sample()
                    self.assertEqual(s.evidence.readings['gpu_pct'].quality.value, 'ERROR')

    def test_native_memory_query_error_is_propagated(self):
        self.sensor.k.GlobalMemoryStatusEx = lambda _: False
        with patch("telemetry.subprocess.run", return_value=SimpleNamespace(stdout="GPU-test, 31, 8192\n")):
            s = self.sensor.sample()
        self.assertEqual(s.evidence.readings['ram_free_mib'].quality.value, 'ERROR')
        self.assertIsNone(s.ram_free_mib)

    def test_gpu_query_can_be_unconfigured(self):
        self.sensor.uuid = None
        self.sensor._configure(self.clock_ns)
        with patch("telemetry.subprocess.run") as query:
            self.sensor.sample()
            s = self.sensor.sample()
            self.assertEqual((s.cpu_pct,s.ram_free_mib,s.commit_free_mib), (25,8192,12288))
            self.assertNotIn('gpu_pct', s.evidence.required)
        query.assert_not_called()
