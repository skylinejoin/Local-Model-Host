"""Virtual monotonic clock and faulted transport (no Win32 or GPU)."""
import queue
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import Mock

from policy import HOST_FIELDS, Reading, Quality, Snapshot, Evidence, Task, Limits
from telemetry_wire import encode, decode, identity, sample_frame, EpochMap
from telemetry_isolation import IsolatedSensors, PENDING, TelemetryFault
from run import supervise, acquire_cleanup_marker
from windows_job import CleanupError
from pathlib import Path
from tempfile import TemporaryDirectory

NS = 1_000_000_000


def snapshot(now, seq=1, epoch=0):
    values = (10, 20000, 20000)
    readings = {name: Reading(value, now, now, epoch, seq, now + 250_000_000,
                              Quality.FRESH, source='fixture')
                for name, value in zip(HOST_FIELDS, values)}
    return Snapshot(*values, evidence=Evidence(readings, HOST_FIELDS))


class Clock:
    def __init__(self):
        self.now = 10**15
    def __call__(self):
        return self.now
    def sleep(self, seconds):
        self.now += round(seconds * NS)


class FakeGeneration:
    def __init__(self, session, number, *args):
        self.session, self.number = session, number
        self.ready, self.clean, self.fault = True, False, None
        self.stop, self.done = threading.Event(), threading.Event()
        self.requests, self.responses = queue.Queue(1), queue.Queue(1)


