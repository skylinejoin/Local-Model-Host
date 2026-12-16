"""Independent Win32 inspection: no PID-based termination."""
import ctypes as C
from ctypes import wintypes as W


class JobPidList(C.Structure):
    _fields_ = [("assigned", W.DWORD), ("count", W.DWORD), ("pids", C.c_size_t * 32)]


class ProcessEntry(C.Structure):
    _fields_ = [
        ("size", W.DWORD), ("usage", W.DWORD), ("pid", W.DWORD), ("heap", C.c_size_t),
        ("module", W.DWORD), ("threads", W.DWORD), ("ppid", W.DWORD),
        ("priority", W.LONG), ("flags", W.DWORD), ("name", W.WCHAR * 260),
    ]


class ProcessHandle:
    def __init__(self, native, pid, job):
        self.native, self.pid = native, pid
        k = native.k
        self.handle = k.OpenProcess(0x1000 | 0x100000, False, pid)  # query limited + synchronize
        if not self.handle:
            raise C.WinError(C.get_last_error())
        try:
            actual_pid = k.GetProcessId(self.handle)
            if not actual_pid:
                raise C.WinError(C.get_last_error())
            if actual_pid != pid:
                raise RuntimeError(f"process handle resolves to {actual_pid}, expected {pid}")
            self.verify_live_membership(job)
            created, exited, kernel, user = (W.FILETIME() for _ in range(4))
            if not k.GetProcessTimes(self.handle, *map(C.byref, (created, exited, kernel, user))):
                raise C.WinError(C.get_last_error())
            self.created_filetime = (created.dwHighDateTime << 32) | created.dwLowDateTime
            image = C.create_unicode_buffer(32768)
            size = W.DWORD(len(image))
            if not k.QueryFullProcessImageNameW(self.handle, 0, image, C.byref(size)):
                raise C.WinError(C.get_last_error())
            self.exe = image.value
            self.ppid = native.parent_pid(pid)
            self.verify_live_membership(job)
        except BaseException:
            self.close()
            raise

    def verify_live_membership(self, job):
        belongs = W.BOOL()
        if self.exited():
            raise ProcessLookupError(f"PID {self.pid} exited before Job membership verification")
        if not self.native.k.IsProcessInJob(self.handle, job, C.byref(belongs)):
            raise C.WinError(C.get_last_error())
        if not belongs.value:
            raise RuntimeError(f"PID {self.pid} does not belong to the target Job")
        if self.exited():
            raise ProcessLookupError(f"PID {self.pid} exited during Job membership verification")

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
            ("GetProcessId", [W.HANDLE], W.DWORD),
            ("QueryFullProcessImageNameW", [W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)], W.BOOL),
            ("CreateToolhelp32Snapshot", [W.DWORD, W.DWORD], W.HANDLE),
            ("Process32FirstW", [W.HANDLE, C.POINTER(ProcessEntry)], W.BOOL),
            ("Process32NextW", [W.HANDLE, C.POINTER(ProcessEntry)], W.BOOL),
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

    def parent_pid(self, pid):
        snapshot = self.k.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if snapshot == C.c_void_p(-1).value:
            raise C.WinError(C.get_last_error())
        try:
            entry = ProcessEntry()
            entry.size = C.sizeof(entry)
            ok = self.k.Process32FirstW(snapshot, C.byref(entry))
            while ok:
                if entry.pid == pid:
                    return entry.ppid
                ok = self.k.Process32NextW(snapshot, C.byref(entry))
            error = C.get_last_error()
            if error != 18:  # ERROR_NO_MORE_FILES
                raise C.WinError(error)
            raise ProcessLookupError(f"PID {pid} absent from live Toolhelp snapshot")
        finally:
            if not self.k.CloseHandle(snapshot):
                raise C.WinError(C.get_last_error())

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
