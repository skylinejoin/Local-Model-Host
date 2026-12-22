import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from policy import (Evidence, Gate, GPU_FIELDS, HOST_FIELDS, Limits, Quality,
                    Reading, Snapshot, Task, pressure)
from run import supervise
from telemetry import NvmlSource, Sensors, VerifiedUnixSampleClock

REQUIRED = HOST_FIELDS + GPU_FIELDS
TASK = Task('fake', ['unused'])
LIMITS = Limits(stable_samples=3)


def evidence(ident=1, epoch=0, *, expires=1000, gpu=20, overrides=None, peak=None):
    values = dict(zip(REQUIRED, (20, 16000, 16000, gpu, 24000)))
    rows = {name: Reading(v, 0, 1, epoch, ident, expires, Quality.FRESH)
            for name, v in values.items()}
    rows.update(overrides or {})
    return Snapshot(*(rows[k].value for k in REQUIRED), evidence=Evidence(rows, REQUIRED, peak))


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.gate = Gate(LIMITS, TASK, REQUIRED)

    def test_same_cursor_and_equal_values_with_new_ids(self):
        for _ in range(3):
            self.assertFalse(self.gate.observe(evidence(), 10)[0])
        self.assertEqual(self.gate.streak, 1)
        self.assertFalse(self.gate.observe(evidence(2), 10)[0])
        self.assertTrue(self.gate.observe(evidence(3), 10)[0])

    def test_duplicate_cannot_extend_validity(self):
        self.gate.observe(evidence(expires=20), 10)
        ready, reason = self.gate.observe(evidence(expires=200), 15)
        self.assertFalse(ready)
        self.assertIn('conflicting duplicate', reason)

    def test_out_of_order_is_blocked(self):
        self.gate.observe(evidence(4), 10)
        _, reason = self.gate.observe(evidence(3), 11)
        self.assertIn('out of order', reason)
        self.assertEqual(self.gate.streak, 0)

    def test_old_epoch_cannot_replay(self):
        self.gate.observe(evidence(100, 0), 10)
        self.gate.observe(evidence(2, 1), 10)
        ready, reason = self.gate.observe(evidence(101, 0), 10)
        self.assertFalse(ready)
        self.assertIn('out of order', reason)

    def test_expiry_equality(self):
        s = evidence(expires=20)
        self.assertIsNone(pressure(s, LIMITS, TASK, starting=True, now_ns=19))
        self.assertIn('STALE', pressure(s, LIMITS, TASK, starting=True, now_ns=20))

    def test_future_observation_never_votes(self):
        for ident in (1, 2, 3):
            r = Reading(20, 0, 1, 0, ident, 100, Quality.FRESH,
                        observed_at_ns=2)
            self.assertEqual(r.state(10), Quality.UNKNOWN)
            ready, reason = self.gate.observe(evidence(ident, overrides={'gpu_pct': r}), 10)
            self.assertFalse(ready)
            self.assertIn('gpu_pct telemetry UNKNOWN', reason)
        self.assertEqual(self.gate.streak, 0)

    def test_observation_at_query_return_is_valid(self):
        r = Reading(20, 0, 1, 0, 1, 100, Quality.FRESH, observed_at_ns=1)
        self.assertEqual(r.state(10), Quality.FRESH)

    def test_cpu_only_with_required_gpu_does_not_skip_unknown(self):
        unknown = Reading(None, 0, 1, 0, None, None, Quality.UNKNOWN)
        s = evidence(overrides=dict(gpu_pct=unknown, vram_free_mib=unknown))
        self.assertIn('gpu_pct telemetry UNKNOWN', self.gate.observe(s, 10)[1])

    def test_batch_pressure_revokes_healthy_streak(self):
        for ident in (1,2,3):
            self.gate.observe(evidence(ident), 10)
        self.assertEqual(self.gate.observe(evidence(4, peak=99), 10), (False,'GPU pressure'))
        self.assertEqual(self.gate.streak, 0)

    def test_alignment_slow_gpu_does_not_refresh_cpu_or_ram(self):
        for name in ('cpu_pct', 'ram_free_mib'):
            with self.subTest(name=name):
                v = 20 if name == 'cpu_pct' else 16000
                early = Reading(v, 0, 1, 0, 10, 100, Quality.FRESH)
                s = evidence(10, expires=1000, overrides={name:early})
                self.assertIn(f'{name} telemetry STALE',
                              pressure(s,LIMITS,TASK,starting=True,now_ns=101))

    def test_recovery_after_stale_needs_new_evidence(self):
        self.gate.observe(evidence(1, expires=20), 10)
        self.assertFalse(self.gate.observe(evidence(1, expires=20), 20)[0])
        self.assertFalse(self.gate.observe(evidence(2), 21)[0])
        self.assertFalse(self.gate.observe(evidence(3), 21)[0])
        self.assertTrue(self.gate.observe(evidence(4), 21)[0])

    def test_minimum_expiry_is_transmitted_as_go_deadline(self):
        fake = Mock()
        fake.required = REQUIRED
        fake.sample.side_effect = (evidence(1,expires=100), evidence(2,expires=90))
        stamps = []

        class Job:
            close = Mock()
            def start(self, *args, before_release):
                stamps.append(before_release())
            def poll(self):
                return 0

        result = supervise(TASK, Limits(stable_samples=1), fake, lambda _:Job(), clock_ns=lambda: 10)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(stamps, [90])

    def test_data_expires_during_job_assignment(self):
        now = [10]
        fake = Mock()
        fake.required = REQUIRED
        fake.sample.side_effect = (evidence(1,expires=100), evidence(2,expires=90))
        sent = []

        class Job:
            close = Mock()
            def start(self, *args, before_release):
                now[0] = 90
                sent.append(before_release())

        job = Job()
        result = supervise(TASK, Limits(stable_samples=1), fake, lambda _:job, clock_ns=lambda: now[0])
        self.assertEqual(result['status'], 'not_started')
        self.assertIn('STALE', result['reason'])
        self.assertEqual(sent, [])
        job.close.assert_called_once()

    def test_final_gpu_duplicate_waits_under_same_absolute_deadline(self):
        clock = [10]
        fake = Mock()
        fake.required = REQUIRED
        a = evidence(1, expires=1_000_000_000)
        b = evidence(2, expires=900_000_000)
        fake.sample.side_effect = (a, a, b)
        job = Mock()
        job.start.side_effect = lambda *args, before_release: before_release() and None
        job.poll.return_value = 0
        sleeps = []
        def advance(delay):
            sleeps.append(delay)
            clock[0] += round(delay * 1e9)
        result = supervise(TASK, Limits(stable_samples=1), fake, lambda _:job,
                           clock_ns=lambda: clock[0], sleep=advance)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(fake.sample.call_count, 3)
        job.start.assert_called_once()

    def test_final_gpu_duplicate_cannot_release_at_deadline(self):
        clock = [10]
        fake = Mock()
        fake.required = REQUIRED
        fake.sample.return_value = evidence(1, expires=1_000_000_000)
        job = Mock()
        def advance(delay):
            clock[0] += round(delay * 1e9)
        result = supervise(TASK, Limits(stable_samples=1), fake, lambda _:job,
                           clock_ns=lambda: clock[0], sleep=advance, wait_seconds=.051)
        self.assertEqual(result['status'], 'not_started')
        self.assertEqual(result['reason'], 'admission timeout')
        self.assertIn('new GPU sample', result['last_blocker'])
        job.start.assert_not_called()
        job.close.assert_called_once()

    def test_final_gpu_source_change_is_not_a_new_sample(self):
        fake = Mock()
        fake.required = REQUIRED
        changed = Reading(20, 0, 1, 0, 2, 1000, Quality.FRESH,
                          source='other provider', sample_id_domain='other domain')
        fake.sample.side_effect = (evidence(1), evidence(2, overrides={'gpu_pct': changed}))
        job = Mock()
        result = supervise(TASK, Limits(stable_samples=1), fake, lambda _:job,
                           clock_ns=lambda: 10)
        self.assertEqual(result['status'], 'not_started')
        self.assertEqual(result['reason'], 'GPU evidence source changed before GO')
        job.start.assert_not_called()

    def test_300ms_pulse_phase_can_be_invisible(self):
        def peak(phase):
            intervals = [(0,210),(210,420),(420,630)]
            return max(100 * max(0, min(phase + 300,b) - max(phase,a)) / 210
                       for a,b in intervals)

        self.assertGreaterEqual(peak(0), LIMITS.gpu_stop_pct)
        self.assertLess(peak(60), LIMITS.gpu_stop_pct)
        self.assertAlmostEqual(peak(60), 100*150/210)


