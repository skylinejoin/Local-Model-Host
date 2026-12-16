"""Windows-only job limits. No fallback to an unrestricted process."""
import os, ctypes as C, subprocess, sys
from pathlib import Path
from ctypes import wintypes as W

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
class Rate(C.Structure):
    _fields_ = [('ControlFlags',W.DWORD),('CpuRate',W.DWORD)]

class WindowsJob:
    def __init__(self,limits):
        if os.name != 'nt': raise RuntimeError('Windows enforcement unavailable; use simulation only')
        k = self.k = C.WinDLL('kernel32',use_last_error=True)
        for name, args, ret in [
            ('CreateJobObjectW',[C.c_void_p,W.LPCWSTR],W.HANDLE),
            ('SetInformationJobObject',[W.HANDLE,C.c_int,C.c_void_p,W.DWORD],W.BOOL),
            ('AssignProcessToJobObject',[W.HANDLE,W.HANDLE],W.BOOL),
            ('OpenProcess',[W.DWORD,W.BOOL,W.DWORD],W.HANDLE),
            ('TerminateJobObject',[W.HANDLE,W.UINT],W.BOOL),
            ('CloseHandle',[W.HANDLE],W.BOOL)]:
            f=getattr(k,name); f.argtypes=args; f.restype=ret
        self.handle=k.CreateJobObjectW(None,None)
        if not self.handle: raise C.WinError(C.get_last_error())
        self.proc=None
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
    def start(self, command, env, *, before_release):
        # Gate only reads stdin; actual model cannot start until assignment succeeds.
        self.proc = subprocess.Popen(
            [sys.executable, '-I', '-S', str(Path(__file__).with_name('gate_worker.py')), *command],
            stdin=subprocess.PIPE, bufsize=0, env=env,
            creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS,
        )
        try:
            ph=self.k.OpenProcess(0x0100|0x0001,False,self.proc.pid) # SET_QUOTA | TERMINATE
            if not ph: raise C.WinError(C.get_last_error())
            try:
                if not self.k.AssignProcessToJobObject(self.handle,ph): raise C.WinError(C.get_last_error())
            finally: self.k.CloseHandle(ph)
        except BaseException:
            # Assignment may have failed, so kill-on-close may not cover this child.
            self.proc.kill()
            raise
        before_release()
        self.proc.stdin.write(b'GO\n')
        self.proc.stdin.close()
    def poll(self): return self.proc.poll()
    def close(self):
        errors = []
        if self.handle:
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
        if proc is not None:
            try:
                if not proc.stdin.closed:
                    proc.stdin.close()
            except Exception as error:
                errors.append(error)
            try:
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    # The gate may still be alive, including after a failed assignment.
                    proc.kill()
                    proc.wait(timeout=10)
            except Exception as error:
                errors.append(error)
            else:
                if proc.stdin.closed:
                    self.proc = None

        if len(errors) == 1:
            raise errors[0]
        if errors:
            details = '\n'.join(str(error) for error in errors)
            raise RuntimeError(f'Windows Job cleanup failed\n{details}') from errors[0]
