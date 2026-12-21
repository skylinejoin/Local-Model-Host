"""R2 deterministic deadline tests; no workload or Win32 calls."""
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from policy import Limits, Task, pressure
from run import supervise
from windows_job import CleanupError
from test_policy import GOOD
from test_phase2_telemetry import evidence, REQUIRED

NS = 1_000_000_000
CREATED = {'status': 'CREATED', 'pid': 42}


class NanoClock:
    def __init__(self, start=2**60):
        self.now = start
        self.sleeps = []
        self.oversleep = 0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        ns = round(seconds * NS)
        self.sleeps.append((self.now, ns))
        self.now += ns + self.oversleep


class Job:
    def __init__(self, clock, *, preparation=0, handoff=0, early=None):
        self.clock = clock
        self.preparation = preparation
        self.handoff = handoff
        self.early = early
        self.starts = 0
        self.t0 = None
        self.go_deadline = None
        self.poll = Mock(return_value=0)
        self.close = Mock()

    def start(self, command, env, *, before_release):
        self.starts += 1
        self.clock.now += self.preparation
        self.go_deadline = before_release()
        self.t0 = self.clock.now
        self.clock.now += self.handoff
        return self.early


class AsyncJob(Job):
    def __init__(self, *args, ack_delay=0, reply=CREATED, **kwargs):
        super().__init__(*args, **kwargs)
        self.ack_delay = ack_delay
        self.reply = reply
        self.acks = 0

    def startup_result(self):
        self.acks += 1
        self.clock.now += self.ack_delay
        return self.reply


