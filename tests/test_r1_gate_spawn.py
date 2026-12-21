"""Linux-runnable tests of Win32 call contracts and Gate failure ordering."""
import ctypes as C
import io
import os
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from windows_job import CleanupError, WindowsJob, close_job
import win32_gate_spawn as w


def set_value(pointer, kind, value):
    C.cast(pointer, C.POINTER(kind))[0] = value


class FakeKernel:
    def __init__(self):
        self.calls = []
        self.attrs = {}
        self.fail = None
        self.belongs = True
        self.resume_count = 1
        self.suspend_wait = True
        self.closed = []
        self.duplicated = []
        self.info = None

    def InitializeProcThreadAttributeList(self, buf, count, flags, size):
        self.calls.append('size' if buf is None else 'init')
        if self.fail == 'size':
            return False
        set_value(size, w.SIZE_T, 224)
        return buf is not None and self.fail != 'init'

    def UpdateProcThreadAttribute(self, buf, flags, kind, values, size, *rest):
        self.attrs[kind] = (size, tuple(values))
        return self.fail != kind

    def DeleteProcThreadAttributeList(self, buf):
        self.calls.append('delete_attrs')

    def CreateProcessW(self, image, command, proc_sa, thread_sa, inherit, flags,
                       environment, cwd, info, result):
        self.calls.append('create')
        si = info._obj
        text = ''.join(environment) if environment is not None else None
        self.info = (image, command.value, inherit, flags, si.startup.cb,
                     si.startup.stdin, si.startup.stdout, si.startup.stderr, text)
        if self.fail == 'create':
            return False
        result._obj.process, result._obj.thread, result._obj.pid = 500, 501, 91
        return True

    def IsProcessInJob(self, process, job, result):
        self.calls.append(('check', process, job))
        set_value(result, w.BOOL, self.belongs)
        return self.fail != 'membership'

    def ResumeThread(self, thread):
        self.calls.append(('resume', thread))
        return self.resume_count

    def WaitForSingleObject(self, process, timeout):
        self.calls.append(('wait', process, timeout))
        return w.WAIT_TIMEOUT if self.suspend_wait else w.WAIT_OBJECT_0

    def GetExitCodeProcess(self, process, result):
        set_value(result, w.DWORD, 125)
        return True

    def TerminateProcess(self, process, status):
        self.calls.append(('kill', process))
        if self.fail == 'kill':
            return False
        self.suspend_wait = False
        return True

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return self.fail != ('close', handle)

    def GetCurrentProcess(self):
        return -1

    def GetStdHandle(self, slot):
        return {0xFFFFFFF5: 150, 0xFFFFFFF4: 151}[slot]

    def DuplicateHandle(self, source, handle, target, child, access, inherit, flags):
        if self.fail == 'duplicate' and len(self.duplicated) == 1:
            return False
        self.duplicated.append((handle, inherit, flags))
        set_value(child, w.HANDLE, 70 + len(self.duplicated))
        return True


