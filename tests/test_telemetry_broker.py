"""Pure protocol tests: no UAC, no real GPU, no user application."""
import unittest
from unittest.mock import Mock,patch
from types import SimpleNamespace
from policy import Evidence, Snapshot, Reading, Quality, HOST_FIELDS, GPU_FIELDS
from telemetry_wire import identity,encode,decode
from telemetry_broker import serve
from telemetry_broker_native import BrokerNativeWorker,BROKER_PROFILE
from telemetry_cupti import PROFILE
from telemetry_isolation import IsolatedSensors
from run import resolve_gpu_profile

SESSION='0123456789abcdef0123456789abcdef'; GEN=1; NOW=10**12; GPU='GPU-00000000-0000-0000-0000-000000000000'
REQ=HOST_FIELDS+GPU_FIELDS
def row():
    readings={k:Reading(10,NOW,NOW,0,1,NOW+200_000_000,Quality.FRESH,source='fixture') for k in REQ}
    return Snapshot(*(readings[k].value for k in REQ),evidence=Evidence(readings,REQ))
def msg(i,kind='sample',**kw):
    if kind=='sample' and 'deadline' not in kw:kw['deadline']=NOW+1_000_000
    return encode(dict(identity(SESSION,GEN,i),kind=kind,**kw))
class FakePipe:
    def __init__(self,frames):self.frames=iter(frames);self.output=[]
    def recv_bytes(self,maxsize):
        try:return next(self.frames)
        except StopIteration:raise EOFError()
    def send_bytes(self,data):self.output.append(decode(data))
class BrokerProtocolTests(unittest.TestCase):
    def use(self,frames,*,clean=True,fault=False):
        pipe=FakePipe(frames);fixture=Mock()
        if fault:fixture.step.side_effect=RuntimeError('GPU worker fault')
        else:fixture.step.return_value=row()
        fixture.close.return_value=clean
        with patch('telemetry_broker.IsolatedSensors',return_value=fixture) as ctor:
            result=serve(pipe,SESSION,GEN,GPU,'fixed-python',clock=lambda:NOW)
            self.assertFalse(ctor.call_args.kwargs['allow_recovery'])
        fixture.close.assert_called_once()
        return result,pipe.output,fixture
    def test_sample_then_close(self):
        result,out,s=self.use([msg(1),msg(2,'close')])
        self.assertTrue(result);self.assertEqual([x['kind'] for x in out],['ready','sample']);s.step.assert_called_once_with(NOW+1_000_000)
    def test_expired_request_no_worker_sample(self):
        result,out,s=self.use([msg(1,deadline=NOW),msg(2,'close')])
        self.assertTrue(result);self.assertEqual([x['kind'] for x in out],['ready','expired']);s.step.assert_not_called()
    def test_deadline_capped(self):
        result,out,s=self.use([msg(1,deadline=NOW+9_000_000_000),msg(2,'close')])
        s.step.assert_called_once_with(NOW+1_500_000_000)
    def test_no_command_path(self):
        result,out,s=self.use([msg(1,command=['evil'])])
        self.assertTrue(result);self.assertEqual(len(out),1);s.step.assert_not_called()
    def test_replay_rejected(self):
        result,out,s=self.use([msg(1),msg(1)])
        self.assertEqual([x['kind'] for x in out],['ready','sample']);s.step.assert_called_once()
    def test_wrong_session_rejected(self):
        result,out,s=self.use([encode(dict(identity('bad',GEN,1),kind='sample',deadline=NOW+1))])
        self.assertEqual(len(out),1);s.step.assert_not_called()
    def test_wrong_generation_rejected(self):
        result,out,s=self.use([encode(dict(identity(SESSION,GEN+1,1),kind='sample',deadline=NOW+1))])
        self.assertEqual(len(out),1);s.step.assert_not_called()
    def test_unconfirmed_cleanup(self):
        result,out,s=self.use([msg(1,'close')],clean=False);self.assertFalse(result)
    def test_worker_fault_closes_and_no_sample(self):
        result,out,s=self.use([msg(1)],fault=True)
        self.assertTrue(result);self.assertEqual(len(out),1)
    def test_broken_pipe_no_worker_sample(self):
        result,out,s=self.use([]);self.assertTrue(result);s.step.assert_not_called()
    def test_no_auto_recovery(self):
        sensors=IsolatedSensors(GPU,PROFILE,allow_recovery=False)
        sensors.generation=Mock()
        self.assertFalse(sensors.recover());sensors.generation.stop.set.assert_not_called()
    def test_new_config_opt_in_only(self):
        self.assertEqual(resolve_gpu_profile({'gpu_measurement_profile':BROKER_PROFILE}),BROKER_PROFILE)
        for cfg in ({'nvml_sample_clock':BROKER_PROFILE},{'gpu_measurement_profile':BROKER_PROFILE,'nvml_sample_clock':'verified-unix-us'}):
            with self.assertRaises(ValueError):resolve_gpu_profile(cfg)
    def test_disallow_script_or_other_profile_pre_elevation(self):
        for profile,script in [(None,None),(PROFILE,'other.py')]:
            with self.assertRaises(RuntimeError):BrokerNativeWorker().open(SESSION,1,GPU,profile,script=script)

