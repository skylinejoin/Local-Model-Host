"""Narrow Windows Gate launcher. Never create a runnable Gate outside its Job."""
import ctypes as C
from contextlib import ExitStack
import math
import os
import subprocess

DWORD = C.c_uint32
BOOL = C.c_int32
WORD = C.c_uint16
HANDLE = C.c_void_p
SIZE_T = C.c_size_t
PTR = C.c_void_p

JOB_LIST = 0x0002000D
HANDLE_LIST = 0x00020002
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
CREATE_SUSPENDED = 0x00000004
CREATE_UNICODE_ENVIRONMENT = 0x00000400
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
STARTF_USESTDHANDLES = 0x00000100
DUPLICATE_SAME_ACCESS = 2
WAIT_OBJECT_0, WAIT_TIMEOUT = 0, 258
INVALID_HANDLE = HANDLE(-1).value


class StartupInfo(C.Structure):
    _fields_ = [
        ('cb', DWORD), ('reserved', C.c_wchar_p), ('desktop', C.c_wchar_p),
        ('title', C.c_wchar_p), ('x', DWORD), ('y', DWORD), ('x_size', DWORD),
        ('y_size', DWORD), ('x_chars', DWORD), ('y_chars', DWORD),
        ('fill', DWORD), ('flags', DWORD), ('show', WORD), ('reserved_size', WORD),
        ('reserved_bytes', PTR), ('stdin', HANDLE), ('stdout', HANDLE),
        ('stderr', HANDLE),
    ]


class StartupInfoEx(C.Structure):
    _fields_ = [('startup', StartupInfo), ('attributes', PTR)]


class ProcessInformation(C.Structure):
    _fields_ = [('process', HANDLE), ('thread', HANDLE), ('pid', DWORD), ('tid', DWORD)]


def bind(k):
    for name, args, result in (
        ('InitializeProcThreadAttributeList', [PTR, DWORD, DWORD, C.POINTER(SIZE_T)], BOOL),
        ('UpdateProcThreadAttribute', [PTR, DWORD, SIZE_T, PTR, SIZE_T, PTR, PTR], BOOL),
        ('DeleteProcThreadAttributeList', [PTR], None),
        ('CreateProcessW', [C.c_wchar_p, C.POINTER(C.c_wchar), PTR, PTR, BOOL, DWORD,
                            PTR, C.c_wchar_p, C.POINTER(StartupInfoEx),
                            C.POINTER(ProcessInformation)], BOOL),
        ('GetCurrentProcess', [], HANDLE),
        ('GetStdHandle', [DWORD], HANDLE),
        ('DuplicateHandle', [HANDLE, HANDLE, HANDLE, C.POINTER(HANDLE), DWORD, BOOL, DWORD], BOOL),
        ('IsProcessInJob', [HANDLE, HANDLE, C.POINTER(BOOL)], BOOL),
        ('ResumeThread', [HANDLE], DWORD),
        ('WaitForSingleObject', [HANDLE, DWORD], DWORD),
        ('GetExitCodeProcess', [HANDLE, C.POINTER(DWORD)], BOOL),
        ('TerminateProcess', [HANDLE, C.c_uint], BOOL),
    ):
        fn = getattr(k, name)
        fn.argtypes, fn.restype = args, result


def win_error(stage):
    code = C.get_last_error()
    error = C.WinError(code)
    return OSError(code, f'{stage}: {error.strerror}', None, code)


def env_block(env):
    if env is None:
        return None
    entries = []
    for key, value in env.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise TypeError('Windows environment keys and values must be strings')
        if not key or '=' in key[1:] or '\0' in key or '\0' in value:
            raise ValueError('invalid Windows environment entry')
        entries.append((key, value))
    block = '\0'.join(f'{key}={value}' for key, value in
                      sorted(entries, key=lambda pair: pair[0].upper())) + '\0\0'
    return C.create_unicode_buffer(block, len(block))


class GateOwnershipError(RuntimeError):
    """The new Gate could not be verified or safely resumed."""


