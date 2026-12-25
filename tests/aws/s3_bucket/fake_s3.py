"""
A stand-in for S3 and a clock, for the tests of ``S3Bucket.lock()``. Nothing here calls AWS.

- :class:`LockClock` is the one timeline of a test. Time moves only when the test's own thread says so, and the
  renewal threads of the locks are real threads that run one at a time, each when the timeline reaches its timer.
- :class:`FakeS3` keeps the objects of one bucket in memory, with what the lock relies on: the conditions of
  ``PutObject`` and ``DeleteObject``, ETags that are the MD5 of the content, and a clock of its own, in whole seconds.
- :class:`FakeS3Client` is one caller's client. A test scripts its failures with :class:`Fault`.
- :class:`Race` lets real threads try for one lock at the same moment.
"""

import hashlib
import io
import itertools
import random
import threading
import time
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any, Callable, ContextManager, Dict, List, Optional, Set, Type, Union

import botocore.session
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from botocore.response import StreamingBody

from infrahouse_core.aws.exceptions import IHS3LockTimeout
from tests.aws.conftest import FakeClock

BUCKET = "test-bucket"
ENDPOINT = "https://s3.test.invalid"

#: Seconds of real time a test waits for a renewal thread before it fails. No test gets near it unless it is broken.
STUCK_AFTER = 30
#: Seconds of the timeline after which a thread that was to end counts as one that never does.
FOREVER = 3600

S3_MODEL = botocore.session.get_session().get_service_model("s3")
OPERATIONS = {"put_object": "PutObject", "get_object": "GetObject", "delete_object": "DeleteObject"}


@dataclass
class _Parked:
    """A background thread that waits for the timeline: until ``wake_at``, or, with ``None``, until it is woken."""

    wake_at: Optional[float]
    order: int
    woken: bool = False