from telemetry import Sensors, HOST_TTL_NS
from telemetry_cupti import CuptiError
from unittest.mock import Mock
class BrokerAlignmentTests(unittest.TestCase):
    def test_host_sample_follows_bounded_gpu_capture_only_in_cupti(self):
        s=Sensors.__new__(Sensors);s.uuid=GPU;s._configure(lambda:NOW)
        order=[]
        full=row().evidence.readings
        def host():order.append('host');return {k:full[k] for k in HOST_FIELDS}
        def gpu():order.append('gpu');return {k:full[k] for k in GPU_FIELDS},10
        s._host_readings=host;s._gpu_readings=gpu
        s.cupti_profile=True;s.sample();self.assertEqual(order,['gpu','host'])
        order.clear();s.cupti_profile=False;s.sample();self.assertEqual(order,['host','gpu'])
    def make_sensor(self):
        class NvError(Exception):pass
        t=[NOW];s=Sensors.__new__(Sensors);s.uuid=GPU;s._configure(lambda:t[0]);s.cupti_profile=True
        api=Mock();api.NVMLError=NvError;api.nvmlDeviceGetMemoryInfo.return_value=SimpleNamespace(free=2048*1048576)
        old=Reading(10,NOW,NOW,2,1,None,Quality.UNKNOWN)
        s.nvml=SimpleNamespace(api=api,device=object(),sample=lambda clock:(9000,NOW,NOW,old,None))
        def gpu(peak):
            t[0]+=120_000_000
            return Reading(1,NOW,t[0],0,3,NOW+380_000_000,Quality.FRESH)
        s._cupti_reading=gpu
        return s,t,api,NvError
    def test_real_postcapture_vram_read_not_old_refresh(self):
        s,t,api,_=self.make_sensor();rows,_=s._gpu_readings()
        self.assertEqual(rows['vram_free_mib'].value,2048)
        self.assertEqual(rows['vram_free_mib'].query_start_ns,NOW+120_000_000)
        self.assertEqual(rows['vram_free_mib'].expires_at_ns,NOW+120_000_000+HOST_TTL_NS)
        api.nvmlDeviceGetMemoryInfo.assert_called_once_with(s.nvml.device)
    def test_postcapture_vram_failure_no_old_healthy_value(self):
        s,t,api,err=self.make_sensor();api.nvmlDeviceGetMemoryInfo.side_effect=err('lost')
        rows,_=s._gpu_readings();self.assertEqual(rows['vram_free_mib'].quality,Quality.ERROR)
        self.assertIsNone(rows['vram_free_mib'].value)
    def test_profiler_contention_sticky_unknown(self):
        s,t,api,_=self.make_sensor()
        # Restore actual provider method; fixture reports exclusive-counter contention.
        s._cupti_reading=Sensors._cupti_reading.__get__(s,Sensors)
        api.nvmlSystemGetDriverVersion.return_value='621.47'
        c=Mock();s.cupti=c;c.sample.side_effect=CuptiError('CUPTI_ERROR_INVALID_OPERATION: profiling already active')
        a=s._cupti_reading(None);b=s._cupti_reading(None)
        self.assertEqual(a.quality,Quality.UNKNOWN);self.assertEqual(b.quality,Quality.UNKNOWN)
        c.sample.assert_called_once();c.close.assert_called_once()


class BrokerCleanupProofTests(unittest.TestCase):
    def check_exit(self,code,verified):
        import ctypes as C
        n=BrokerNativeWorker();n.verified=verified;n.broker_process=123
        n.alive=Mock(return_value=False);n.k=Mock()
        def status(h,p):p._obj.value=code;return True
        n.k.GetExitCodeProcess.side_effect=status;n.k.CloseHandle.return_value=True
        return n
    def test_exit_zero_requires_peer_binding(self):
        n=self.check_exit(0,False)
        with self.assertRaises(RuntimeError):n.reap(NOW)
        n.k.CloseHandle.assert_called_once_with(123)
    def test_nonzero_cannot_claim_worker_cleanup(self):
        n=self.check_exit(4,True)
        with self.assertRaises(RuntimeError):n.reap(NOW)
    def test_verified_zero_confirms_cleanup(self):
        n=self.check_exit(0,True);n.reap(NOW);self.assertIsNone(n.broker_process)


class PrivilegeBoundaryTests(unittest.TestCase):
    def test_pipe_client_does_not_grant_impersonation(self):
        from telemetry_broker import connect_parent_pipe, SECURITY_SQOS_PRESENT, SECURITY_IDENTIFICATION
        w=SimpleNamespace(FILE_FLAG_OVERLAPPED=0x40000000,GENERIC_READ=1,GENERIC_WRITE=2,NULL=None,OPEN_EXISTING=3,CreateFile=Mock())
        connect_parent_pipe(w,'pipe-address')
        w.CreateFile.assert_called_once_with('pipe-address',3,0,None,3,
                                               0x40000000|SECURITY_SQOS_PRESENT|SECURITY_IDENTIFICATION,None)

    def test_worker_environment_does_not_inherit_injection_or_lookup_paths(self):
        from pathlib import PureWindowsPath
        from telemetry_broker import privileged_worker_environment
        with patch.dict('os.environ',{'CUDA_INJECTION64_PATH':'evil','NVTX_INJECTION64_PATH':'evil',
                                      'PATH':'evil','WINDIR':'evil','PYTHONPATH':'evil','ProgramFiles':'evil'}), \
             patch('telemetry_broker.system_directory',return_value=PureWindowsPath('C:/Windows/System32')):
            env=privileged_worker_environment()
        self.assertEqual(set(env),{'SystemRoot','WINDIR','PATH','CUDA_CACHE_DISABLE'})
        self.assertEqual(env['PATH'],r'C:\Windows\System32')
        self.assertEqual(env['SystemRoot'],r'C:\Windows')
