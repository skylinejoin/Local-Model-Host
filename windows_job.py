"""Windows-only job limits. No fallback to an unrestricted process."""
import os, ctypes as C, subprocess, sys
from pathlib import Path
from ctypes import wintypes as W
import queue
import threading
import time
import uuid

from gate_worker import VERSION, read_frame, write_frame
from win32_gate_spawn import GateOwnershipError, GateProcess, bind as bind_gate_api

ACK_TIMEOUT_NS = 2_000_000_000
CLEANUP_TIMEOUT_NS = 5_000_000_000


class Startup:
    """Both control pipes are private; receipt is not inferred from an exit code."""

    def __init__(self, epoch, attempt, deadline_ns, proc, ack, clock_ns):
        self.identity = {'v': VERSION, 'epoch': epoch, 'attempt': attempt}
        self.deadline_ns = deadline_ns
        self.clock_ns = clock_ns
        self.proc, self.ack = proc, ack
        self.replies = queue.Queue(1)
        self.writes = queue.Queue(1)
        self.observation_end = clock_ns() + ACK_TIMEOUT_NS
        self.threads = [
            threading.Thread(target=self._read, daemon=True),
            threading.Thread(target=self._write, daemon=True),
        ]
        for thread in self.threads:
            thread.start()

    def _read(self):
        try:
            with self.ack:
                frame = read_frame(self.ack)
        except (OSError, ValueError):
            frame = None
        self.replies.put(frame)

    def _write(self):
        outcome = 'START_UNKNOWN'
        try:
            with self.proc.stdin as stream:
                if self.clock_ns() >= self.deadline_ns:
                    outcome = 'REJECTED'
                else:
                    write_frame(stream, dict(self.identity, deadline_ns=self.deadline_ns),
                                lambda: self.clock_ns() < self.deadline_ns)
                    outcome = 'SENT'
        except (OSError, ValueError):
            outcome = 'START_UNKNOWN'
        self.writes.put(outcome)

    def sent(self):
        # For the existing runtime budget, observe GO handoff separately from ACK.
        try:
            return self.writes.get(timeout=max(0, min(2, (self.deadline_ns - self.clock_ns()) / 1e9)))
        except queue.Empty:
            return 'START_UNKNOWN'

    def result(self):
        try:
            reply = self.replies.get_nowait()
        except queue.Empty:
            if self.clock_ns() < self.observation_end:
                return None
            return {'status': 'START_UNKNOWN', 'reason': 'startup acknowledgement timeout'}
        if reply is None or type(reply.get('v')) is not int or any(
                reply.get(k) != v for k, v in self.identity.items()):
            return {'status': 'START_UNKNOWN', 'reason': 'invalid or missing startup acknowledgement'}
        status = reply.get('status')
        if status == 'CREATED':
            a, b, pid = (reply.get(k) for k in ('before_ns', 'after_ns', 'pid'))
            if all(type(x) is int for x in (a, b, pid)) and 0 <= a <= b < self.deadline_ns and pid > 0:
                return {'status': 'CREATED', 'pid': pid}
            return {'status': 'START_UNKNOWN', 'reason': 'creation returned late or could not be verified'}
        if status == 'REJECTED':
            return {'status': status, 'reason': reply.get('reason', 'gate rejected authorization')}
        if status == 'SPAWN_FAILED':
            return {'status': status, 'reason': 'application creation failed', 'error_code': reply.get('error_code')}
        return {'status': 'START_UNKNOWN', 'reason': 'unrecognized startup acknowledgement'}


class CleanupError(RuntimeError):
    """Own a job with incomplete cleanup and allow one recovery attempt."""

    def __init__(self, job, cleanup_error, task_error=None):
        super().__init__(f'Job cleanup failed: {cleanup_error}')
        self.job = job
        self.cleanup_error = cleanup_error
        self.task_error = task_error
        self.cleanup_pending = True
        self.retry_attempted = False
        self.retry_error = None

    def retry_cleanup(self):
        if self.retry_attempted:
            raise RuntimeError('Job cleanup retry already attempted')
        self.retry_attempted = True
        try:
            self.job.close()
        except BaseException as error:
            self.retry_error = error
            return False
        self.cleanup_pending = False
        return True


