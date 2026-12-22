"""Supervisor-facing, bounded, one-generation telemetry coordination."""
import queue
import threading
import time
import uuid

from policy import HOST_FIELDS, GPU_FIELDS
from telemetry_wire import identity, encode, decode, check, EpochMap
from telemetry_native import NativeWorker

QUERY_NS = 1_500_000_000
START_NS = 5_000_000_000
REAP_NS = 5_000_000_000
BACKOFF_NS = 250_000_000
PENDING = object()


class TelemetryFault(RuntimeError):
    pass


class Generation:
    """The coordinator owns native operations; no driver in the Supervisor."""
    def __init__(self, session, number, gpu, profile, factory):
        self.session, self.number = session, number
        self.requests = queue.Queue(1)
        self.responses = queue.Queue(1)
        self.stop = threading.Event()
        self.done = threading.Event()
        self.fault = None
        self.clean = False
        self.ready = False
        self.inflight = False
        self.sequence = 0
        self.native = factory()
        # The native owner cannot be a daemon: interpreter shutdown may
        # free an OVERLAPPED buffer even though cancellation has not completed.
        self._native_lifetime = isinstance(self.native, NativeWorker)
        self.thread = threading.Thread(target=self._run, args=(gpu, profile),
                                       daemon=not self._native_lifetime)
        self.start_attempted = False

    def start(self):
        # The controller must already hold this generation. An interruption
        # from Thread.start is not proof that the native thread did not start.
        if self.start_attempted:
            raise RuntimeError('telemetry generation already started or uncertain')
        self.start_attempted = True
        self.thread.start()

    def _receive(self):
        while not self.stop.is_set():
            data = self.native.receive()
            if data is not None:
                return data
            if not self.native.alive():
                raise TelemetryFault('Worker exited')
            self.stop.wait(.005)
        return None

    def _run(self, gpu, profile):
        try:
            if self.stop.is_set():
                return
            self.native.open(self.session, self.number, gpu, profile)
            data = self._receive()
            if data is not None:
                check(decode(data), dict(identity(self.session, self.number, 0), kind='ready'), ())
                self.ready = True
            while not self.stop.is_set():
                try:
                    request = self.requests.get_nowait()
                except queue.Empty:
                    if not self.native.alive():
                        raise TelemetryFault('Worker exited')
                    self.stop.wait(.005)
                    continue
                self.inflight = True
                self.sequence += 1
                self.native.send(request)
                data = self._receive()
                if data is not None:
                    self.inflight = False
                    self.responses.put_nowait(data)
        except Exception as error:
            self.fault = str(error)
            # Let the owner decide when to reap; runtime application cleanup
            # must not wait for this thread or for termination.
            self.stop.wait()
        finally:
            try:
                # An optional graceful shutdown only when idle; never wait
                # indefinitely for nvmlShutdown. Forced Job teardown follows.
                try:
                    if self.ready and not self.inflight and not self.fault and self.native.alive():
                        self.native.send(encode(dict(identity(self.session, self.number,
                                                              self.sequence + 1), kind='close')))
                        grace = time.monotonic_ns() + 100_000_000
                        while self.native.alive() and time.monotonic_ns() < grace:
                            time.sleep(.005)
                except Exception:
                    pass  # still require independently verified forced cleanup
                self.native.reap(time.monotonic_ns() + REAP_NS)
                self.clean = True
            except Exception as error:
                self.fault = 'cleanup: ' + str(error)
            finally:
                # done reports the cleanup outcome within the Supervisor
                # protocol; it does not establish native thread exit.
                self.done.set()
                if self._native_lifetime and not self.clean:
                    self.native.retain_until_io_completed()