class GateProcess:
    """WindowsJob owns this object before CreateProcessW can populate its handles."""

    def __init__(self, k, error=win_error):
        self.k, self.error = k, error
        self.info = ProcessInformation()
        self.stdin = None
        self.aux = []
        self.returncode = None
        self.resumed = False

    @property
    def pid(self):
        return self.info.pid

    def _close_slot(self, name):
        value = getattr(self.info, name)
        if value:
            if not self.k.CloseHandle(value):
                raise self.error(f'CloseHandle(Gate {name})')
            setattr(self.info, name, None)

    def _duplicate(self, handle):
        current = self.k.GetCurrentProcess()
        duplicate = HANDLE()
        if not self.k.DuplicateHandle(current, handle, current, C.byref(duplicate),
                                      0, True, DUPLICATE_SAME_ACCESS):
            raise self.error('DuplicateHandle(Gate child handle)')
        self.aux.append(duplicate.value)
        return duplicate.value

    def _close_aux(self):
        errors = []
        for handle in tuple(self.aux):
            if self.k.CloseHandle(handle):
                self.aux.remove(handle)
            else:
                errors.append(self.error('CloseHandle(Gate child handle)'))
        if errors:
            raise ExceptionGroup('Gate child handle cleanup', errors)

    def _std(self, slot, get_handle):
        handle = self.k.GetStdHandle(slot & 0xFFFFFFFF)
        if handle and handle != INVALID_HANDLE:
            return self._duplicate(handle)
        fd = os.open(os.devnull, os.O_WRONLY | os.O_BINARY)
        try:
            return self._duplicate(get_handle(fd))
        finally:
            os.close(fd)

    def _create(self, job, argv, handles, env):
        if not os.path.isabs(argv[0]) or any('\0' in item for item in argv):
            raise ValueError('Gate requires a full image path and NUL-free arguments')
        command = C.create_unicode_buffer(subprocess.list2cmdline(argv))
        block = env_block(env)
        k = self.k
        size = SIZE_T()
        if k.InitializeProcThreadAttributeList(None, 2, 0, C.byref(size)) or not size.value:
            raise self.error('InitializeProcThreadAttributeList(size)')
        # Heap-like, pointer-aligned storage for the native opaque attribute list.
        buf = (SIZE_T * ((size.value + C.sizeof(SIZE_T) - 1) // C.sizeof(SIZE_T)))()
        if not k.InitializeProcThreadAttributeList(buf, 2, 0, C.byref(size)):
            raise self.error('InitializeProcThreadAttributeList(init)')
        jobs = (HANDLE * 1)(job)
        inherit = (HANDLE * len(handles))(*handles)
        try:
            for key, values in ((JOB_LIST, jobs), (HANDLE_LIST, inherit)):
                if not k.UpdateProcThreadAttribute(buf, 0, key, values, C.sizeof(values), None, None):
                    raise self.error(f'UpdateProcThreadAttribute({key:#x})')
            info = StartupInfoEx()
            info.startup.cb = C.sizeof(info)
            info.startup.flags = STARTF_USESTDHANDLES
            info.startup.stdin, info.startup.stdout, info.startup.stderr = handles[:3]
            info.attributes = C.cast(buf, PTR)
            flags = (BELOW_NORMAL_PRIORITY_CLASS | CREATE_SUSPENDED |
                     EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT)
            if not k.CreateProcessW(argv[0], command, None, None, True, flags,
                                    block, None, C.byref(info), C.byref(self.info)):
                raise self.error('CreateProcessW(Gate JOB_LIST)')
        finally:
            k.DeleteProcThreadAttributeList(buf)

    def open(self, job, make_argv, env):
        import msvcrt

        # Anonymous pipes from os.pipe() are non-inheritable. Only short-lived
        # inheritable duplicates of the child ends enter the native whitelist.
        with ExitStack() as fds:
            child_go, parent_go = os.pipe()
            for fd in (child_go, parent_go):
                fds.callback(os.close, fd)
            parent_ack, child_ack = os.pipe()
            for fd in (parent_ack, child_ack):
                fds.callback(os.close, fd)
            get = msvcrt.get_osfhandle
            try:
                go = self._duplicate(get(child_go))
                ack = self._duplicate(get(child_ack))
                stdout, stderr = self._std(-11, get), self._std(-12, get)
                self._create(job, make_argv(ack), (go, stdout, stderr, ack), env)
            finally:
                # If this fails, the owning WindowsJob still has all original
                # process/thread handles and outstanding duplicates for cleanup.
                self._close_aux()
            self.stdin = self._stream(parent_go, 'wb')
            return self._stream(parent_ack, 'rb')

    @staticmethod
    def _stream(fd, mode):
        copy = os.dup(fd)
        try:
            return os.fdopen(copy, mode, buffering=0)
        except BaseException:
            os.close(copy)
            raise

    def verify_job(self, job):
        belongs = BOOL()
        if not self.k.IsProcessInJob(self.info.process, job, C.byref(belongs)):
            raise self.error('IsProcessInJob(Gate, target Job)')
        if not belongs.value:
            raise GateOwnershipError('Gate is not a member of the target Job')

    def resume(self):
        previous = self.k.ResumeThread(self.info.thread)
        if previous == 0xFFFFFFFF:
            raise self.error('ResumeThread(Gate)')
        if previous != 1:
            raise GateOwnershipError(f'Gate ResumeThread expected suspend count 1, got {previous}')
        self.resumed = True
        self._close_slot('thread')

    def wait(self, timeout=None):
        if not self.info.process or self.returncode is not None:
            return self.returncode
        ms = 0xFFFFFFFF if timeout is None else min(0xFFFFFFFE, math.ceil(max(0, timeout) * 1000))
        result = self.k.WaitForSingleObject(self.info.process, ms)
        if result == WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired('Gate', timeout)
        if result != WAIT_OBJECT_0:
            raise self.error('WaitForSingleObject(Gate)')
        code = DWORD()
        if not self.k.GetExitCodeProcess(self.info.process, C.byref(code)):
            raise self.error('GetExitCodeProcess(Gate)')
        self.returncode = code.value
        return self.returncode

    def poll(self):
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def kill(self):
        if (self.info.process and self.poll() is None
                and not self.k.TerminateProcess(self.info.process, 1)):
            error = self.error('TerminateProcess(Gate)')
            if self.poll() is None:
                raise error

    def release_handles(self):
        errors = []
        for close in (self._close_aux, lambda: self._close_slot('thread'),
                      lambda: self._close_slot('process')):
            try:
                close()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise ExceptionGroup('Gate handle cleanup', errors)
