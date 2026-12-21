"""Defensive portable tests. These mocks perform no Win32 I/O, load or processes."""
import threading
import time
import unittest
from unittest.mock import Mock, patch

from telemetry_isolation import Generation, IsolatedSensors
from telemetry_native import NativeWorker


class NativeOwnership(unittest.TestCase):
    def test_cancellation_is_not_completion_and_unknown_is_not_terminal(self):
        n = NativeWorker()
        n.pipe = 1
        incomplete = OSError('unclassified observation')
        incomplete.winerror = 6
        n.read_op = operation = Mock()
        operation.GetOverlappedResult.side_effect = [(0, 996), incomplete, (0, 995)]
        with patch('telemetry_native.time.sleep') as sleep:
            n.retain_until_io_completed()
        operation.cancel.assert_called_once()
        self.assertEqual(operation.GetOverlappedResult.call_count, 3)
        self.assertIsNone(n.read_op)
        self.assertEqual(n.pipe, 1)
        self.assertEqual(sleep.call_count, 2)

    def test_failed_cancel_keeps_storage_until_terminal_query(self):
        n = NativeWorker()
        n.pipe = 1
        n.read_op = read = Mock()
        n.write_op = write = Mock()
        read.cancel.side_effect = OSError('injected cancel error')
        read.GetOverlappedResult.side_effect = [(0, 997), (0, 995)]
        write.GetOverlappedResult.return_value = (4, 0)
        with patch('telemetry_native.time.sleep'):
            n.retain_until_io_completed()
        self.assertIsNone(n.read_op)
        self.assertIsNone(n.write_op)
        self.assertEqual(read.GetOverlappedResult.call_count, 2)
        self.assertEqual(write.GetOverlappedResult.call_count, 1)

    def test_native_owner_outlives_failed_completion_notification(self):
        terminal = threading.Event()
        entered_poll = threading.Event()

        class MockNative(NativeWorker):
            def open(self, *args):
                self.pipe = 1
                self.read_op = Mock()
                def poll(wait):
                    entered_poll.set()
                    return 0, 995 if terminal.is_set() else 996
                self.read_op.GetOverlappedResult.side_effect = poll

            def receive(self):
                raise RuntimeError('fake IO state')

            def reap(self, deadline):
                raise TimeoutError('fake unresolved cleanup')

        g = Generation('mock', 1, None, None, MockNative)
        g.start()
        try:
            g.stop.set()
            self.assertTrue(g.done.wait(1))
            self.assertTrue(entered_poll.wait(1))
            self.assertFalse(g.clean)
            self.assertFalse(g.thread.daemon)
            self.assertTrue(g.thread.is_alive())
            self.assertIsNotNone(g.native.read_op)
        finally:
            terminal.set()
            g.thread.join(1)
        self.assertFalse(g.thread.is_alive())
        self.assertIsNone(g.native.read_op)
        self.assertFalse(g.clean)  # late drain is not retroactive cleanup success

    def test_absent_operation_does_not_pin_native_owner(self):
        class MockNative(NativeWorker):
            def open(self, *args):
                raise RuntimeError('fake pre-pipe init error')

            def reap(self, deadline):
                raise OSError('fake teardown error before an operation exists')

        g = Generation('mock', 1, None, None, MockNative)
        g.start()
        g.stop.set()
        self.assertTrue(g.done.wait(1))
        g.thread.join(1)
        self.assertFalse(g.thread.is_alive())
        self.assertFalse(g.clean)

    def test_interrupt_after_start_retains_published_generation_and_signals_stop(self):
        released = threading.Event()
        owner_entered = threading.Event()

        class Native(NativeWorker):
            def open(self, *args):
                owner_entered.set()
                released.wait(2)
            def reap(self, deadline):
                pass

        sensor = IsolatedSensors(None, factory=Native)
        start = Generation.start
        def start_then_interrupt(g):
            self.assertIs(sensor.generation, g)
            start(g)
            self.assertTrue(owner_entered.wait(1))
            raise KeyboardInterrupt

        try:
            with patch.object(Generation, 'start', start_then_interrupt):
                with self.assertRaises(KeyboardInterrupt):
                    sensor.step(time.monotonic_ns() + 1_000_000_000)
            g = sensor.generation
            self.assertIsNotNone(g)
            self.assertTrue(g.start_attempted)
            self.assertTrue(g.stop.is_set())
            with patch('telemetry_isolation.REAP_NS', 5_000_000):
                self.assertFalse(sensor.close())
        finally:
            released.set()
            if sensor.generation is not None and sensor.generation.thread.ident is not None:
                sensor.generation.thread.join(1)
        self.assertTrue(sensor.generation.clean)

    def test_published_inert_generation_may_close_without_launch(self):
        class Native(NativeWorker):
            def open(self, *args):
                raise AssertionError('must be inert')
        sensor = IsolatedSensors(None, factory=Native)
        sensor.generation = Generation('mock', 1, None, None, Native)
        self.assertFalse(sensor.generation.start_attempted)
        self.assertTrue(sensor.close())
        self.assertIsNone(sensor.generation.thread.ident)

    def test_uncertain_thread_start_never_returns_clean_without_terminal_report(self):
        sensor = IsolatedSensors(None, factory=NativeWorker)
        with patch('threading.Thread.start', side_effect=RuntimeError('simulated uncertain start')):
            with self.assertRaises(RuntimeError):
                sensor.step(time.monotonic_ns() + 1_000_000_000)
        self.assertIsNotNone(sensor.generation)
        self.assertTrue(sensor.generation.start_attempted)
        self.assertTrue(sensor.generation.stop.is_set())
        with patch('telemetry_isolation.REAP_NS', 5_000_000):
            self.assertFalse(sensor.close())


if __name__ == '__main__':
    unittest.main()