def close_job(job, task_error=None):
    try:
        job.close()
    except BaseException as cleanup_error:
        raise CleanupError(job, cleanup_error, task_error) from cleanup_error


class Basic(C.Structure):
    _fields_ = [('PerProcessUserTimeLimit',C.c_longlong),('PerJobUserTimeLimit',C.c_longlong),('LimitFlags',W.DWORD),('MinimumWorkingSetSize',C.c_size_t),('MaximumWorkingSetSize',C.c_size_t),('ActiveProcessLimit',W.DWORD),('Affinity',C.c_size_t),('PriorityClass',W.DWORD),('SchedulingClass',W.DWORD)]
class IO(C.Structure):
    _fields_ = [(n,C.c_ulonglong) for n in ('ReadOperationCount','WriteOperationCount','OtherOperationCount','ReadTransferCount','WriteTransferCount','OtherTransferCount')]
class Extended(C.Structure):
    _fields_ = [('BasicLimitInformation',Basic),('IoInfo',IO),('ProcessMemoryLimit',C.c_size_t),('JobMemoryLimit',C.c_size_t),('PeakProcessMemoryUsed',C.c_size_t),('PeakJobMemoryUsed',C.c_size_t)]
class Accounting(C.Structure):
    _fields_ = ([(n, C.c_longlong) for n in ('TotalUserTime', 'TotalKernelTime',
                'ThisPeriodTotalUserTime', 'ThisPeriodTotalKernelTime')] +
                [(n, W.DWORD) for n in ('TotalPageFaultCount', 'TotalProcesses',
                 'ActiveProcesses', 'TotalTerminatedProcesses')])


class Rate(C.Structure):
    _fields_ = [('ControlFlags',W.DWORD),('CpuRate',W.DWORD)]

