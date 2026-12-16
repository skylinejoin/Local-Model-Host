"""Deterministic regressions for policy, supervisor, and the telemetry adapter."""
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from policy import Limits, Snapshot, Task, pressure
from run import supervise
from telemetry import Sensors
from test_policy import Clock, GOOD, Job, Sensor
from windows_job import WindowsJob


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
        gate = Path(__file__).resolve().parents[1] / "gate_worker.py"
        completed = subprocess.run(
            [sys.executable, "-I", "-S", str(gate), sys.executable, "-c", "raise SystemExit(7)"],
            input=b"GO\n", capture_output=True, timeout=5,
        )
        self.assertEqual(completed.returncode, 7)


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
        self.backend.return_value = Mock(wraps=job)
        proc = Mock(pid=99)
        proc.stdin.closed = False
        proc.poll.return_value = 0

        def spawn(*args, **kwargs):
            self.clock.sleep(spawn_delay)
            return proc

        def assign(*args):
            self.clock.sleep(assignment_delay)
            return True

        def write(token):
            job.k.AssignProcessToJobObject.assert_called_once_with(11, 12)
            job.k.CloseHandle.assert_called_once_with(12)
            self.assertLess(self.clock(), 5)
            return len(token)

        job.k.AssignProcessToJobObject.side_effect = assign
        proc.stdin.write.side_effect = write
        proc.stdin.close.side_effect = lambda: setattr(proc.stdin, "closed", True)
        with patch("windows_job.subprocess.Popen", side_effect=spawn) as popen, patch(
            "windows_job.subprocess.BELOW_NORMAL_PRIORITY_CLASS", 0x4000, create=True,
        ):
            result = self.run_supervisor()
        self.assertEqual(popen.call_args.kwargs["bufsize"], 0)
        job.k.AssignProcessToJobObject.assert_called_once_with(11, 12)
        if allow:
            self.assertEqual(result, {"status": "completed", "exit_code": 0})
            proc.stdin.write.assert_called_once_with(b"GO\n")
        else:
            self.assert_timeout(result)
            proc.stdin.write.assert_not_called()
            proc.poll.assert_not_called()
        self.backend.return_value.close.assert_called_once_with()
        job.close()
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


class TelemetryAdapterTests(unittest.TestCase):
    def setUp(self):
        # Bypass Windows-only construction. The native call and NVIDIA output are synthetic.
        self.sensor = Sensors.__new__(Sensors)
        self.sensor.ps = SimpleNamespace(cpu_percent=lambda _: 25)
        self.sensor.k = SimpleNamespace(GlobalMemoryStatusEx=self.fill_memory)
        self.sensor.uuid = "GPU-test"

    @staticmethod
    def fill_memory(pointer):
        pointer._obj.avail_phys = 8192 * 1048576
        pointer._obj.avail_page = 12288 * 1048576
        return True

    def test_gpu_csv_and_memory_units(self):
        with patch("telemetry.subprocess.run", return_value=SimpleNamespace(stdout="GPU-test, 31, 8192\n")) as query:
            self.assertEqual(self.sensor.sample(), Snapshot(25, 8192, 12288, 31, 8192))
        self.assertEqual(query.call_args.args[0][1:3], ["-i", "GPU-test"])
        self.assertEqual(query.call_args.kwargs["timeout"], 1)
        self.assertTrue(query.call_args.kwargs["check"])

    def test_gpu_query_failures(self):
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("nvidia-smi", 1),
                      subprocess.CalledProcessError(1, "nvidia-smi")):
            with self.subTest(error=type(error).__name__):
                with patch("telemetry.subprocess.run", side_effect=error):
                    with self.assertRaisesRegex(RuntimeError, "configured GPU telemetry unavailable"):
                        self.sensor.sample()

    def test_gpu_query_rejects_bad_rows(self):
        for output in ("", "GPU-other, 31, 8192\n", "GPU-test, 31\n",
                       "GPU-test, N/A, 8192\n", "GPU-test, 31, 8192\nGPU-test, 32, 8192\n"):
            with self.subTest(output=output):
                with patch("telemetry.subprocess.run", return_value=SimpleNamespace(stdout=output)):
                    with self.assertRaisesRegex(RuntimeError, "configured GPU telemetry unavailable"):
                        self.sensor.sample()

    def test_native_memory_query_error_is_propagated(self):
        self.sensor.k.GlobalMemoryStatusEx = lambda _: False
        with patch("telemetry.C.get_last_error", return_value=123, create=True), patch(
            "telemetry.C.WinError", return_value=OSError("native memory query failed"), create=True,
        ) as error:
            with self.assertRaisesRegex(OSError, "native memory query failed"):
                self.sensor.sample()
        error.assert_called_once_with(123)

    def test_gpu_query_can_be_unconfigured(self):
        self.sensor.uuid = None
        with patch("telemetry.subprocess.run") as query:
            self.assertEqual(self.sensor.sample(), Snapshot(25, 8192, 12288))
        query.assert_not_called()