class R3Tests(unittest.TestCase):
    def setUp(self):
        self.c = Clock()
        self.s = IsolatedSensors(None, clock_ns=self.c, generation_factory=FakeGeneration,
                                 query_ns=100, start_ns=1000)

    def request(self):
        self.stage = self.c.now + 1000
        self.assertIs(self.s.step(self.stage), PENDING)
        self.g = self.s.generation
        self.req = decode(self.g.requests.get_nowait())
        return self.req

    def reply(self, *, seq=1, generation=None, request=None, bad=False):
        ident = identity(self.s.session, generation or self.s.number,
                         request or self.s.request)
        frame = sample_frame(snapshot(self.c.now, seq), ident,
                             self.c.now, self.c.now)
        if bad:
            frame['extra'] = True
        self.g.responses.put_nowait(encode(frame))

    def test_request_d_minus_one_d_and_d_plus_one(self):
        for delta in (-1, 0, 1):
            with self.subTest(delta=delta):
                self.setUp()
                req = self.request()
                self.c.now = req['deadline'] + delta
                self.reply()
                if delta == -1:
                    self.assertEqual(self.s.step(self.stage).cpu_pct, 10)
                else:
                    with self.assertRaises(TelemetryFault):
                        self.s.step(self.stage)
                    self.assertTrue(self.s.invalid)

    def test_equal_stage_has_priority(self):
        stage = self.c.now + 50
        self.s.step(stage)
        self.c.now = stage
        self.assertIs(self.s.step(stage), PENDING)
        self.assertFalse(self.s.invalid)

    def test_single_inflight_and_backpressure(self):
        self.request()
        self.assertIs(self.s.step(self.stage), PENDING)
        self.assertTrue(self.g.requests.empty())
        self.assertEqual(self.s.request, 1)
        self.reply()
        self.s.step(self.stage)
        self.g.requests.put_nowait(b'blocked')
        with self.assertRaises(TelemetryFault):
            self.s.step(self.stage)

    def test_bad_identity_and_frame(self):
        for kwargs in ({'generation': 2}, {'request': 99}, {'bad': True}):
            self.setUp()
            self.request()
            self.reply(**kwargs)
            with self.assertRaises(TelemetryFault):
                self.s.step(self.stage)

    def test_half_frame_duplicate_keys_oversize(self):
        for data in (b'{"v":', b'{"v":1,"v":2}', b'x'*8193):
            self.setUp()
            self.request()
            self.g.responses.put_nowait(data)
            with self.assertRaises(TelemetryFault):
                self.s.step(self.stage)

    def test_crash_or_broken_pipe_revokes_authorization(self):
        self.request()
        self.reply()
        self.s.step(self.stage)
        self.g.fault = 'broken pipe'
        with self.assertRaises(TelemetryFault):
            self.s.authorize()

    def test_recovery_requires_verified_old_generation_and_backoff(self):
        self.request()
        self.c.now += 100
        with self.assertRaises(TelemetryFault):
            self.s.step(self.stage)
        self.assertTrue(self.s.recover())
        self.c.now += NS
        stage = self.c.now + NS
        self.assertIs(self.s.step(stage), PENDING)
        self.assertEqual(self.s.number, 1)
        self.g.done.set()
        with self.assertRaises(TelemetryFault):
            self.s.step(stage)
        self.assertFalse(self.s.recover())
        self.assertEqual(self.s.number, 1)

    def test_worker_recovery_does_not_inherit_clock_profile(self):
        profiles = []
        def factory(session, number, gpu, profile, native_factory):
            profiles.append(profile)
            return FakeGeneration(session, number, gpu, profile, native_factory)
        self.s = IsolatedSensors('GPU-fixture', 'verified-unix-us', clock_ns=self.c,
                                 generation_factory=factory, query_ns=100, start_ns=1000)
        self.request()
        self.g.fault = 'crash'
        with self.assertRaises(TelemetryFault):
            self.s.step(self.stage)
        self.assertTrue(self.s.recover())
        self.g.clean = True
        self.g.done.set()
        self.c.now += NS
        self.request()
        self.assertEqual(profiles, ['verified-unix-us', None])

    def test_verified_restart_maps_epoch_and_rejects_old_reply(self):
        self.request()
        self.reply()
        first = self.s.step(self.stage)
        self.g.fault = 'crash'
        with self.assertRaises(TelemetryFault):
            self.s.step(self.stage)
        self.assertTrue(self.s.recover())
        self.g.clean = True
        self.g.done.set()
        self.c.now += NS
        self.request()
        self.assertEqual(self.s.number, 2)
        self.reply()
        second = self.s.step(self.stage)
        self.assertGreater(second.evidence.readings['cpu_pct'].source_epoch,
                           first.evidence.readings['cpu_pct'].source_epoch)
        self.s.step(self.stage)
        self.g.requests.get_nowait()
        self.reply(generation=1)
        with self.assertRaises(TelemetryFault):
            self.s.step(self.stage)

    def test_initialization_timeout(self):
        self.s.generation_factory = lambda *a: self.not_ready(*a)
        stage = self.c.now + 2000
        self.s.step(stage)
        self.c.now += 1000
        with self.assertRaises(TelemetryFault):
            self.s.step(stage)

    @staticmethod
    def not_ready(*args):
        g = FakeGeneration(*args)
        g.ready = False
        return g

    def test_ttl_and_sample_id_not_refreshed(self):
        self.request()
        src = snapshot(self.c.now-50)
        frame = sample_frame(src, identity(self.s.session, 1, 1), self.c.now, self.c.now)
        self.g.responses.put_nowait(encode(frame))
        received = self.s.step(self.stage)
        r = received.evidence.readings['cpu_pct']
        self.assertEqual(r.expires_at_ns, src.evidence.readings['cpu_pct'].expires_at_ns)
        self.assertEqual(r.sample_id, 1)
        self.assertEqual(r.state(r.expires_at_ns), Quality.STALE)

    def test_wire_rejects_future_observation(self):
        self.request()
        src = snapshot(self.c.now)
        frame = sample_frame(src, identity(self.s.session, 1, 1), self.c.now, self.c.now)
        frame['readings']['cpu_pct']['observed_at_ns'] = self.c.now + 1
        self.g.responses.put_nowait(encode(frame))
        with self.assertRaisesRegex(TelemetryFault, 'observation occurs after query return'):
            self.s.step(self.stage)

    def test_wire_rejects_expiry_extended_past_observation_ttl(self):
        self.request()
        src = snapshot(self.c.now)
        frame = sample_frame(src, identity(self.s.session, 1, 1), self.c.now, self.c.now)
        frame['readings']['cpu_pct']['observed_at_ns'] = self.c.now - 1
        self.g.responses.put_nowait(encode(frame))
        with self.assertRaisesRegex(TelemetryFault, 'source TTL exceeds original policy'):
            self.s.step(self.stage)

    def test_wire_preserves_valid_observation_anchored_ttl(self):
        self.request()
        src = snapshot(self.c.now)
        frame = sample_frame(src, identity(self.s.session, 1, 1), self.c.now, self.c.now)
        r = frame['readings']['cpu_pct']
        r['observed_at_ns'] = self.c.now - 1
        r['expires_at_ns'] -= 1
        self.g.responses.put_nowait(encode(frame))
        snap = self.s.step(self.stage)
        self.assertEqual(snap.evidence.readings['cpu_pct'].expires_at_ns, r['expires_at_ns'])

    def test_duplicate_and_out_of_order_source(self):
        from policy import Gate
        gate = Gate(Limits(stable_samples=2), Task('t', ['unused']), HOST_FIELDS)
        # Gate, not transport, deduplicates identical votes.
        self.request()
        original = snapshot(self.c.now, 2)
        for request in (1, 2):
            if request == 2:
                self.s.step(self.stage)
                self.g.requests.get_nowait()
            frame = sample_frame(original, identity(self.s.session, 1, request),
                                 self.c.now, self.c.now)
            self.g.responses.put_nowait(encode(frame))
            snap = self.s.step(self.stage)
            self.assertFalse(gate.observe(snap, self.c.now)[0])
        self.s.step(self.stage)
        self.g.requests.get_nowait()
        self.reply(seq=1)
        with self.assertRaises(TelemetryFault):
            self.s.step(self.stage)

    def test_runtime_no_recovery(self):
        self.request()
        self.reply()
        self.s.step(self.stage)
        self.s.authorize()
        self.g.fault = 'crash'
        with self.assertRaises(TelemetryFault):
            self.s.step(self.stage)
        self.assertFalse(self.s.recover())

    def test_independent_marker(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            worker = acquire_cleanup_marker(path, name='telemetry-cleanup.pending')
            app = acquire_cleanup_marker(path)
            app.unlink()
            self.assertTrue(worker.exists())
            with self.assertRaises(RuntimeError):
                acquire_cleanup_marker(path, name='telemetry-cleanup.pending')


class TransportContractTests(unittest.TestCase):
    def test_pending_overlapped_is_retained_until_terminal_completion(self):
        from telemetry_native import NativeWorker
        native = NativeWorker()
        operation = Mock()
        operation.GetOverlappedResult.side_effect = [(0, 996), (0, 995)]
        native.read_op = operation
        self.assertIsNone(native._finish('read_op'))
        self.assertIs(native.read_op, operation)
        self.assertEqual(native._finish('read_op'), (operation, 0, 995))
        self.assertIsNone(native.read_op)
        self.assertEqual(operation.GetOverlappedResult.call_count, 2)
        operation.GetOverlappedResult.assert_called_with(False)

    def test_known_pipe_disconnect_is_terminal_unknown_error_retains_op(self):
        from telemetry_native import NativeWorker
        for code in (109, 232, 233, 6):
            native = NativeWorker()
            op = Mock()
            error = OSError('injected')
            error.winerror = code
            op.GetOverlappedResult.side_effect = error
            native.read_op = op
            if code == 6:
                with self.assertRaises(OSError):
                    native._finish('read_op')
                self.assertIs(native.read_op, op)
            else:
                self.assertEqual(native._finish('read_op'), (op, 0, code))
                self.assertIsNone(native.read_op)

    def test_worker_owns_single_sensor_and_close(self):
        from telemetry_worker import serve
        clock = Clock()
        session = 's'
        channel = Mock()
        frames = [dict(identity(session, 1, 1), kind='sample', deadline=clock.now+NS),
                  dict(identity(session, 1, 2), kind='close')]
        channel.recv_bytes.side_effect = [encode(f) for f in frames]
        sensor = Mock()
        sensor.sample.return_value = snapshot(clock.now)
        factory = Mock(return_value=sensor)
        serve(channel, session, 1, None, None, factory, clock=clock)
        factory.assert_called_once_with(None, nvml_sample_clock=None)
        sensor.sample.assert_called_once()
        sensor.close.assert_called_once()
        sent = [decode(call.args[0]) for call in channel.send_bytes.call_args_list]
        self.assertEqual([frame['kind'] for frame in sent], ['ready', 'sample'])
        self.assertEqual(sent[1]['readings']['cpu_pct']['expires_at_ns'],
                         clock.now+250_000_000)


class CoordinatorTests(unittest.TestCase):
    def test_blocking_init_and_reap_do_not_block_parent(self):
        from telemetry_isolation import Generation
        from unittest.mock import patch
        entered, unblock, reaped = threading.Event(), threading.Event(), threading.Event()
        class FakeNative:
            def open(self, *args):
                entered.set()
                if not unblock.wait(2):
                    raise TimeoutError('fixture bound')
            def receive(self):
                return None
            def alive(self):
                return True
            def reap(self, deadline):
                reaped.set()
        sensor = IsolatedSensors(None, factory=FakeNative, start_ns=20_000_000)
        try:
            stage = time.monotonic_ns() + NS
            self.assertIs(sensor.step(stage), PENDING)
            self.assertTrue(entered.wait(1))
            time.sleep(.035)
            with self.assertRaises(TelemetryFault):
                sensor.step(stage)
            with patch('telemetry_isolation.REAP_NS', 20_000_000):
                self.assertFalse(sensor.close())
            self.assertFalse(reaped.is_set())
        finally:
            unblock.set()
            sensor.generation.stop.set()
            self.assertTrue(sensor.generation.done.wait(2))
        self.assertTrue(sensor.generation.clean)
        self.assertTrue(reaped.is_set())

    def test_blocking_shutdown_confirmation_keeps_marker_pending(self):
        entered, unblock = threading.Event(), threading.Event()
        class FakeNative:
            def open(self, *args):
                self.args = args
                self.once = False
            def receive(self):
                if not self.once:
                    self.once = True
                    return encode(dict(identity(self.args[0], self.args[1], 0), kind='ready'))
                return None
            def alive(self):
                return True
            def send(self, data):
                pass
            def reap(self, deadline):
                entered.set()
                if not unblock.wait(2):
                    raise TimeoutError('fixture bound')
        from unittest.mock import patch
        sensor = IsolatedSensors(None, factory=FakeNative)
        sensor.step(time.monotonic_ns()+NS)
        try:
            with patch('telemetry_isolation.REAP_NS', 20_000_000):
                self.assertFalse(sensor.close())
            self.assertTrue(entered.wait(1))
            self.assertFalse(sensor.generation.done.is_set())
        finally:
            unblock.set()
            sensor.generation.stop.set()
            self.assertTrue(sensor.generation.done.wait(2))
        self.assertTrue(sensor.generation.clean)


class SupervisorIsolationTests(unittest.TestCase):
    def simulate(self, run_seconds, query_ns, *, close_failure=False, init_block=False):
        c = Clock()
        events = []
        class AutoGeneration(FakeGeneration):
            def __init__(self, *args):
                super().__init__(*args)
                self.ready = not init_block
        sensors = IsolatedSensors(None, clock_ns=c, generation_factory=AutoGeneration,
                                  query_ns=query_ns, start_ns=20_000_000)
        orig_step = sensors.step
        def step(deadline):
            g = sensors.generation
            if g and not g.requests.empty():
                request = decode(g.requests.get_nowait())
                if request['request'] <= 2:
                    ident = identity(sensors.session, sensors.number, request['request'])
                    g.responses.put_nowait(encode(sample_frame(
                        snapshot(c.now, request['request']), ident, c.now, c.now)))
                # third request hangs forever
            return orig_step(deadline)
        sensors.step = step
        class Job:
            def start(self, command, env, *, before_release):
                before_release()
                self.t0 = c.now
                events.append('GO')
            def poll(self):
                return None
            def close(self):
                events.append(('app cleanup', c.now, sensors.generation.done.is_set()))
                if close_failure:
                    raise OSError('unconfirmed application cleanup')
        job = Job()
        if close_failure:
            with self.assertRaises(CleanupError):
                supervise(Task('t', ['unused']), Limits(stable_samples=1), sensors,
                          lambda _:job, clock_ns=c, sleep=c.sleep, wait_seconds=2,
                          run_seconds=run_seconds)
            return events
        result = supervise(Task('t', ['unused']), Limits(stable_samples=1), sensors,
                           lambda _:job, clock_ns=c, sleep=c.sleep, wait_seconds=2,
                           run_seconds=run_seconds)
        return result, events, job, sensors

    def test_query_budget_first(self):
        result, events, job, sensors = self.simulate(.2, 50_000_000)
        self.assertEqual(result['reason'], 'telemetry lost')
        self.assertEqual(events, ['GO', ('app cleanup', job.t0+50_000_000, False)])
        self.assertFalse(sensors.generation.stop.is_set())

    def test_r2_budget_first_and_equal(self):
        for query_ns in (200_000_000, 50_000_000):
            result, events, job, _ = self.simulate(.05, query_ns)
            self.assertEqual(result['reason'], 'runtime limit')
            self.assertEqual(events, ['GO', ('app cleanup', job.t0+50_000_000, False)])

    def test_app_cleanup_failure_not_masked(self):
        events = self.simulate(.05, 200_000_000, close_failure=True)
        self.assertEqual(events[-1][0], 'app cleanup')
        self.assertFalse(events[-1][2])

    def test_permanent_initialization_hang_admission_bounded(self):
        result, events, _, sensors = self.simulate(.05, 200_000_000, init_block=True)
        self.assertEqual(result['reason'], 'admission timeout')
        self.assertFalse(events)
        self.assertEqual(sensors.number, 1)


if __name__ == '__main__':
    unittest.main()