class LockClock(FakeClock):
    """
    The timeline of a test: the monotonic clock of the code under test, S3's clock, and every timer.

    Time moves only when the test's own thread calls :meth:`advance`, or when the code under test sleeps in that
    thread or joins a background thread. A background thread (a lock's renewal thread) that waits is parked: on its
    stop event, in a sleep, or inside a call to S3 that takes time. :meth:`advance` moves the time to each parked
    thread's timer in turn, wakes that one thread, and goes on only when it is parked again or has ended. So
    background threads never run while the test's thread does, or two at a time, and a test with threads is as
    repeatable as one without.
    """

    def __init__(self) -> None:
        super().__init__()
        self.threads: List[threading.Thread] = []
        self._changed = threading.Condition()
        self._parked: List[_Parked] = []
        self._running = 0
        self._order = itertools.count()
        self._over = False
        self._suspended = 0.0

    # --- Public properties ---

    @property
    def event_class(self) -> Type:
        """A ``threading.Event`` whose ``wait()`` is a timer on this timeline."""
        clock = self

        class Event:
            """The parts of ``threading.Event`` the lock uses."""

            def __init__(self) -> None:
                self._flag = False
                self._waiting: List[_Parked] = []

            def is_set(self) -> bool:
                """Whether ``set()`` was called."""
                return self._flag

            def set(self) -> None:
                """Set the event and wake the threads that wait for it."""
                with clock._changed:
                    self._flag = True
                    for entry in self._waiting:
                        clock._wake(entry)
                    self._waiting.clear()

            def wait(self, timeout: Optional[float] = None) -> bool:
                """Park the calling thread until the event is set or the timeline has moved by ``timeout``."""
                with clock._changed:
                    if not self._flag and not clock._over:
                        entry = clock._enter(timeout)
                        self._waiting.append(entry)
                        clock._wait_for(entry)
                        if entry in self._waiting:
                            self._waiting.remove(entry)
                    # When the test is over, every wait ends as if the event were set, so that the thread ends.
                    return self._flag or clock._over

        return Event

    @property
    def thread_class(self) -> Type[threading.Thread]:
        """A ``threading.Thread`` that this timeline knows as a background thread."""
        clock = self

        class Thread(threading.Thread):
            """A real thread, counted as running from ``start()`` until it parks or ends."""

            #: Marks the thread as this timeline's. Its identifier can't: when a thread has ended, a later one gets
            #: its identifier.
            timeline = clock
            ended = False

            def __init__(self, *arguments: Any, **named: Any) -> None:
                super().__init__(*arguments, **named)
                self.joining: List[_Parked] = []

            def join(self, timeout: Optional[float] = None) -> None:
                """
                Wait until the thread has ended, or for ``timeout`` seconds of the timeline. The test's thread lets
                the time pass meanwhile, as a join that blocks does; a background thread is parked.
                """
                if clock._in_background():
                    with clock._changed:
                        if not self.ended and not clock._over:
                            entry = clock._enter(timeout)
                            self.joining.append(entry)
                            clock._wait_for(entry)
                            if entry in self.joining:
                                self.joining.remove(entry)
                else:
                    target = None if timeout is None else clock.now + timeout
                    clock._advance_until(lambda: self.ended, target)
                    if not self.ended and target is not None:
                        clock.now = max(clock.now, target)
                if self.ended:
                    super().join()

            def start(self) -> None:
                with clock._changed:
                    clock._running += 1
                    clock.threads.append(self)
                super().start()

            def run(self) -> None:
                try:
                    super().run()
                finally:
                    with clock._changed:
                        self.ended = True
                        for entry in self.joining:
                            clock._wake(entry)
                        self.joining.clear()
                        clock._running -= 1
                        clock._changed.notify_all()

        return Thread

    # --- Public methods ---

    def advance(self, seconds: float) -> None:
        """Move the time forward from the test's thread, running each background thread whose timer comes up."""
        target = self.now + seconds
        self._advance_until(lambda: False, target)
        self.now = target

    def advance_to(self, started: float, offset: float) -> None:
        """Move the time to ``offset`` seconds after ``started``, as :meth:`monotonic` gave it."""
        self.advance(started + offset - self.monotonic())

    def monotonic(self) -> float:
        """The clock of the code under test, which counts the time the host was suspended."""
        return self.now + self._suspended

    def suspend(self, seconds: float) -> None:
        """
        Suspend the host for a while: its clock and S3's go on, but no timer runs out and no thread runs. On waking,
        each sleeping thread still has to sleep what was left of its sleep.
        """
        self._suspended += seconds

    def pass_time(self, seconds: float) -> None:
        """Let time pass for the calling thread: the test's thread moves the timeline, a background thread waits."""
        if seconds <= 0:
            return
        if self._in_background():
            with self._changed:
                if not self._over:
                    self._wait_for(self._enter(seconds))
        else:
            self.advance(seconds)

    def shut_down(self) -> None:
        """
        End the test: wake every background thread that waits, as if its event were set, and join them in real
        time. A thread that a failed test left behind ends here, and can't keep the next test waiting.
        """
        with self._changed:
            self._over = True
            for entry in list(self._parked):
                self._wake(entry)
        for thread in self.threads:
            threading.Thread.join(thread, STUCK_AFTER)

    def sleep(self, seconds: float) -> None:
        """``time.sleep()`` for the code under test, in either kind of thread."""
        if seconds < 0:
            raise ValueError(f"sleep length must be non-negative: {seconds}")
        self.sleeps.append(seconds)
        self.pass_time(seconds)

    def wait_for_threads(self) -> None:
        """Return once every background thread is parked or has ended."""
        with self._changed:
            self._settle()

    # --- Private methods ---

    def _advance_until(self, done: Callable[[], bool], target: Optional[float] = None) -> None:
        """
        Run the background threads, each at its timer, until ``done()`` or until no timer is left up to ``target``.
        Without a target, time passes for as long as it takes, up to :data:`FOREVER`.
        """
        assert not self._in_background(), "only the test's thread moves the time"
        with self._changed:
            limit = self.now + FOREVER if target is None else target
            while True:
                self._settle()
                if done():
                    break
                due = [entry for entry in self._parked if entry.wake_at is not None and entry.wake_at <= limit]
                if not due:
                    assert target is not None, "a background thread never ends"
                    break
                first = min(due, key=lambda entry: (entry.wake_at, entry.order))
                self.now = max(self.now, first.wake_at)
                self._wake(first)

    def _enter(self, seconds: Optional[float]) -> _Parked:
        """Park the calling background thread. The caller holds ``_changed`` and then calls :meth:`_wait_for`."""
        assert self._in_background(), "the test's thread never waits for the timeline"
        entry = _Parked(None if seconds is None else self.now + seconds, next(self._order))
        self._parked.append(entry)
        self._running -= 1
        self._changed.notify_all()
        return entry

    def _in_background(self) -> bool:
        """Whether the calling thread is one of this timeline's background threads."""
        return getattr(threading.current_thread(), "timeline", None) is self

    def _settle(self) -> None:
        """Wait until no background thread runs. The caller holds ``_changed``."""
        assert self._changed.wait_for(lambda: self._running == 0, timeout=STUCK_AFTER), "a background thread is stuck"

    def _wait_for(self, entry: _Parked) -> None:
        """Block the calling background thread until its entry is woken. The caller holds ``_changed``."""
        assert self._changed.wait_for(lambda: entry.woken, timeout=STUCK_AFTER), "nothing woke a background thread"

    def _wake(self, entry: _Parked) -> None:
        """Wake a parked thread, and count it as running from this moment. The caller holds ``_changed``."""
        if entry in self._parked:
            self._parked.remove(entry)
            entry.woken = True
            self._running += 1
            self._changed.notify_all()