class IsolatedSensors:
    def __init__(self, gpu, profile=None, *, clock_ns=time.monotonic_ns,
                 factory=NativeWorker, generation_factory=Generation,
                 query_ns=QUERY_NS, start_ns=START_NS, allow_recovery=True):
        self.gpu, self.profile = gpu, profile
        self.required = HOST_FIELDS + (GPU_FIELDS if gpu else ())
        self.clock_ns, self.factory = clock_ns, factory
        self.generation_factory = generation_factory
        self.query_ns, self.start_ns = query_ns, start_ns
        self.allow_recovery = allow_recovery
        self.session = uuid.uuid4().hex
        self.generation = None
        self.number = self.request = 0
        self.sent = self.deadline = None
        self.start_deadline = self.retry_at = None
        self.epochs = EpochMap()
        self.invalid = False
        self.active = False

    def _fault(self, reason):
        self.invalid = True
        raise TelemetryFault(reason)

    def recover(self):
        """Admission only; do not open again before verified old cleanup."""
        if (not self.allow_recovery or self.active or self.number >= 3 or not self.generation or
                (self.generation.done.is_set() and not self.generation.clean)):
            return False
        self.generation.stop.set()
        # A replacement Worker cannot inherit a clock qualification after
        # transport failure: an undelivered contradiction may have occurred.
        self.profile = None
        self.retry_at = self.clock_ns() + BACKOFF_NS
        return True

    def _start(self, stage_deadline):
        now = self.clock_ns()
        if self.active:
            self._fault('cannot start Worker during application')
        if self.generation:
            if not self.generation.done.is_set():
                return False
            if not self.generation.clean:
                self._fault('old Worker cleanup unconfirmed')
            if now < self.retry_at:
                return False
        self.number += 1
        self.request = 0
        self.sent = self.deadline = None
        self.invalid = False
        self.start_deadline = min(stage_deadline, now + self.start_ns)
        self.generation = self.generation_factory(
            self.session, self.number, self.gpu, self.profile, self.factory)
        # Production Generation construction is inert. Existing injected
        # fixture generations need not implement an explicit start method.
        start = getattr(self.generation, 'start', None)
        if start is not None:
            try:
                start()
            except BaseException:
                self.invalid = True
                self.generation.stop.set()
                raise

        return True

    def step(self, stage_deadline):
        now = self.clock_ns()
        if now >= stage_deadline:
            return PENDING  # caller's stage deadline has priority
        if self.generation is None or self.retry_at is not None:
            if not self._start(stage_deadline):
                return PENDING
            self.retry_at = None
        g = self.generation
        if self.invalid or g.fault is not None or g.done.is_set():
            self._fault('Worker unavailable')
        if self.start_deadline is not None:
            if now >= self.start_deadline:
                self._fault('Worker initialization timeout')
            if not g.ready:
                return PENDING
            self.start_deadline = None
        if self.sent is None:
            self.request += 1
            self.sent = now
            self.deadline = min(stage_deadline, now + self.query_ns)
            try:
                g.requests.put_nowait(encode(dict(identity(self.session, self.number, self.request),
                                                   kind='sample', deadline=self.deadline)))
            except (queue.Full, ValueError):
                self._fault('Worker request backpressure')
            return PENDING
        if now >= self.deadline:
            self._fault('Worker query timeout')
        try:
            data = g.responses.get_nowait()
        except queue.Empty:
            return PENDING
        try:
            snapshot = self.epochs.rebuild(decode(data),
                identity(self.session, self.number, self.request),
                self.required, self.clock_ns(), self.sent)
        except Exception as error:
            self._fault('invalid Worker sample: ' + str(error))
        if self.clock_ns() >= stage_deadline:
            return PENDING
        if self.clock_ns() >= self.deadline:
            self._fault('late Worker sample')
        self.sent = self.deadline = None
        return snapshot

    def delay_ns(self, stage_deadline):
        now = self.clock_ns()
        deadlines = [stage_deadline, now + 10_000_000]
        if self.deadline is not None:
            deadlines.append(self.deadline)
        elif self.start_deadline is not None and self.retry_at is None:
            deadlines.append(self.start_deadline)
        return max(0, min(deadlines) - now)

    def authorize(self):
        g = self.generation
        if self.invalid or not g or not g.ready or g.fault is not None or g.done.is_set():
            self._fault('Worker evidence revoked')
        self.active = True

    def close(self):
        """Only after managed application cleanup. Never join or wait on IPC."""
        if self.generation is None:
            return True
        self.invalid = True
        g = self.generation
        g.stop.set()
        if getattr(g, 'start_attempted', True) is False:
            return True  # no native thread was launched through this generation
        end = time.monotonic_ns() + REAP_NS
        while not g.done.is_set() and time.monotonic_ns() < end:
            time.sleep(.01)
        return g.done.is_set() and g.clean
