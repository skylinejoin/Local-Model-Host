"""Windows-only private message pipe and separate kill-on-close Worker Job.

Only the coordinator thread calls this adapter. Keep pending overlapped objects
alive until native completion; an unconfirmed cleanup is never reported as reaped.
"""
import ctypes as C
import os
from pathlib import Path
import sys
import time
import uuid

from win32_gate_spawn import GateProcess, bind, win_error, HANDLE, DWORD, BOOL
from windows_job import Extended, Accounting
from telemetry_wire import MAX_FRAME

PENDING_ERRORS = (996, 997)  # IO_INCOMPLETE / IO_PENDING
IO_NAMES = ('connect_op', 'read_op', 'write_op')


class NativeWorker:
    def __init__(self, interpreter=None, site_directory=None, environment=None):
        self.interpreter = interpreter or sys.executable
        self.site_directory = site_directory
        self.environment = environment
        self.k = None
        self.job = None
        self.proc = None
        self.pipe = self.child = None
        self.read_op = self.write_op = self.connect_op = None
        self.write_length = 0
        self.verified = False

    def open(self, session, generation, gpu, profile, *, script=None):
        import _winapi as w
        import msvcrt
        self.w = w
        k = self.k = C.WinDLL('kernel32', use_last_error=True)
        for name, args, result in (
            ('CreateJobObjectW', [C.c_void_p, C.c_wchar_p], HANDLE),
            ('SetInformationJobObject', [HANDLE, C.c_int, C.c_void_p, DWORD], BOOL),
            ('QueryInformationJobObject', [HANDLE, C.c_int, C.c_void_p, DWORD, C.c_void_p], BOOL),
            ('TerminateJobObject', [HANDLE, DWORD], BOOL),
            ('CloseHandle', [HANDLE], BOOL),
            ('GetNamedPipeClientProcessId', [HANDLE, C.POINTER(DWORD)], BOOL),
        ):
            fn = getattr(k, name)
            fn.argtypes, fn.restype = args, result
        bind(k)
        self.job = k.CreateJobObjectW(None, None)
        if not self.job:
            raise win_error('Worker CreateJobObjectW')
        limits = Extended()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # kill-on-close only
        if not k.SetInformationJobObject(self.job, 9, C.byref(limits), C.sizeof(limits)):
            raise win_error('Worker SetInformationJobObject')
        address = r'\\.\pipe\lmh-telemetry-' + uuid.uuid4().hex
        # Default process-token DACL, random one-use local name, first instance,
        # reject remote clients. Confirm the connected client is this process.
        self.pipe = w.CreateNamedPipe(address, w.PIPE_ACCESS_DUPLEX |
            w.FILE_FLAG_OVERLAPPED | w.FILE_FLAG_FIRST_PIPE_INSTANCE,
            w.PIPE_TYPE_MESSAGE | w.PIPE_READMODE_MESSAGE | w.PIPE_WAIT | 8,
            1, MAX_FRAME, MAX_FRAME, 0, w.NULL)
        # Arm the server before opening our local client. Going in the
        # opposite order takes the already-connected path, which does not
        # provide the pending connection completion this adapter expects.
        connect_deadline = time.monotonic_ns() + 1_000_000_000
        self.connect_op = w.ConnectNamedPipe(self.pipe, overlapped=True)
        self.child = w.CreateFile(address, w.GENERIC_READ | w.GENERIC_WRITE,
            0, w.NULL, w.OPEN_EXISTING, w.FILE_FLAG_OVERLAPPED, w.NULL)
        while True:
            done = self._finish('connect_op')
            if done is not None:
                _, _, err = done
                if err:
                    raise OSError(err, 'Worker pipe connection failed')
                break
            if time.monotonic_ns() >= connect_deadline:
                raise TimeoutError('Worker pipe connection not confirmed')
            time.sleep(.005)
        w.SetNamedPipeHandleState(self.child, w.PIPE_READMODE_MESSAGE, None, None)
        pid = DWORD()
        if not k.GetNamedPipeClientProcessId(self.pipe, C.byref(pid)) or pid.value != os.getpid():
            raise RuntimeError('unexpected Worker pipe client')
        self.proc = GateProcess(k)
        p = self.proc
        fd = os.open(os.devnull, os.O_RDWR | os.O_BINARY)
        try:
            std = tuple(p._duplicate(msvcrt.get_osfhandle(fd)) for _ in range(3))
            child = p._duplicate(self.child)
            flags = ['-I', '-S', '-B'] if self.site_directory else ['-I']
            argv = [self.interpreter, *flags, str(script or Path(__file__).with_name('telemetry_worker.py')),
                    str(child), session, str(generation), gpu, profile or '']
            if self.site_directory: argv.append(self.site_directory)
            p._create(self.job, argv, (*std, child), self.environment)
        finally:
            os.close(fd)
            p._close_aux()
            self._close('child')
        p.verify_job(self.job)
        self.verified = True
        p.resume()

    def _close(self, name):
        handle = getattr(self, name)
        if handle is not None:
            self.w.CloseHandle(handle)
            setattr(self, name, None)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def send(self, data):
        if self.write_op is not None or not 0 < len(data) <= MAX_FRAME:
            raise RuntimeError('Worker write state')
        self.write_length = len(data)
        self.write_op, err = self.w.WriteFile(self.pipe, data, overlapped=True)
        if err not in (0, *PENDING_ERRORS):
            raise OSError(err, 'Worker write')

    def _finish(self, name):
        op = getattr(self, name)
        if op is None:
            return None
        try:
            count, err = op.GetOverlappedResult(False)
        except OSError as error:
            # CPython 3.12 raises for completed broken/disconnected-pipe I/O
            # instead of returning an error tuple. Retain unknown failures.
            err = getattr(error, 'winerror', None)
            if err not in (109, 232, 233):
                raise
            count = 0
        if err in PENDING_ERRORS:
            return None
        setattr(self, name, None)  # completion confirmed, buffer can be released
        return op, count, err

    def receive(self):
        if self.write_op is not None:
            done = self._finish('write_op')
            if done is None:
                return None
            _, count, err = done
            if err or count != self.write_length:
                raise OSError(err, 'short/failed Worker write')
        if self.read_op is None:
            self.read_op, err = self.w.ReadFile(self.pipe, MAX_FRAME, overlapped=True)
            if err not in (0, *PENDING_ERRORS):
                raise OSError(err, 'Worker read/oversize')
        done = self._finish('read_op')
        if done is None:
            return None
        op, count, err = done
        if err or not 0 < count <= MAX_FRAME:
            raise OSError(err, 'Worker read failed/oversize')
        return bytes(op.getbuffer())

    def retain_until_io_completed(self):
        """Fail-closed lifetime guard. Run only on the non-daemon native owner.

        A teardown error/timeout is already reported to the Supervisor. Do not
        close handles, release buffers, or enable another generation here.
        Deliberately keep the controller alive if terminal completion remains
        unobservable. No restart or new work is performed by this owner.
        """
        if self.pipe is None:
            # A populated op at this point would violate the ownership
            # invariant. Keep objects pinned; no status can be proven.
            while any(getattr(self, name) is not None for name in IO_NAMES):
                time.sleep(.1)
            return
        for name in IO_NAMES:
            op = getattr(self, name)
            if op is not None:
                try:
                    op.cancel()
                except Exception:
                    pass  # Cancellation success or failure alone proves nothing.
        while any(getattr(self, name) is not None for name in IO_NAMES):
            for name in IO_NAMES:
                if getattr(self, name) is not None:
                    try:
                        self._finish(name)
                    except Exception:
                        pass  # Unknown native observation must retain storage.
            if any(getattr(self, name) is not None for name in IO_NAMES):
                time.sleep(.1)

    def reap(self, deadline):
        # Terminate the original job and, if ownership was unverified, the
        # original process separately. A successful request is not proof.
        p = self.proc
        if p and p.info.process and not self.verified:
            p.kill()
        if self.job and not self.k.TerminateJobObject(self.job, 1):
            raise win_error('Worker TerminateJobObject')
        for name in IO_NAMES:
            op = getattr(self, name)
            if op is not None:
                op.cancel()
        while True:
            pending = False
            for name in IO_NAMES:
                if getattr(self, name) is not None and self._finish(name) is None:
                    pending = True
            info = Accounting()
            if self.job and not self.k.QueryInformationJobObject(
                    self.job, 1, C.byref(info), C.sizeof(info), None):
                raise win_error('Worker QueryInformationJobObject')
            if not pending and not info.ActiveProcesses and (
                    not p or not p.info.process or p.poll() is not None):
                break
            if time.monotonic_ns() >= deadline:
                raise TimeoutError('Worker cleanup unconfirmed')
            time.sleep(.01)
        self._close('child')
        self._close('pipe')
        if p:
            p.release_handles()
        if self.job:
            if not self.k.CloseHandle(self.job):
                raise win_error('Worker CloseHandle(Job)')
            self.job = None