@dataclass
class Fault:  # pylint: disable=too-many-instance-attributes
    """
    What goes wrong with one call of a client. The next call of ``operation`` uses it up.

    :param operation: ``put_object``, ``get_object`` or ``delete_object``.
    :param lands: Whether S3 gets the request and acts on it.
    :param answer: What the caller gets. ``"normal"``: S3's answer. ``"again"``: S3's answer to the same request sent
        once more, as when the first answer is lost and botocore retries. An exception: that exception.
    :param before: Seconds the request takes to reach S3.
    :param after: Seconds between S3 getting the request and the caller getting the answer.
    :param then: Called once the caller has the answer, before the call returns or raises.
    """

    operation: str
    lands: bool = True
    answer: Union[str, Exception] = "normal"
    before: float = 0.0
    after: float = 0.0
    then: Optional[Callable[[], None]] = None


@dataclass
class Call:
    """One call a client made: what it asked, and how it ended."""

    operation: str
    arguments: Dict[str, Any]
    error: Optional[Exception] = None
    at: float = 0.0


@dataclass
class _Object:
    """An object's current version."""

    body: bytes
    etag: str
    last_modified: datetime


@dataclass
class FakeS3:
    """
    One bucket of S3, :data:`BUCKET`, as far as the lock uses it.

    - ``PutObject`` with ``If-None-Match: *`` creates the object, or answers 412 if it exists.
    - ``PutObject`` and ``DeleteObject`` with ``If-Match`` act on that version, or answer 412 for another version and
      404 for no object. In a versioned bucket a deleted object leaves a delete marker, and ``DeleteObject`` then
      answers 412, not 404.
    - An ETag is the MD5 of the content: two writes of the same content have the same ETag.
    - The clock is S3's own: it follows the test's timeline from an instant that isn't on a whole second, so that
      its stamps don't line up with a host's clock, and :meth:`skip` moves it alone. ``Last-Modified`` and ``Date``
      are cut to whole seconds.

    :param clock: The test's timeline.
    :param versioned: Whether the bucket keeps versions.
    :param jitter: Each request takes a random bit of real time, up to this many seconds, before S3 acts on it. For
        the tests that race real threads: it shuffles what happens between one caller's look and its write.
    """

    clock: LockClock
    versioned: bool = False
    jitter: float = 0.0
    #: Every content ever written, in order.
    written: List[bytes] = field(default_factory=list)
    _ahead: float = 0.0
    _objects: Dict[str, _Object] = field(default_factory=dict)
    _delete_markers: Set[str] = field(default_factory=set)
    _mutex: threading.Lock = field(default_factory=threading.Lock)

    #: S3's time when the timeline starts.
    START = datetime(2026, 3, 1, 12, 0, 0, 250000, tzinfo=timezone.utc)

    # --- Public properties ---

    @property
    def now(self) -> datetime:
        """S3's clock."""
        return self.START + timedelta(seconds=self.clock.monotonic() - 1000.0 + self._ahead)

    # --- Public methods ---

    def client(self) -> "FakeS3Client":
        """A client of this bucket's S3, for one caller."""
        return FakeS3Client(self)

    def leave_a_lock(self, key: str, content: bytes = b"a holder that died\n") -> str:
        """Write a lock as a holder does that then dies: nobody renews it. Returns its ETag."""
        return self.put(key, content, "*", None)["ETag"]

    def content(self, key: str) -> Optional[bytes]:
        """The content of the object, or ``None`` when there is none."""
        with self._mutex:
            return self._objects[key].body if key in self._objects else None

    def delete(self, key: str, if_match: Optional[str]) -> None:
        """``DeleteObject``."""
        with self._mutex:
            if key not in self._objects:
                if self.versioned and key in self._delete_markers and if_match is not None:
                    raise self.error("PreconditionFailed", 412, "DeleteObject")
                if if_match is not None:
                    raise self.error("NoSuchKey", 404, "DeleteObject")
                return
            if if_match is not None and self._objects[key].etag != if_match:
                raise self.error("PreconditionFailed", 412, "DeleteObject")
            del self._objects[key]
            if self.versioned:
                self._delete_markers.add(key)

    def get(self, key: str) -> Dict[str, Any]:
        """``GetObject``: the answer as botocore gives it, with the ``Date`` header."""
        with self._mutex:
            if key not in self._objects:
                raise self.error("NoSuchKey", 404, "GetObject")
            stored = self._objects[key]
            date = self.now.replace(microsecond=0)
            return {
                "Body": StreamingBody(io.BytesIO(stored.body), len(stored.body)),
                "ContentLength": len(stored.body),
                "ETag": stored.etag,
                "LastModified": stored.last_modified,
                "ResponseMetadata": {
                    "HTTPStatusCode": 200,
                    "HTTPHeaders": {
                        "date": format_datetime(date, usegmt=True),
                        "etag": stored.etag,
                        "last-modified": format_datetime(stored.last_modified, usegmt=True),
                    },
                },
            }

    def put(self, key: str, body: bytes, if_none_match: Optional[str], if_match: Optional[str]) -> Dict[str, Any]:
        """``PutObject``."""
        with self._mutex:
            if if_none_match is not None:
                assert if_none_match == "*", "S3 takes only * for If-None-Match"
                if key in self._objects:
                    raise self.error("PreconditionFailed", 412, "PutObject")
            if if_match is not None:
                if key not in self._objects:
                    raise self.error("NoSuchKey", 404, "PutObject")
                if self._objects[key].etag != if_match:
                    raise self.error("PreconditionFailed", 412, "PutObject")
            etag = self.etag_of(body)
            self._objects[key] = _Object(body, etag, self.now.replace(microsecond=0))
            self._delete_markers.discard(key)
            self.written.append(body)
            return {"ETag": etag, "ResponseMetadata": {"HTTPStatusCode": 200, "HTTPHeaders": {"etag": etag}}}

    def skip(self, seconds: float) -> None:
        """
        Move S3's clock alone: time that passed without the hosts in the test counting it, as for a virtual machine
        that was frozen from outside. A host that was suspended counts it: see :meth:`LockClock.suspend`.
        """
        self._ahead += seconds

    @staticmethod
    def etag_of(body: bytes) -> str:
        """The ETag of a version with this content: its MD5, in quotes."""
        return '"' + hashlib.md5(body).hexdigest() + '"'

    @staticmethod
    def error(code: str, status: int, operation: str) -> ClientError:
        """The ``ClientError`` botocore raises for an answer of S3's."""
        return ClientError(
            {"Error": {"Code": code, "Message": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, operation
        )


class FakeS3Client:
    """
    One caller's S3 client: the three calls the lock makes, their record, and the caller's own troubles.

    :param s3: The S3 it talks to.
    """

    def __init__(self, s3: FakeS3) -> None:
        self.s3 = s3
        #: Every call, in order.
        self.calls: List[Call] = []
        #: What goes wrong with the next calls. See :class:`Fault`.
        self.faults: List[Fault] = []
        #: When set, the caller can't reach S3: every call takes ``down_for`` seconds and raises what this returns.
        self.down: Optional[Callable[[], Exception]] = None
        self.down_for = 0.0
        self.meta = type("Meta", (), {"region_name": "us-west-2"})()

    # --- Public methods ---

    def delete_object(self, **arguments: Any) -> Dict[str, Any]:
        """``DeleteObject``."""
        return self._call("delete_object", arguments)

    def get_object(self, **arguments: Any) -> Dict[str, Any]:
        """``GetObject``."""
        return self._call("get_object", arguments)

    def put_object(self, **arguments: Any) -> Dict[str, Any]:
        """``PutObject``."""
        return self._call("put_object", arguments)

    def made(self, operation: str) -> List[Call]:
        """The calls of one operation."""
        return [call for call in self.calls if call.operation == operation]

    # --- Private methods ---

    def _call(self, operation: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        self._validate(operation, arguments)
        call = Call(operation, dict(arguments), at=self.s3.clock.monotonic())
        self.calls.append(call)
        fault = self._next_fault(operation)
        try:
            return self._answer(operation, arguments, fault)
        except Exception as error:
            call.error = error
            raise
        finally:
            if fault.then is not None:
                fault.then()

    def _answer(self, operation: str, arguments: Dict[str, Any], fault: Fault) -> Dict[str, Any]:
        down = self.down
        if down is not None:
            self.s3.clock.pass_time(self.down_for)
            raise down()
        self.s3.clock.pass_time(fault.before)
        answer: Union[None, Dict[str, Any], Exception] = None
        if fault.lands:
            try:
                answer = self._send(operation, arguments)
            except ClientError as error:
                answer = error
        self.s3.clock.pass_time(fault.after)
        if isinstance(fault.answer, Exception):
            raise fault.answer
        if fault.answer == "again":
            return self._send(operation, arguments)
        assert fault.lands, "a request that never reaches S3 has no normal answer"
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _next_fault(self, operation: str) -> Fault:
        for fault in self.faults:
            if fault.operation == operation:
                self.faults.remove(fault)
                return fault
        return Fault(operation)

    def _send(self, operation: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        assert arguments["Bucket"] == BUCKET, f"S3 has no bucket {arguments['Bucket']}"
        key = arguments["Key"]
        if self.s3.jitter:
            time.sleep(random.uniform(0, self.s3.jitter))
        if operation == "put_object":
            return self.s3.put(key, arguments["Body"], arguments.get("IfNoneMatch"), arguments.get("IfMatch"))
        if operation == "get_object":
            return self.s3.get(key)
        self.s3.delete(key, arguments.get("IfMatch"))
        return {"ResponseMetadata": {"HTTPStatusCode": 204, "HTTPHeaders": {}}}

    @staticmethod
    def _validate(operation: str, arguments: Dict[str, Any]) -> None:
        """Refuse an argument that botocore's model of S3 doesn't have: the real client would."""
        shape = S3_MODEL.operation_model(OPERATIONS[operation]).input_shape
        unknown = set(arguments) - set(shape.members)
        assert not unknown, f"{OPERATIONS[operation]} has no {sorted(unknown)}"
        missing = set(shape.required_members) - set(arguments)
        assert not missing, f"{OPERATIONS[operation]} needs {sorted(missing)}"


class FakeSession:
    """
    A boto3 session whose S3 clients are :class:`FakeS3Client` objects. It records how each client was asked for.

    :param client: The client to hand out.
    :param sent_once: The client to hand out when the config asks for one attempt, as the lock's client for the
        create does. Without it, ``client`` is handed out for that too.
    """

    def __init__(self, client: FakeS3Client, sent_once: Optional[FakeS3Client] = None) -> None:
        self._client = client
        self._sent_once = sent_once or client
        self.asked: List[Dict[str, Any]] = []

    def client(self, service_name: str, **arguments: Any) -> FakeS3Client:
        """``Session.client()``."""
        self.asked.append({"service_name": service_name, **arguments})
        config = arguments.get("config")
        once = config is not None and config.retries["total_max_attempts"] == 1
        return self._sent_once if once else self._client


class Errors:
    """The errors a test makes a call end with."""

    @staticmethod
    def access_denied(operation: str) -> ClientError:
        """403: the caller lacks a permission."""
        return FakeS3.error("AccessDenied", 403, OPERATIONS[operation])

    @staticmethod
    def conflict(operation: str) -> ClientError:
        """409: another request on the same key was in flight."""
        return FakeS3.error("ConditionalRequestConflict", 409, OPERATIONS[operation])

    @staticmethod
    def connect_timeout() -> ConnectTimeoutError:
        """S3 didn't answer the connection in time."""
        return ConnectTimeoutError(endpoint_url=ENDPOINT)

    @staticmethod
    def read_timeout() -> ReadTimeoutError:
        """S3's answer didn't arrive in time."""
        return ReadTimeoutError(endpoint_url=ENDPOINT)

    @staticmethod
    def unreachable() -> EndpointConnectionError:
        """S3 can't be reached."""
        return EndpointConnectionError(endpoint_url=ENDPOINT)


class Race:
    """
    Real threads that try for one lock at the same moment, once each.

    :param clock: The test's timeline.
    :param takers: How many threads try.
    """

    def __init__(self, clock: LockClock, takers: int = 8) -> None:
        self._clock = clock
        self._takers = takers

    def run(self, lock: Callable[[], ContextManager[Any]]) -> List[ExitStack]:
        """
        Let every thread enter ``lock()``, a context manager of its own, after all of them are ready.

        :return: The winners, each still inside its lock: closing a winner's stack releases it.
        """
        gate = threading.Barrier(self._takers)
        winners: List[ExitStack] = []
        failures: List[BaseException] = []

        def attempt() -> None:
            holding = ExitStack()
            gate.wait()
            try:
                holding.enter_context(lock())
            except IHS3LockTimeout:
                return
            except BaseException as error:  # pylint: disable=broad-exception-caught
                failures.append(error)
                return
            winners.append(holding)

        threads = [threading.Thread(target=attempt) for _ in range(self._takers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self._clock.wait_for_threads()
        assert not failures, failures
        return winners