class WindowsJob:
    def __init__(self,limits):
        if os.name != 'nt': raise RuntimeError('Windows enforcement unavailable; use simulation only')
        k = self.k = C.WinDLL('kernel32',use_last_error=True)
        for name, args, ret in [
            ('CreateJobObjectW',[C.c_void_p,W.LPCWSTR],W.HANDLE),
            ('SetInformationJobObject',[W.HANDLE,C.c_int,C.c_void_p,W.DWORD],W.BOOL),
            ('TerminateJobObject',[W.HANDLE,W.UINT],W.BOOL),
            ('QueryInformationJobObject',[W.HANDLE,C.c_int,C.c_void_p,W.DWORD,C.c_void_p],W.BOOL),
            ('CloseHandle',[W.HANDLE],W.BOOL)]:
            f=getattr(k,name); f.argtypes=args; f.restype=ret
        bind_gate_api(k)
        self.handle=k.CreateJobObjectW(None,None)
        if not self.handle: raise C.WinError(C.get_last_error())
        self.proc=None
        self.assigned = False
        self.epoch = uuid.uuid4().hex
        self.startup = None
        self.start_used = False
        try:
            e=Extended(); e.BasicLimitInformation.LimitFlags=0x2000|0x200|0x20 # kill on close, job memory, priority
            e.BasicLimitInformation.PriorityClass=0x4000 # BELOW_NORMAL_PRIORITY_CLASS
            e.JobMemoryLimit=limits.memory_cap_mib*1024*1024
            self._set(9,e)
            self._set(15,Rate(0x1|0x4,limits.cpu_cap_pct*100))
        except BaseException as task_error:
            close_job(self, task_error)
            raise
    def _set(self,kind,v):
        if not self.k.SetInformationJobObject(self.handle,kind,C.byref(v),C.sizeof(v)): raise C.WinError(C.get_last_error())
    def _gate_argv(self, epoch, attempt, command, ack_handle):
        return [sys.executable, '-I', '-S', str(Path(__file__).with_name('gate_worker.py')),
                epoch, attempt, str(ack_handle), '--', *command]

    def _launch_gate(self, epoch, attempt, command, env):
        self.proc = GateProcess(self.k)
        # Once creation is attempted, verify the Job is empty on every exit.
        self.assigned = True
        ack = self.proc.open(
            self.handle, lambda h: self._gate_argv(epoch, attempt, command, h), env)
        try:
            self.proc.verify_job(self.handle)
            self.proc.resume()
        except BaseException:
            ack.close()
            raise
        return ack

    def start(self, command, env, *, before_release):
        if self.start_used:
            raise RuntimeError('Job authorization is one-shot')
        self.start_used = True
        attempt = uuid.uuid4().hex
        try:
            ack = self._launch_gate(self.epoch, attempt, command, env)
        except (OSError, GateOwnershipError) as error:
            # No GO was sent. The managed Job must still prove cleanup before
            # the supervisor returns this rejection or removes the marker.
            return {'status': 'REJECTED', 'reason': str(error)}
        try:
            deadline_ns = before_release()
        except BaseException:
            ack.close()
            raise
        self.startup = Startup(self.epoch, attempt, deadline_ns, self.proc, ack, time.monotonic_ns)
        outcome = self.startup.sent()
        if outcome == 'REJECTED':
            return {'status': outcome, 'reason': 'admission timeout'}
        if outcome == 'START_UNKNOWN':
            return {'status': outcome, 'reason': 'GO delivery could not be verified'}
        return None

    def startup_result(self):
        return self.startup.result()

    def _reap_assigned(self):
        # Verify the owned Job is empty before surrendering its last handle.
        info = Accounting()
        def active():
            if not self.k.QueryInformationJobObject(self.handle, 1, C.byref(info), C.sizeof(info), None):
                raise C.WinError(C.get_last_error())
            return info.ActiveProcesses
        if active():
            if not self.k.TerminateJobObject(self.handle, 1):
                raise C.WinError(C.get_last_error())
            end = time.monotonic_ns() + CLEANUP_TIMEOUT_NS
            while active():
                if time.monotonic_ns() >= end:
                    raise TimeoutError('Windows Job still has active processes')
                time.sleep(.01)
        self.assigned = False
    def poll(self): return self.proc.poll()
    def close(self):
        errors = []
        if self.handle and getattr(self, 'assigned', False):
            try:
                self._reap_assigned()
            except Exception as error:
                errors.append(error)
                # Even if querying failed, request termination. Keep the handle
                # for verification/retry rather than treating the request as proof.
                try:
                    if not self.k.TerminateJobObject(self.handle, 1):
                        raise C.WinError(C.get_last_error())
                except Exception as terminate_error:
                    errors.append(terminate_error)
        if self.handle and not errors:
            # Kill-on-close covers the whole assigned job, including descendants.
            try:
                if not self.k.CloseHandle(self.handle):
                    raise C.WinError(C.get_last_error())
            except Exception as error:
                errors.append(error)
                # Closing failed. Try to stop the entire job and retain the handle for a retry.
                try:
                    if not self.k.TerminateJobObject(self.handle, 1):
                        raise C.WinError(C.get_last_error())
                except Exception as error:
                    errors.append(error)
            else:
                self.handle = None

        proc = self.proc
        startup = getattr(self, 'startup', None)
        if startup:
            # A blocked control pipe has been released when its peer exited.
            # Do not close a stream concurrently with the writer.
            for thread in startup.threads:
                thread.join(timeout=.1)
            if startup.threads[1].is_alive():
                raise RuntimeError('GO writer still active; cleanup pending')

        if proc is not None:
            try:
                if proc.stdin is not None and not proc.stdin.closed:
                    proc.stdin.close()
            except Exception as error:
                errors.append(error)
            try:
                if isinstance(proc, GateProcess) and not proc.resumed:
                    # Handles also cover failed/unknown membership or resume.
                    proc.kill()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
            except Exception as error:
                errors.append(error)
            else:
                if proc.stdin is None or proc.stdin.closed:
                    try:
                        if isinstance(proc, GateProcess):
                            proc.release_handles()
                    except Exception as error:
                        errors.append(error)
                    else:
                        self.proc = None
        if startup and startup.threads[0].is_alive():
            startup.threads[0].join(timeout=.1)
            if startup.threads[0].is_alive():
                errors.append(RuntimeError('ACK reader still active; cleanup pending'))

        if len(errors) == 1:
            raise errors[0]
        if errors:
            details = '\n'.join(str(error) for error in errors)
            raise RuntimeError(f'Windows Job cleanup failed\n{details}') from errors[0]