class R1Mocks(unittest.TestCase):
    def setUp(self):
        self.k = FakeKernel()
        self.p = w.GateProcess(self.k, lambda stage: OSError(stage))
        self.argv = [os.path.abspath('Gate launcher'), '-I', 'with space', 'x"中文']
        self.handles = (61, 62, 63, 64)

    def spawn(self):
        self.p._create(15, self.argv, self.handles, {'z': '后', 'A': '前'})

    def test_layout_and_job_handle_whitelists(self):
        self.spawn()
        flagset = (w.EXTENDED_STARTUPINFO_PRESENT | w.CREATE_UNICODE_ENVIRONMENT |
                   w.CREATE_SUSPENDED | w.BELOW_NORMAL_PRIORITY_CLASS)
        self.assertEqual(self.k.attrs, {w.JOB_LIST: (C.sizeof(w.HANDLE), (15,)),
                                        w.HANDLE_LIST: (4 * C.sizeof(w.HANDLE), self.handles)})
        self.assertEqual(self.k.info, (self.argv[0], subprocess.list2cmdline(self.argv), True,
                                     flagset, C.sizeof(w.StartupInfoEx), 61, 62, 63, 'A=前\0z=后\0\0'))
        # ctypes on non-Windows models the handle/scalar layout, not WCHAR width.
        self.assertEqual(C.sizeof(w.StartupInfoEx), 112 if C.sizeof(w.HANDLE) == 8 else 72)
        self.assertEqual(self.k.calls, ['size', 'init', 'create', 'delete_attrs'])

    def test_verified_before_resume_on_original_handles(self):
        self.spawn()
        self.p.verify_job(15)
        self.p.resume()
        self.assertEqual(self.k.calls[-2:], [('check', 500, 15), ('resume', 501)])
        self.assertEqual(self.k.closed, [501])
        self.assertTrue(self.p.resumed)

    def test_attribute_failures_never_create_and_delete_only_if_initialized(self):
        for failure in ('size', 'init', w.JOB_LIST, w.HANDLE_LIST, 'create'):
            with self.subTest(failure=failure):
                self.k = FakeKernel()
                self.p = w.GateProcess(self.k, lambda stage: OSError(stage))
                self.k.fail = failure
                with self.assertRaises(OSError):
                    self.spawn()
                self.assertEqual('create' in self.k.calls, failure == 'create')
                self.assertEqual('delete_attrs' in self.k.calls, failure not in ('size', 'init'))
                self.assertIsNone(self.p.info.process)

    def test_pipes_only_duplicate_child_ends_and_std_handles(self):
        with patch.dict(sys.modules, {'msvcrt': Mock(get_osfhandle=lambda fd: fd + 1000)}):
            ack = self.p.open(15, lambda handle: [*self.argv, str(handle)], None)
        with ack, self.p.stdin:
            self.assertTrue(all(x[1:] == (True, 2) for x in self.k.duplicated))
            self.assertEqual(self.k.attrs[w.HANDLE_LIST][1], (71, 73, 74, 72))
            self.assertEqual(self.k.closed, [71, 72, 73, 74])

    def test_missing_std_handles_are_valid_private_null_duplicates(self):
        for std_handle in (None, w.INVALID_HANDLE):
            with self.subTest(std_handle=std_handle):
                k = FakeKernel()
                k.GetStdHandle = Mock(return_value=std_handle)
                native = w.GateProcess(k, lambda stage: OSError(stage))
                with patch.object(os, 'O_BINARY', 0, create=True), patch.dict(
                        sys.modules, {'msvcrt': Mock(get_osfhandle=lambda fd: 1000 + fd)}):
                    ack = native.open(15, lambda _: self.argv, None)
                with ack, native.stdin:
                    self.assertEqual(k.attrs[w.HANDLE_LIST][1], (71, 73, 74, 72))
                    self.assertEqual(k.closed, [71, 72, 73, 74])
                    self.assertTrue(all(row[0] >= 1000 for row in k.duplicated))

    def test_stream_failure_preserves_native_handles_for_cleanup(self):
        with patch.dict(sys.modules, {'msvcrt': Mock(get_osfhandle=lambda fd: fd + 1000)}), patch.object(
                self.p, '_stream', side_effect=OSError('stream transfer failed')):
            with self.assertRaisesRegex(OSError, 'stream transfer failed'):
                self.p.open(15, lambda _: self.argv, None)
        self.assertEqual((self.p.info.process, self.p.info.thread), (500, 501))
        self.assertEqual(self.k.closed, [71, 72, 73, 74])
        self.assertNotIn(('resume', 501), self.k.calls)

    def test_partial_pipe_duplication_unwinds(self):
        self.k.fail = 'duplicate'
        with patch.dict(sys.modules, {'msvcrt': Mock(get_osfhandle=lambda fd: fd + 1000)}):
            with self.assertRaisesRegex(OSError, 'DuplicateHandle'):
                self.p.open(15, lambda _: self.argv, None)
        self.assertEqual(self.k.closed, [71])
        self.assertNotIn('create', self.k.calls)

    def test_verify_false_and_api_error(self):
        self.spawn()
        self.k.belongs = False
        with self.assertRaises(w.GateOwnershipError):
            self.p.verify_job(15)
        self.k.fail = 'membership'
        with self.assertRaisesRegex(OSError, 'IsProcessInJob'):
            self.p.verify_job(15)
        self.assertNotIn(('resume', 501), self.k.calls)

    def test_every_unexpected_resume_count_is_failure(self):
        self.spawn()
        for count in (0, 2, 0xFFFFFFFF):
            with self.subTest(count=count):
                self.k.resume_count = count
                with self.assertRaises((OSError, w.GateOwnershipError)):
                    self.p.resume()
                self.assertFalse(self.p.resumed)
                self.assertEqual(self.p.info.thread, 501)

    def test_publish_then_wait_and_release_by_handle(self):
        self.spawn()
        self.assertIsNone(self.p.poll())
        with self.assertRaises(subprocess.TimeoutExpired):
            self.p.wait(.0501)
        self.assertIn(('wait', 500, 51), self.k.calls)
        self.p.kill()
        self.assertEqual(self.p.wait(0), 125)
        self.p.release_handles()
        self.p.release_handles()
        self.assertEqual(self.k.closed, [501, 500])

    def test_close_retries_only_failed_handle(self):
        self.spawn()
        self.k.fail = ('close', 501)
        with self.assertRaises(ExceptionGroup):
            self.p.release_handles()
        self.assertIsNone(self.p.info.process)
        self.assertEqual(self.p.info.thread, 501)
        self.k.fail = None
        self.p.release_handles()
        self.assertEqual(self.k.closed, [501, 500, 501])

    def wired_job(self):
        job = WindowsJob.__new__(WindowsJob)
        job.handle, job.k, job.proc = 15, self.k, None
        job.epoch, job.start_used, job.assigned, job.startup = 'e', False, False, None
        job._reap_assigned = Mock()
        return job

    def test_missing_membership_never_authorizes_and_reaps_directly(self):
        job, authorize, ack = self.wired_job(), Mock(), io.BytesIO()
        self.spawn()
        self.k.belongs = False
        with patch.object(w.GateProcess, 'open', return_value=ack), patch(
                'windows_job.GateProcess', new=self.substitute_gate_class()):
            result = job.start(self.argv, None, before_release=authorize)
            self.assertEqual(result['status'], 'REJECTED')
            self.assertTrue(ack.closed)
            authorize.assert_not_called()
            job.close()
        job._reap_assigned.assert_called_once()
        self.assertIn(('kill', 500), self.k.calls)
        self.assertNotIn(('resume', 501), self.k.calls)
        self.assertIsNone(job.proc)

    def substitute_gate_class(self):
        info, error = self.p.info, self.p.error

        class AlreadyCreatedGate(w.GateProcess):
            def __init__(self, kernel):
                super().__init__(kernel, error)
                self.info = info

        return AlreadyCreatedGate

    def test_failed_cleanup_retains_owned_handles_and_one_shot(self):
        job, authorize = self.wired_job(), Mock()
        self.spawn()
        self.k.fail = 'kill'
        self.k.resume_count = 2
        with patch.object(w.GateProcess, 'open', return_value=io.BytesIO()), patch(
                'windows_job.GateProcess', new=self.substitute_gate_class()):
            result = job.start(self.argv, None, before_release=authorize)
            self.assertEqual(result['status'], 'REJECTED')
            with self.assertRaises(CleanupError):
                close_job(job)
            with self.assertRaisesRegex(RuntimeError, 'one-shot'):
                job.start(self.argv, None, before_release=authorize)
            self.assertEqual(job.proc.info.process, 500)
            self.k.fail = None
            job.close()
        self.assertIsNone(job.proc)
        authorize.assert_not_called()


if __name__ == '__main__':
    unittest.main()
