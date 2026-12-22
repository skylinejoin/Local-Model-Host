import unittest
from unittest.mock import Mock
from types import SimpleNamespace
from dataclasses import replace
from telemetry import Sensors, GPU_TTL_NS
from telemetry_cupti import Capture, CuptiError, SOURCE, validate_windows
from telemetry_wire import EpochMap, identity, sample_frame
from policy import Evidence, Reading, Snapshot, Quality, HOST_FIELDS, GPU_FIELDS

T=10_000_000; BASE=10**12
def kwargs():
    return dict(begin=BASE,started=BASE+10,stopping=BASE+3*T+10,stopped=BASE+3*T+20,end=BASE+3*T+30,
                reason=2,overflow=0,complete=3,populated=3,
                rows=[(0,BASE+T,0,0),(BASE+T,BASE+2*T,12,30),(BASE+2*T,BASE+3*T,90,40)])

class ContractTests(unittest.TestCase):
    def test_peak_not_mean(self):self.assertEqual(validate_windows(**kwargs()),90)
    def test_reject_clock_mismatch(self):
        k=kwargs();k['rows']=[(a and a+100*T,b+100*T,x,y) for a,b,x,y in k['rows']]
        with self.assertRaises(CuptiError):validate_windows(**k)
    def test_reject_session_age_equality(self):
        k=kwargs();k['end']=BASE+GPU_TTL_NS
        with self.assertRaises(CuptiError):validate_windows(**k)
    def test_reject_missing_tail(self):
        k=kwargs();k.update(stopping=BASE+7*T,stopped=BASE+7*T+1,end=BASE+7*T+2)
        with self.assertRaises(CuptiError):validate_windows(**k)
    def test_reject_duplicate_and_reorder(self):
        k=kwargs();k['rows'][2]=k['rows'][1]
        with self.assertRaises(CuptiError):validate_windows(**k)
    def test_reject_overflow(self):
        k=kwargs();k['overflow']=1
        with self.assertRaises(CuptiError):validate_windows(**k)
    def test_reject_bad_decode_reason(self):
        k=kwargs();k['reason']=1
        with self.assertRaises(CuptiError):validate_windows(**k)
    def test_reject_bad_metric(self):
        for val in (float('nan'),float('inf'),101,-1,True):
            k=kwargs();k['rows'][-1]=(BASE+2*T,BASE+3*T,val,3)
            with self.assertRaises(CuptiError):validate_windows(**k)
    def test_bad_sample_count(self):
        k=kwargs();k['populated']=2
        with self.assertRaises(CuptiError):validate_windows(**k)
    def test_initial_partial_is_excluded(self):
        k=kwargs();k['rows'][0]=(0,BASE+T,999,999)
        self.assertEqual(validate_windows(**k),90)

class SensorsTests(unittest.TestCase):
    def setUp(self):
        class NVError(Exception):pass
        self.s=Sensors.__new__(Sensors); self.s.uuid='GPU-00000000-0000-0000-0000-000000000000'
        self.s._configure(lambda:BASE+150_000_000); self.s.cupti_profile=True
        self.s.nvml=SimpleNamespace(api=Mock(),device=object())
        self.s.nvml.api.NVMLError=NVError
        self.s.nvml.api.nvmlSystemGetDriverVersion.return_value='621.47'
        self.s.nvml.api.nvmlDeviceGetUtilizationRates.return_value=SimpleNamespace(gpu=5)
        self.s.cupti=Mock();self.s.cupti.sample.return_value=Capture(BASE,BASE+140_000_000,9,12,BASE+384_375_000)
    def test_conservative_veto(self):
        self.s.nvml.api.nvmlDeviceGetUtilizationRates.return_value=SimpleNamespace(gpu=92)
        r=self.s._cupti_reading(94)
        self.assertEqual(r.value,94);self.assertEqual(r.quality,Quality.FRESH);self.assertEqual(r.expires_at_ns,BASE+384_375_000);self.assertIsNone(r.observed_at_ns)
    def test_fresh_from_cupti_identity_not_nvml(self):
        r=self.s._cupti_reading(None)
        self.assertEqual(r.sample_id,9);self.assertEqual(r.source,SOURCE);self.assertEqual(r.sample_id_domain,'cupti_capture_epoch')
    def test_failure_sticky_and_no_reinitialization(self):
        collector=self.s.cupti
        collector.sample.side_effect=CuptiError('permission denied')
        a=self.s._cupti_reading(None);b=self.s._cupti_reading(None)
        self.assertEqual(a.quality,Quality.UNKNOWN);self.assertEqual(b.quality,Quality.UNKNOWN)
        collector.close.assert_called_once();collector.sample.assert_called_once()
    def test_unknown_driver_refused(self):
        self.s.nvml.api.nvmlSystemGetDriverVersion.return_value='999.99'
        col=self.s.cupti
        self.assertEqual(self.s._cupti_reading(None).quality,Quality.UNKNOWN)
        col.sample.assert_not_called()
    def test_expired_during_veto_call(self):
        self.s.clock_ns=lambda:BASE+384_375_000
        self.assertEqual(self.s._cupti_reading(None).quality,Quality.UNKNOWN)
    def test_wire_cannot_extend_cupti_expiry(self):
        req=HOST_FIELDS+GPU_FIELDS
        r=Reading(12,BASE,BASE+100_000_000,0,9,BASE+GPU_TTL_NS+1,Quality.FRESH,
                  source=SOURCE,sample_id_domain='cupti_capture_epoch')
        rows={k:Reading(1,BASE,BASE,0,1,BASE+250_000_000,Quality.FRESH) for k in req}
        rows['gpu_pct']=r
        s=Snapshot(*(rows[k].value for k in req),evidence=Evidence(rows,req))
        ident=identity('test',1,1);frame=sample_frame(s,ident,BASE,BASE+100_000_000)
        with self.assertRaises(ValueError):EpochMap().rebuild(frame,ident,req,BASE+100_000_000,BASE)
    def test_wire_valid_cupti_expiry(self):
        req=HOST_FIELDS+GPU_FIELDS
        r=Reading(12,BASE,BASE+100_000_000,0,9,BASE+384_375_000,Quality.FRESH,
                  source=SOURCE,sample_id_domain='cupti_capture_epoch')
        rows={k:Reading(1,BASE,BASE,0,1,BASE+250_000_000,Quality.FRESH) for k in req}
        rows['gpu_pct']=r
        s=Snapshot(*(rows[k].value for k in req),evidence=Evidence(rows,req))
        ident=identity('test',1,1);frame=sample_frame(s,ident,BASE,BASE+100_000_000)
        got=EpochMap().rebuild(frame,ident,req,BASE+100_000_000,BASE)
        self.assertEqual(got.evidence.readings['gpu_pct'].expires_at_ns,BASE+384_375_000)



class ProfileTests(unittest.TestCase):
    def test_default_remains_nvml_unknown(self):
        from run import resolve_gpu_profile
        self.assertIsNone(resolve_gpu_profile({}))
        self.assertEqual(resolve_gpu_profile({'nvml_sample_clock':'verified-unix-us'}),'verified-unix-us')
    def test_new_profile_explicit(self):
        from run import resolve_gpu_profile
        from telemetry_cupti import PROFILE
        self.assertEqual(resolve_gpu_profile({'gpu_measurement_profile':PROFILE}),PROFILE)
        for cfg in ({'nvml_sample_clock':PROFILE},
                    {'gpu_measurement_profile':PROFILE,'nvml_sample_clock':'verified-unix-us'},
                    {'gpu_measurement_profile':'typo'}):
            with self.assertRaises(ValueError):resolve_gpu_profile(cfg)
