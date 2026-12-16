"""Independent Win32 inspection: no PID-based termination."""
import ctypes as C
from ctypes import wintypes as W


class JobPidList(C.Structure):
    _fields_ = [("assigned", W.DWORD), ("count", W.DWORD), ("pids", C.c_size_t * 32)]


class ProcessHandle:
    def __init__(self, native, pid, job):
        self.native, self.pid = native, pid
        k = native.k
        self.handle = k.OpenProcess(0x1000 | 0x100000, False, pid)  # query limited + synchronize
        if not self.handle:
            raise C.WinError(C.get_last_error())
        try:
            belongs = W.BOOL()
            if not k.IsProcessInJob(self.handle, job, C.byref(belongs)):
                raise C.WinError(C.get_last_error())
            if not belongs.value:
                raise RuntimeError(f"PID {pid} does not belong to the test Job")
            created, exited, kernel, user = (W.FILETIME() for _ in range(4))
            if not k.GetProcessTimes(self.handle, *map(C.byref, (created, exited, kernel, user))):
                raise C.WinError(C.get_last_error())
            self.created_filetime = (created.dwHighDateTime << 32) | created.dwLowDateTime
        except BaseException:
            self.close()
            raise

    def exited(self, wait_ms=0):
        status = self.native.k.WaitForSingleObject(self.handle, wait_ms)
        if status not in (0, 258):
            raise C.WinError(C.get_last_error())
        return status == 0

    def close(self):
        if not self.native.k.CloseHandle(self.handle):
            raise C.WinError(C.get_last_error())


class Native:
    def __init__(self):
        self.k = C.WinDLL("kernel32", use_last_error=True)
        for name, args, ret in (
            ("OpenProcess", [W.DWORD, W.BOOL, W.DWORD], W.HANDLE),
            ("IsProcessInJob", [W.HANDLE, W.HANDLE, C.POINTER(W.BOOL)], W.BOOL),
            ("GetProcessTimes", [W.HANDLE, *([C.POINTER(W.FILETIME)] * 4)], W.BOOL),
            ("WaitForSingleObject", [W.HANDLE, W.DWORD], W.DWORD),
            ("CloseHandle", [W.HANDLE], W.BOOL),
            ("GetHandleInformation", [W.HANDLE, C.POINTER(W.DWORD)], W.BOOL),
            ("QueryInformationJobObject",
             [W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.POINTER(W.DWORD)], W.BOOL),
        ):
            fn = getattr(self.k, name)
            fn.argtypes, fn.restype = args, ret

    def pids(self, job):
        info = JobPidList()
        if not self.k.QueryInformationJobObject(job, 3, C.byref(info), C.sizeof(info), None):
            raise C.WinError(C.get_last_error())
        if info.assigned != info.count or info.count > len(info.pids):
            raise RuntimeError(f"incomplete Job PID list ({info.assigned}/{info.count})")
        return sorted(info.pids[:info.count])

    def handle_invalid(self, handle):
        flags = W.DWORD()
        return not self.k.GetHandleInformation(handle, C.byref(flags)) and C.get_last_error() == 6
