"""Config-only regressions: no UAC, Job, telemetry, or workload is started."""
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from policy import Limits, Task
from run import main, validate_profile_limits
from telemetry_broker import IDLE_NS, MAX_REQUEST_NS
from telemetry_broker_native import BROKER_MAX_POLL_SECONDS, BROKER_PROFILE
from telemetry_cupti import PROFILE as CUPTI_PROFILE


class ConfigValidationTests(unittest.TestCase):
    def test_command_nul_is_rejected_while_constructing_task(self):
        for argv in (["python\0.exe"], ["python", "demo\0.py"]):
            with self.subTest(argv=argv), self.assertRaisesRegex(ValueError, "NUL"):
                Task("invalid", argv)
        task = Task("valid", ["python", "demo file.py", "你好"])
        self.assertEqual(task.command[-1], "你好")

    def test_broker_poll_bounds_leave_watchdog_margin(self):
        self.assertEqual(BROKER_MAX_POLL_SECONDS, 10)
        self.assertLess(BROKER_MAX_POLL_SECONDS * 1_000_000_000 + MAX_REQUEST_NS,
                        IDLE_NS)
        for value in (0.25, Limits().poll_seconds, BROKER_MAX_POLL_SECONDS):
            validate_profile_limits(BROKER_PROFILE, Limits(poll_seconds=value))
        for value in (10.00001, 30):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "poll_seconds"):
                validate_profile_limits(BROKER_PROFILE, Limits(poll_seconds=value))

    def test_non_broker_profiles_keep_existing_poll_behavior(self):
        for profile in (None, "verified-unix-us", CUPTI_PROFILE):
            validate_profile_limits(profile, Limits(poll_seconds=30))

    def invoke(self, *, profile=None, poll=1, argv=None, live=False):
        config = {
            "gpu_uuid": "GPU-00000000-0000-0000-0000-000000000000",
            "task": {"name": "config test", "command": argv or ["not-a-real-command"]},
            "limits": asdict(Limits(poll_seconds=poll)),
        }
        if profile:
            config["gpu_measurement_profile"] = profile
        stdout, stderr = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config), encoding="utf8")
            args = ["run.py", str(path)] + (["--execute-experimental"] if live else [])
            with (patch.object(sys, "argv", args), redirect_stdout(stdout), redirect_stderr(stderr),
                  patch("run.is_elevated_windows", side_effect=AssertionError("unexpected elevation query")),
                  patch("run.acquire_cleanup_marker", side_effect=AssertionError("unexpected marker")),
                  patch("run.supervise", side_effect=AssertionError("unexpected supervisor"))):
                try:
                    main()
                except SystemExit as exc:
                    code = exc.code
                else:
                    code = 0
        return code, stdout.getvalue(), stderr.getvalue()

    def test_invalid_broker_poll_refused_before_live_side_effects(self):
        for live in (False, True):
            with self.subTest(live=live):
                code, out, err = self.invoke(profile=BROKER_PROFILE, poll=30, live=live)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("poll_seconds must be <= 10", err)

    def test_nul_refused_before_live_side_effects(self):
        for live in (False, True):
            with self.subTest(live=live):
                code, out, err = self.invoke(argv=["python", "demo\0.py"], live=live)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("NUL", err)

    def test_broker_dry_run_accepts_upper_bound(self):
        code, out, err = self.invoke(profile=BROKER_PROFILE, poll=10)
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertFalse(result["command_executed"])
        self.assertEqual(result["limits"]["poll_seconds"], 10)
        self.assertEqual(result["gpu_measurement_profile"], BROKER_PROFILE)

    @unittest.skipIf(os.name == "nt", "non-Windows CLI only")
    def test_non_windows_live_refusal_has_accurate_message(self):
        code, out, err = self.invoke(live=True)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("Live enforcement is Windows-only", err)
        self.assertNotIn("has not been validated on Windows yet", err)


if __name__ == "__main__":
    unittest.main()