class R2RuntimeDeadline(unittest.TestCase):
    def fixture(self, kind=Job, **kwargs):
        self.clock = NanoClock()
        self.job = kind(self.clock, **kwargs)
        self.sensor = Mock()
        self.sensor.sample.return_value = GOOD
        self.backend = Mock(return_value=self.job)

    def execute(self, budget=1, **kwargs):
        return supervise(Task('test', ['unused']), Limits(stable_samples=1),
                         self.sensor, self.backend, clock_ns=self.clock,
                         sleep=self.clock.sleep, run_seconds=budget, **kwargs)

    def delay(self, ns, value):
        def action():
            self.clock.now += ns
            if isinstance(value, Exception):
                raise value
            return value
        return action

    def assert_runtime(self, result, **kwargs):
        self.assertEqual(result, {'status': 'interrupted_unknown',
                                  'reason': 'runtime limit', **kwargs})
        self.assertEqual(self.job.starts, 1)
        self.job.close.assert_called_once()

    def test_poll_at_d_minus_one_d_and_d_plus_one_even_at_large_ns(self):
        for tick in (-1, 0, 1):
            for code in (0, 125, None):
                with self.subTest(tick=tick, code=code):
                    self.fixture()
                    self.job.poll.side_effect = self.delay(NS + tick, code)
                    result = self.execute()
                    if tick == -1 and code is not None:
                        self.assertEqual(result, {'status': 'completed' if code == 0 else 'failed',
                                                  'exit_code': code})
                    else:
                        self.assert_runtime(result)
                    if tick >= 0:
                        self.assertEqual(self.sensor.sample.call_count, 2)
                        self.assertFalse(self.clock.sleeps)
                    elif code is None:
                        self.assertEqual(self.clock.sleeps, [(self.job.t0 + NS - 1, 1)])

    def test_ack_observation_at_boundary(self):
        for tick in (-1, 0, 1):
            with self.subTest(tick=tick):
                self.fixture(AsyncJob, ack_delay=NS + tick)
                result = self.execute()
                if tick == -1:
                    self.assertEqual(result, {'status': 'completed', 'exit_code': 0,
                                              'launch_status': 'CREATED'})
                else:
                    self.assertEqual(result['launch_status'], 'START_UNKNOWN')
                    self.assertEqual(result['reason'], 'runtime limit during startup')
                    self.job.poll.assert_not_called()
                self.job.close.assert_called_once()
                self.assertEqual(self.job.acks, 1)

    def test_late_start_return_does_not_consult_ack_or_poll(self):
        for tick in (0, 1):
            self.fixture(AsyncJob, handoff=NS + tick)
            result = self.execute()
            self.assertEqual(result['launch_status'], 'START_UNKNOWN')
            self.assertEqual(self.job.acks, 0)
            self.job.poll.assert_not_called()
            self.job.close.assert_called_once()

    def test_early_created_return_late_is_unknown(self):
        self.fixture(Job, handoff=NS, early=CREATED)
        self.assertEqual(self.execute()['launch_status'], 'START_UNKNOWN')
        self.job.poll.assert_not_called()

    def test_go_handoff_and_ack_consume_budget_but_preparation_does_not(self):
        self.fixture(AsyncJob, preparation=5*NS, handoff=400_000_000,
                     ack_delay=500_000_000)
        self.job.poll.return_value = None
        initial = self.clock.now
        result = self.execute()
        self.assert_runtime(result, launch_status='CREATED')
        self.assertEqual(self.job.t0, initial + 5*NS)
        self.assertEqual(self.job.go_deadline, self.job.t0 + NS)
        self.assertEqual(self.clock.sleeps, [(self.job.t0 + 900_000_000, 100_000_000)])

    def test_go_deadline_minimum_of_admission_evidence_runtime(self):
        for wait, run, expiry, expected in ((2, 3, 4, 2), (4, 3, 2, 2), (4, 1, 3, 1)):
            with self.subTest(wait=wait, run=run, expiry=expiry):
                self.fixture()
                self.clock.now = 10
                self.sensor.required = REQUIRED
                self.sensor.sample.side_effect = [evidence(1, expires=expiry*NS+10),
                                                  evidence(2, expires=expiry*NS+10)]
                self.assertEqual(self.execute(run, wait_seconds=wait)['status'], 'completed')
                self.assertEqual(self.job.go_deadline, self.job.t0 + expected*NS)

    def test_sample_crossing_d_skips_pressure_and_sleep(self):
        for tick in (-1, 0, 1):
            for sample in (GOOD, replace(GOOD, cpu_pct=99), OSError('lost')):
                with self.subTest(tick=tick, sample=sample):
                    self.fixture()
                    self.job.poll.return_value = None
                    calls = iter((GOOD, GOOD))
                    self.sensor.sample.side_effect = lambda: next(calls, None) or self.delay(NS+tick, sample)()
                    with patch('run.pressure', wraps=pressure) as check:
                        result = self.execute()
                    runtime_checks = [c for c in check.call_args_list if not c.kwargs['starting']]
                    if tick >= 0:
                        self.assert_runtime(result)
                        self.assertFalse(runtime_checks)
                        self.assertFalse(self.clock.sleeps)
                    elif isinstance(sample, Exception):
                        self.assertEqual(result['reason'], 'telemetry lost')
                        self.assertFalse(runtime_checks)
                    elif sample.cpu_pct == 99:
                        self.assertEqual(result['reason'], 'CPU pressure')
                        self.assertEqual(len(runtime_checks), 1)
                    else:
                        self.assert_runtime(result)
                        self.assertEqual(len(runtime_checks), 1)
                        self.assertEqual(self.clock.sleeps[-1][1], 1)
                    self.assertEqual(self.sensor.sample.call_count, 3)

    def test_pressure_processing_crosses_deadline(self):
        self.fixture()
        self.job.poll.return_value = None

        def slow_pressure(*args, **kwargs):
            if not kwargs['starting']:
                self.clock.now += NS
            return pressure(*args, **kwargs)

        with patch('run.pressure', side_effect=slow_pressure):
            self.assert_runtime(self.execute())
        self.assertFalse(self.clock.sleeps)

    def test_poll_sleep_short_equal_and_long_relative_to_remaining(self):
        for budget in (.25, 1, 2.25):
            with self.subTest(budget=budget):
                self.fixture()
                self.job.poll.return_value = None
                self.assert_runtime(self.execute(budget))
                for start, duration in self.clock.sleeps:
                    self.assertLessEqual(duration, min(NS, self.job.t0 + round(budget*NS) - start))
                    self.assertGreater(duration, 0)
                self.assertEqual(self.clock.now, self.job.t0 + round(budget*NS))

    def test_ack_sleep_is_clipped_and_oversleep_does_not_repoll(self):
        self.fixture(AsyncJob, reply=None, handoff=995_000_000)
        self.clock.oversleep = 600_000_000
        result = self.execute()
        self.assertEqual(result['launch_status'], 'START_UNKNOWN')
        self.assertEqual(self.clock.sleeps, [(self.job.t0 + 995_000_000, 5_000_000)])
        self.assertEqual(self.job.acks, 1)
        self.job.poll.assert_not_called()

    def test_poll_oversleep_or_forward_jump_no_extra_poll_or_sample(self):
        self.fixture()
        self.job.poll.return_value = None
        self.clock.oversleep = 10*NS
        self.assert_runtime(self.execute(.25))
        self.assertEqual(self.clock.sleeps, [(self.job.t0, 250_000_000)])
        self.job.poll.assert_called_once()
        self.assertEqual(self.sensor.sample.call_count, 3)

    def test_zero_and_invalid_budgets_do_not_open_job(self):
        for value in (0, 1e-12, -1, float('nan'), float('inf'), -float('inf')):
            with self.subTest(value=value):
                self.fixture()
                if 0 <= value < 1e-9:
                    self.assertEqual(self.execute(value),
                                     {'status': 'not_started', 'reason': 'runtime limit'})
                else:
                    with self.assertRaises(ValueError):
                        self.execute(value)
                self.backend.assert_not_called()
                self.sensor.sample.assert_not_called()
        for value in (-1, float('nan'), float('inf')):
            self.fixture()
            with self.assertRaises(ValueError):
                self.execute(wait_seconds=value)
            self.backend.assert_not_called()

    def test_backend_without_authorization_is_contract_error(self):
        for reply in (None, CREATED):
            self.fixture()
            self.job.start = Mock(return_value=reply)
            with self.assertRaisesRegex(RuntimeError, 'without authorization'):
                self.execute()
            self.job.close.assert_called_once()
            self.job.poll.assert_not_called()

    def test_duplicate_authorization_never_resets_budget(self):
        self.fixture()
        def start(*args, before_release):
            before_release()
            self.clock.now += NS
            before_release()
        self.job.start = start
        with self.assertRaisesRegex(RuntimeError, 'one-shot'):
            self.execute()
        self.job.close.assert_called_once()
        self.job.poll.assert_not_called()

    def test_go_received_at_runtime_deadline_is_rejected_by_existing_gate(self):
        from io import BytesIO
        from gate_worker import run_gate, read_frame, write_frame

        self.fixture()
        spawn = Mock()

        def start(*args, before_release):
            deadline = before_release()
            self.clock.now = deadline
            inp, out = BytesIO(), BytesIO()
            write_frame(inp, dict(v=1, epoch='e', attempt='a', deadline_ns=deadline))
            inp.seek(0)
            run_gate(inp, out, 'e', 'a', ['unused'], clock_ns=self.clock, spawn=spawn)
            out.seek(0)
            return read_frame(out)

        self.job.start = Mock(side_effect=start)
        result = self.execute()
        self.assertEqual(result['status'], 'not_started')
        self.assertEqual(result['launch_status'], 'REJECTED')
        spawn.assert_not_called()
        self.job.start.assert_called_once()
        self.job.close.assert_called_once()

    def test_early_ack_loss_preserves_unknown_and_does_not_replay(self):
        self.fixture(AsyncJob, reply={'status': 'START_UNKNOWN', 'reason': 'ACK lost'})
        result = self.execute()
        self.assertEqual(result['launch_status'], 'START_UNKNOWN')
        self.assertEqual(result['reason'], 'ACK lost')
        self.assertEqual(self.job.starts, 1)
        self.job.close.assert_called_once()
        self.job.poll.assert_not_called()

    def test_clock_ns_takes_precedence_over_legacy_clock(self):
        self.fixture()
        legacy = Mock(side_effect=AssertionError('legacy clock called'))
        self.job.poll.side_effect = self.delay(NS-1, 125)
        self.assertEqual(self.execute(clock=legacy),
                         {'status': 'failed', 'exit_code': 125})
        legacy.assert_not_called()

    def test_definitive_rejection_and_unknown_go_are_not_replayed(self):
        for status in ('REJECTED', 'SPAWN_FAILED', 'START_UNKNOWN'):
            self.fixture(AsyncJob, handoff=NS, early={'status': status, 'reason': 'injected'})
            result = self.execute()
            self.assertEqual(result['launch_status'], status)
            self.assertEqual(result['status'], 'interrupted_unknown' if status == 'START_UNKNOWN'
                             else 'not_started')
            self.assertEqual(self.job.starts, 1)
            self.job.close.assert_called_once()
            self.job.poll.assert_not_called()

    def test_cleanup_failure_dominates_runtime_result(self):
        self.fixture()
        self.job.poll.side_effect = self.delay(NS, 0)
        self.job.close.side_effect = OSError('unconfirmed')
        with self.assertRaises(CleanupError) as caught:
            self.execute()
        self.assertIs(caught.exception.job, self.job)
        self.assertTrue(caught.exception.cleanup_pending)
        self.assertFalse(caught.exception.retry_cleanup())
        self.assertTrue(caught.exception.cleanup_pending)
        self.assertEqual(self.job.starts, 1)

    def test_cleanup_after_timely_exit_does_not_reclassify(self):
        self.fixture()
        self.job.poll.side_effect = self.delay(NS-1, 0)
        self.job.close.side_effect = self.delay(10*NS, None)
        self.assertEqual(self.execute(), {'status': 'completed', 'exit_code': 0})
        self.assertGreater(self.clock.now, self.job.t0 + NS)


if __name__ == '__main__':
    unittest.main()
