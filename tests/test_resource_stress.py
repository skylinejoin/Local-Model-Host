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