class FakeNvml:
    class NVMLError(Exception):
        pass
    class NVMLError_NotFound(NVMLError):
        pass
    class NVMLError_NotSupported(NVMLError):
        pass

    NVML_GPU_UTILIZATION_SAMPLES = 1
    NVML_VALUE_TYPE_UNSIGNED_INT = 0

    def __init__(self, *samples):
        self.queries = Mock(side_effect=samples)
        self.nvmlShutdown = Mock()
    def nvmlInit(self):
        pass
    def nvmlDeviceGetHandleByUUID(self, uuid):
        return uuid
    def nvmlDeviceGetMemoryInfo(self, dev):
        return SimpleNamespace(free=16000 * 1048576)
    def nvmlDeviceGetSamples(self, dev, kind, cursor):
        return self.queries(cursor)


def batch(*pairs):
    return (0, [SimpleNamespace(timeStamp=stamp,sampleValue=SimpleNamespace(uiVal=value))
                for stamp,value in pairs])


class SourceTests(unittest.TestCase):
    def test_nvml_probe_without_validated_clock_is_unknown_not_fake_freshness(self):
        api = FakeNvml(batch((1,5)),batch((2,5)),FakeNvml.NVMLError_NotFound())
        source = NvmlSource(api, 'GPU-fake')
        self.assertEqual(source.sample(lambda:20)[3].quality, Quality.WARMUP)
        known_identity = source.sample(lambda:25)[3]
        self.assertEqual(known_identity.quality, Quality.UNKNOWN)
        self.assertEqual(known_identity.sample_id, 2)
        self.assertIsNone(known_identity.observed_at_ns)
        self.assertIsNone(known_identity.expires_at_ns)
        self.assertEqual(source.sample(lambda:30)[3], known_identity)
        self.assertEqual([c.args[0] for c in api.queries.call_args_list], [0,1,2])
        source.close()
        api.nvmlShutdown.assert_called_once()

    def test_nvml_batch_retains_peak_and_no_new_does_not_extend_expiry(self):
        api = FakeNvml(batch((1,5)),batch((3,5),(2,99)),FakeNvml.NVMLError_NotFound())
        source = NvmlSource(api, 'GPU-fake', verified_sample_clock=lambda *args: 5)
        source.sample(lambda:20)
        _, _, _, latest, peak = source.sample(lambda:25)
        self.assertEqual((latest.sample_id, latest.quality, peak), (3,Quality.FRESH,99))
        self.assertEqual(source.sample(lambda:40)[3], latest)

    def test_nvml_old_sample_forces_reset_and_warmup(self):
        api = FakeNvml(batch((8,5)),batch((7,5)),batch((1,10)),batch((2,10)))
        source = NvmlSource(api, 'GPU-fake', verified_sample_clock=lambda *args: 5)
        source.sample(lambda:20)
        self.assertEqual(source.sample(lambda:25)[3].quality, Quality.ERROR)
        warm = source.sample(lambda:30)[3]
        self.assertEqual((warm.quality,warm.source_epoch),(Quality.WARMUP,1))
        self.assertEqual(source.sample(lambda:35)[3].quality, Quality.FRESH)

    def test_smi_query_success_has_no_observation_or_sample_identity(self):
        from unittest.mock import patch
        sensor = Sensors.__new__(Sensors)
        sensor.uuid = 'GPU-a'
        sensor._configure(lambda:10)
        with patch('telemetry.subprocess.run', return_value=SimpleNamespace(stdout='GPU-a,20,1000')):
            gpu, _ = sensor._smi(8)
        self.assertEqual((gpu.query_start_ns,gpu.query_end_ns,gpu.quality), (8,10,Quality.UNKNOWN))
        self.assertIsNone(gpu.sample_id)
        self.assertIsNone(gpu.observed_at_ns)

    def test_verified_mapping_rejects_wall_clock_jump(self):
        ticks = iter((1_000_000_000,1_000_000_010,1_001_000_000,1_001_000_010,
                      1_002_000_000,1_002_000_010))
        wall = iter((2_000_000_000, 2_001_000_000, 2_100_000_000))
        mapping = VerifiedUnixSampleClock(lambda: next(ticks), lambda: next(wall))
        self.assertIsNone(mapping(1_990_000,0,0))
        self.assertEqual(mapping(1_990_000,999_000_000,1_000_900_000),985_000_000)
        with self.assertRaisesRegex(ValueError, 'shifted'):
            mapping(1_990_000,1_000_900_000,1_001_900_000)

    def test_verified_mapping_does_not_accept_future_sample_after_delayed_mapping(self):
        ticks = iter((1_000_000_000, 1_000_000_010,
                      1_020_000_000, 1_020_000_010))
        wall = iter((2_000_000_000, 2_020_000_000))
        mapping = VerifiedUnixSampleClock(lambda: next(ticks), lambda: next(wall))
        self.assertIsNone(mapping(1_990_000, 990_000_000, 999_000_000))
        with self.assertRaisesRegex(ValueError, 'not proven before query return'):
            mapping(2_004_000, 999_000_000, 1_000_000_000)
        self.assertIsNone(mapping.offset)
        self.assertTrue(mapping.revoked)
        # Clock iterators are exhausted. Revocation must not even try to map.
        self.assertIsNone(mapping(1_990_000, 999_000_000, 1_000_000_000))

    def test_nvml_revoked_mapping_stays_unknown_after_source_reset(self):
        ticks = [1_000_000_000]
        mapping = VerifiedUnixSampleClock(lambda: ticks[0], lambda: ticks[0] + 1_000_000_000)
        api = FakeNvml(batch((1_980_000, 5)), batch((1_985_000, 5)),
                       batch((2_010_000, 5)), batch((1_990_000, 5)),
                       batch((1_995_000, 5)), batch((2_000_000, 5)))
        source = NvmlSource(api, 'GPU-fake', verified_sample_clock=mapping)
        self.assertEqual(source.sample(lambda: ticks[0])[3].quality, Quality.WARMUP)
        self.assertEqual(source.sample(lambda: ticks[0])[3].quality, Quality.UNKNOWN)
        ticks[0] += 1_000_000
        self.assertEqual(source.sample(lambda: ticks[0])[3].quality, Quality.ERROR)
        self.assertTrue(mapping.revoked)
        self.assertEqual(source.sample(lambda: ticks[0])[3].quality, Quality.WARMUP)
        for _ in range(2):
            r = source.sample(lambda: ticks[0])[3]
            self.assertEqual(r.quality, Quality.UNKNOWN)
            self.assertIsNone(r.expires_at_ns)
            self.assertIn('profile revoked', r.detail)
        source.reset()
        self.assertTrue(mapping.revoked)

    def test_verified_mapping_rejects_uncertainty_overlapping_return(self):
        ticks = iter((1_000_000_000, 1_000_000_010,
                      1_020_000_000, 1_020_000_010))
        wall = iter((2_000_000_000, 2_020_000_000))
        mapping = VerifiedUnixSampleClock(lambda: next(ticks), lambda: next(wall))
        mapping(1_990_000, 990_000_000, 999_000_000)
        with self.assertRaisesRegex(ValueError, 'not proven before query return'):
            mapping(1_999_000, 999_000_000, 1_000_000_000)
