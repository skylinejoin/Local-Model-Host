import unittest, sys, subprocess
from pathlib import Path
from policy import Snapshot,Limits,Task,Gate,pressure
from run import supervise

GOOD=Snapshot(20,10000,10000,20,10000)
L=Limits(stable_samples=2)
T=Task('test',['not-a-real-command'],2048)
class Clock:
    def __init__(self): self.t=0
    def __call__(self): return self.t
    def sleep(self,n): self.t+=n
class Sensor:
    def __init__(self,*samples): self.samples=iter(samples); self.last=GOOD
    def sample(self):
        self.last=next(self.samples,self.last)
        if isinstance(self.last,Exception): raise self.last
        return self.last
class Job:
    def __init__(self,code=None,fail=False): self.code=code; self.fail=fail; self.starts=0; self.closes=0
    def start(self, command, env, *, before_release):
        if self.fail: raise RuntimeError('assignment failed')
        before_release()
        self.starts+=1
    def poll(self): return self.code
    def close(self): self.closes+=1

class Tests(unittest.TestCase):
    def run_sim(self, sensor, job, **kw):
        c=Clock(); return supervise(T,L,sensor,lambda _:job,sleep=c.sleep,clock=c,wait_seconds=5,**kw)
    def test_stable_admission(self):
        g=Gate(L,T); self.assertFalse(g.observe(GOOD)[0]); self.assertTrue(g.observe(GOOD)[0])
    def test_streak_reset(self):
        g=Gate(L,T); g.observe(GOOD); g.observe(Snapshot(99,10000,10000,20,10000)); self.assertFalse(g.observe(GOOD)[0])
    def test_ram(self): self.assertEqual(pressure(Snapshot(20,5000,10000,20,10000),L,T,starting=True),'RAM reserve')
    def test_commit(self): self.assertEqual(pressure(Snapshot(20,10000,5000,20,10000),L,T,starting=True),'commit reserve')
    def test_vram(self): self.assertEqual(pressure(Snapshot(20,10000,10000,20,5000),L,T,starting=True),'VRAM reserve')
    def test_cpu(self): self.assertEqual(pressure(Snapshot(90,10000,10000,20,10000),L,T,starting=False),'CPU pressure')
    def test_gpu(self): self.assertEqual(pressure(Snapshot(20,10000,10000,90,10000),L,T,starting=False),'GPU pressure')
    def test_missing_gpu(self): self.assertEqual(pressure(Snapshot(20,10000,10000),L,T,starting=True),'GPU telemetry unavailable')
    def test_nan(self): self.assertIsNotNone(pressure(Snapshot(float('nan'),10000,10000,20,10000),L,T,starting=True))
    def test_hysteresis(self):
        s=Snapshot(70,10000,10000,60,10000); self.assertIsNotNone(pressure(s,L,T,starting=True)); self.assertIsNone(pressure(s,L,T,starting=False))
    def test_complete(self):
        j=Job(0); r=self.run_sim(Sensor(GOOD),j); self.assertEqual(r['status'],'completed'); self.assertEqual((j.starts,j.closes),(1,1))
    def test_pressure_interrupt_no_replay(self):
        j=Job(); r=self.run_sim(Sensor(GOOD,GOOD,GOOD,Snapshot(20,10000,10000,20,1000)),j); self.assertEqual(r['status'],'interrupted_unknown'); self.assertEqual((j.starts,j.closes),(1,1))
    def test_sensor_loss(self):
        j=Job(); r=self.run_sim(Sensor(GOOD,GOOD,GOOD,RuntimeError()),j); self.assertEqual(r['reason'],'telemetry lost'); self.assertEqual(j.closes,1)
    def test_sensor_loss_before_admission(self):
        j=Job(); r=self.run_sim(Sensor(RuntimeError()),j); self.assertEqual(r['status'],'not_started'); self.assertEqual(j.starts,0)
    def test_sensor_loss_before_start(self):
        j=Job(); r=self.run_sim(Sensor(GOOD,GOOD,RuntimeError()),j); self.assertEqual(r['status'],'not_started'); self.assertEqual((j.starts,j.closes),(0,1))
    def test_admission_timeout(self):
        job = Job()
        result = self.run_sim(Sensor(Snapshot(99, 10000, 10000, 20, 10000)), job)
        self.assertEqual(result['status'], 'not_started')
        self.assertEqual(job.starts, 0)
        self.assertEqual(result['reason'], 'admission timeout')
        self.assertEqual(result['last_blocker'], 'CPU pressure')
    def test_resample_before_start(self):
        j=Job(); r=self.run_sim(Sensor(GOOD,GOOD,Snapshot(99,10000,10000,20,10000)),j); self.assertEqual(r['status'],'not_started'); self.assertEqual((j.starts,j.closes),(0,1))
    def test_failed_enforcement(self):
        j=Job(fail=True)
        with self.assertRaises(RuntimeError): self.run_sim(Sensor(GOOD),j)
        self.assertEqual(j.closes,1)
    def test_runtime_limit(self):
        j=Job(); r=self.run_sim(Sensor(GOOD),j,run_seconds=2); self.assertEqual(r['reason'],'runtime limit'); self.assertEqual(j.closes,1)
    def test_invalid_config(self):
        with self.assertRaises(ValueError): Limits(cpu_cap_pct=101)
        with self.assertRaises(ValueError): Task('bad','echo hello')
    def test_gate_refuses_without_token(self):
        gate=Path(__file__).resolve().parents[1]/'gate_worker.py'
        p=subprocess.run([sys.executable,'-I','-S',str(gate),sys.executable,'-c','print("RUN")'],input=b'',capture_output=True,timeout=5); self.assertEqual(p.returncode,125); self.assertNotIn(b'RUN',p.stdout)
    def test_gate_runs_with_token(self):
        from io import BytesIO
        from unittest.mock import Mock
        from gate_worker import run_gate, write_frame, read_frame
        inp = BytesIO()
        write_frame(inp, dict(v=1, epoch='epoch', attempt='attempt', deadline_ns=2))
        inp.seek(0)
        out = BytesIO()
        child = Mock(pid=2)
        child.wait.return_value = 0
        spawn = Mock(return_value=child)
        self.assertEqual(run_gate(inp,out,'epoch','attempt',['app'],clock_ns=lambda: 1,spawn=spawn),0)
        self.assertEqual(read_frame(BytesIO(out.getvalue()))['status'],'CREATED')
        spawn.assert_called_once()
if __name__=='__main__': unittest.main()
