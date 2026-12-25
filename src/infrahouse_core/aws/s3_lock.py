"""
A lock that needs only an S3 bucket: S3's conditional requests hold it.

:meth:`infrahouse_core.aws.s3_bucket.S3Bucket.lock` is the interface; :class:`S3Lock` is one holder's hold on a lock.

The lock is one object. Every write of it has content that no other write had (the holder's random ID and a
counter), so no two versions share an ETag, even where the ETag is the MD5 of the content.

- **Take.** ``PutObject`` with ``If-None-Match: *``: S3 lets one caller create the object.
- **Renew.** The holder's background thread writes the lock again, :data:`_RENEWALS_PER_LEASE` times in a lease, with
  ``If-Match`` on its own last version. The next renewal is due that part of a lease after the last write was first
  sent, not after its answer came.
- **Take over.** A lock that wasn't written for a whole lease is replaced with ``If-Match`` on the version whose age
  was read, so only one of many takers gets it, and none does if the holder renewed meanwhile. The lease is the
  holder's, which is in the lock's content, or the taker's own if that is longer: callers with different leases
  never take a lock over before its holder gives it up. No lease is longer than :data:`MAX_LEASE`, a day.
- **Release.** A look, then ``DeleteObject`` with ``If-Match``, so nobody deletes another holder's lock. A lock that
  is gone or another holder's at that look was lost.

**The lease, on both sides.** A lock's age is S3's own: the ``Date`` header of an answer minus its
``Last-Modified``, both in whole seconds. So the age can read up to a second more than the time since the write, and
a taker waits until the age less :data:`_S3_TIME_RESOLUTION` is the lease: by then a whole lease has passed, by S3's
clock, since S3 took the holder's last write. The holder counts on :class:`HostClock`, from *before* it sent the
first attempt of that write, which is no later than when S3 took it, and gives the lock up a margin before the lease
is over: :data:`_MARGIN` seconds, or :data:`_MARGIN_SHARE` of the lease if that is more. The holder therefore takes
its lock for lost at least that margin before anybody can take it over. The margin is for a holder's clock that runs
slow and for S3's servers not agreeing on the time.

**The holder's clock** goes on while the host is suspended, which ``time.monotonic()`` doesn't: a holder that slept
through its lease knows on waking, without S3, that the lock is lost.

**A lost answer.** S3 can take a write whose answer never arrives. The same request is then sent again, by botocore
or by the renewal thread, and S3 refuses it with 412, because the first one landed. So a write refused with 412 is
followed by a look: if the lock's content is this holder's latest write, the write succeeded. A write whose outcome
isn't known keeps its content and its start time until it is. A 404 needs no look: there is no lock, which no lost
answer explains, so a renewal answered with it has lost the lock at once.

**The create is sent once.** botocore sends a request again when a try times out, and can get the answer to the
second while the first is still under way. For a renewal such a copy does no harm: it is conditional on a version
that is gone once either of them landed. A copy of the create is conditional only on there being no lock. Should the
lock be deleted, it would make it again, with the same content and so the same ETag as the holder's first version,
and with a copy of a later write on top of it, any version the holder has. The holder's next renewal would go
through, and it would never learn that another caller had the lock in between. So the create goes through a client
of its own that sends a request once. When no answer comes, which leaves open what became of it, a look settles it:
the lock is taken only if this very write is there, and then nothing of it is still under way. Otherwise the error
is raised, and the block isn't entered. An answer of S3's, a failure of its own included, is raised as it is, with
no look. Should a write of this holder's come back all
the same, a renewal that finds an *earlier* one than its own takes it for what it is: a lock that was gone in
between.

**A call that doesn't end.** botocore's timeouts are for a connection and for each wait for data, not for a call:
name resolution isn't under them, and a server that answers a byte at a time never trips them. So a renewal runs in
a thread of its own, and the renewal thread stops waiting for it when its share of the lease is over
(:data:`_RENEWAL_BUDGET_SHARE`) and tries again. The call that was given up can't be interrupted. While the lock
is held, that does no harm: if it still reaches S3, it is a write on a version that a later write replaced, which S3
refuses, or it is the write the next try finds there. What it learns still counts: when S3 tells it, within the
lease, that the lock is gone or another holder's, the call itself records the loss, though nobody waits for it any
more. After the lock, a call that is still out would do harm: if the release failed, the version it is conditional
on would still be there, and it would write the lock again. So the release waits for every such call to end before
it looks at the lock and deletes it.

**What is at the key** is chosen by whoever wrote it, and anybody who may write the key can: a holder, or anything
else. So the content is never trusted (:class:`_Version`). Content that can't be read as a lock's doesn't make a
call raise: it is a lock that doesn't say its holder or its lease, judged by the caller's own lease and replaced
after it. A lease above :data:`MAX_LEASE` counts as none, so no single write keeps the key for longer than a day.
And none of the content reaches a log record or an error message as it is: a holder is named by the fields a lock
writes, each checked, or else by the ``repr()`` of the content's first bytes, which can't start a line of a log.
"""

from __future__ import annotations

import json
import math
import os
import socket
import sys
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from logging import getLogger
from threading import Event, Lock, Thread
from time import sleep
from typing import Callable, Generic, List, Optional, Tuple, TypeVar

from boto3 import Session
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from infrahouse_core.aws import get_client
from infrahouse_core.aws.exceptions import IHS3LockLost, IHS3LockTimeout

LOG = getLogger(__name__)

#: The smallest lease, in seconds. A renewal gets :data:`_RENEWAL_BUDGET_SHARE` of the lease, which is 1.875 s of
#: this one: about what one call to S3 takes at worst with the client's smallest timeouts. A lease of 15 s is renewed
#: after 3.75 s and given up after 13 s, which leaves time for three renewals that get no answer and a fourth.
MIN_LEASE = 15
#: The largest lease, in seconds: a day. A larger one is refused as an argument, and a lock whose content says a
#: larger one is judged like one that doesn't say its lease. So nothing that is written to the lock's key once
#: keeps the lock for longer than a day.
MAX_LEASE = 86400

# S3's answers that aren't failures. Every other error is raised as it is.
#: 412: the condition didn't hold. For ``If-None-Match: *`` the object exists; for ``If-Match`` it is another version
#: (or, in a versioned bucket, a delete marker).
_PRECONDITION_FAILED = "PreconditionFailed"
#: 404: there is no object. S3 answers so only to a caller with ``s3:ListBucket``; without it, 403.
_NO_SUCH_KEY = "NoSuchKey"
#: 409: another request on the same key was in flight. The request is sent again.
_CONFLICT = "ConditionalRequestConflict"
#: Seconds before a request that S3 answered with 409 is sent again, and how many times a release sends its delete.
_CONFLICT_PAUSE = 0.25
_CONFLICT_ATTEMPTS = 5

#: Seconds between two tries to take a lock that somebody holds.
_POLL_INTERVAL = 1.0

#: The holder writes the lock again every lease / _RENEWALS_PER_LEASE seconds.
_RENEWALS_PER_LEASE = 4
#: Seconds before a renewal that failed, but wasn't refused, is tried again.
_RETRY_PAUSE = 1.0
#: The renewal thread waits for one try at a renewal for this share of the lease, in seconds at most the bound.
_RENEWAL_BUDGET_SHARE = 0.125
_MAX_RENEWAL_BUDGET = 10.0

#: The resolution of S3's ``Date`` and ``Last-Modified``, in seconds: an age can read that much more than it is.
_S3_TIME_RESOLUTION = 1.0
#: The holder gives the lock up this many seconds before its lease is over, or this share of the lease if that is
#: more.
_MARGIN = 2.0
_MARGIN_SHARE = 0.05

#: The lock's client: its connect and read timeouts are this share of the lease, within the two bounds, in seconds.
#: botocore's defaults are 60 s each. They limit a wait for the connection and each wait for data, not a call.
_CALL_TIMEOUT_SHARE = 0.05
_MIN_CALL_TIMEOUT = 1.0
_MAX_CALL_TIMEOUT = 5.0
#: The lock's client sends a request that failed once more, so that one error of S3's doesn't fail a caller. The
#: create is the exception: see the module's docstring.
_CALL_ATTEMPTS = 2
_CREATE_ATTEMPTS = 1

#: A lock is far smaller. No more than this is read of whatever is at the lock's key.
_MAX_CONTENT = 1024
#: A holder is named in a log or an error message by its host, its process ID and its ID, when the content has them:
#: the longest host name and ID that are taken for one, in characters, and the largest process ID.
_MAX_HOST_NAME = 255
_MAX_HOLDER_ID = 64
_MAX_PID = 2**32
#: Of content that doesn't name its holder that way, this many bytes are shown.
_MAX_SHOWN = 100

Result = TypeVar("Result")


class HostClock:
    """
    The clock a lease is counted on: monotonic, and it goes on while the host is suspended.

    ``time.monotonic()`` stands still while the host sleeps or is hibernated: it is ``CLOCK_MONOTONIC`` on Linux and
    ``mach_absolute_time()`` on macOS. A holder that slept through its lease would wake up and believe, by that
    clock, that it still had the lock. Linux's ``CLOCK_BOOTTIME`` and macOS's ``CLOCK_MONOTONIC_RAW`` count the time
    asleep. No clock of the host's sees a pause that the host itself doesn't, such as a virtual machine that is
    frozen from outside: then S3's refusal is how the holder learns.
    """

    @classmethod
    def seconds(cls) -> float:
        """Seconds since an arbitrary moment, the time the host was suspended included."""
        clock_id = cls.clock_id()
        return time.monotonic() if clock_id is None else time.clock_gettime(clock_id)

    @staticmethod
    def clock_id() -> Optional[int]:
        """The platform's clock that counts suspension, for ``time.clock_gettime()``; ``None`` if it isn't known."""
        if sys.platform.startswith("linux"):
            return getattr(time, "CLOCK_BOOTTIME", None)
        if sys.platform == "darwin":
            return getattr(time, "CLOCK_MONOTONIC_RAW", None)
        return None


#: The lock's clock. The tests put a timeline in its place, as they do with ``sleep``, ``Event`` and ``Thread``.
monotonic = HostClock.seconds


class _Call(Generic[Result]):
    """
    A call in a thread of its own, so that its caller can stop waiting for it. A call that can't be interrupted, such
    as one that is stuck resolving a name, is given up, and its result or error is dropped when it comes.

    :param call: What to call.
    :param name: The name of the thread.
    """

    def __init__(self, call: Callable[[], Result], name: str) -> None:
        self._call = call
        self._result: Optional[Result] = None
        self._error: Optional[Exception] = None
        self._thread = Thread(target=self._run, name=name, daemon=True)

    # --- Public properties ---

    @property
    def running(self) -> bool:
        """Whether the call has started and hasn't ended."""
        return self._thread.is_alive()

    # --- Public methods ---

    def finish(self) -> None:
        """Wait for the call to end, however long that takes. What it returns or raises is dropped."""
        self._thread.join()

    def result(self, budget: float) -> Result:
        """
        Start the call and wait for it.

        :param budget: How long to wait, in seconds.
        :return: What the call returned.
        :raise TimeoutError: If the call hasn't ended in time. It goes on by itself.
        """
        self._thread.start()
        self._thread.join(budget)
        if self._thread.is_alive():
            raise TimeoutError(f"no answer within {budget:g} s")
        if self._error is not None:
            raise self._error
        return self._result

    # --- Private methods ---

    def _run(self) -> None:
        try:
            self._result = self._call()
        except Exception as error:  # pylint: disable=broad-exception-caught
            # Not muted: result() raises it in the thread that waits.
            self._error = error


@dataclass(frozen=True)
class _Version:
    """A version of the lock, as one answer of S3 described it."""

    #: The version's ETag.
    etag: str
    #: Its content, or the first :data:`_MAX_CONTENT` bytes of it.
    content: bytes
    #: Seconds since it was written, by S3's clock: the answer's ``Date`` minus its ``Last-Modified``.
    age: float

    @property
    def holder(self) -> str:
        """
        Who wrote the version, for a log or an error message. Anybody who can write the key chooses the content, so
        none of it gets there as it is: the holder is named by the host, the process ID and the ID that a lock
        writes, when the content has all three and each is what a lock writes. Any other content is shown as its
        ``repr()``, the first :data:`_MAX_SHOWN` bytes of it. Either way the name is one line of printable ASCII.
        """
        host, pid, holder_id = self._field("host"), self._field("pid"), self._field("holder")
        if (
            self._is_name(host, _MAX_HOST_NAME)
            and self._is_name(holder_id, _MAX_HOLDER_ID)
            and isinstance(pid, int)
            and not isinstance(pid, bool)
            and 0 <= pid <= _MAX_PID
        ):
            return f"{host}, PID {pid}, holder {holder_id}"
        if len(self.content) > _MAX_SHOWN:
            return f"{self.content[:_MAX_SHOWN]!r}..."
        return repr(self.content)

    @property
    def holder_id(self) -> Optional[str]:
        """The random ID its holder wrote into it, or ``None`` when the content doesn't say."""
        holder_id = self._field("holder")
        return holder_id if isinstance(holder_id, str) else None

    @property
    def lease(self) -> float:
        """
        The lease its holder wrote into it, in seconds, or 0 when the content doesn't say: also when it says one
        that no holder can have, which is none, a number that isn't one, or more than :data:`MAX_LEASE`.
        """
        lease = self._field("lease")
        # Compared, not converted: an integer can be too large for a float, and NaN compares false.
        if isinstance(lease, bool) or not isinstance(lease, (int, float)) or not 0 < lease <= MAX_LEASE:
            return 0.0
        return float(lease)

    @property
    def write(self) -> Optional[int]:
        """Which of its holder's writes it is, counted from 1, or ``None`` when the content doesn't say."""
        write = self._field("write")
        return write if isinstance(write, int) and not isinstance(write, bool) else None

    def _field(self, name: str) -> object:
        """
        One field of the content, or ``None`` when the content isn't a lock's or doesn't have it. Content that can't
        be read is content that isn't a lock's: no object at the key makes this raise.
        """
        try:
            return json.loads(self.content).get(name)
        except (ValueError, AttributeError, RecursionError):
            # Not JSON, which includes bytes that are no text; JSON that is no object; or JSON nested deeper than
            # the interpreter follows it, which before Python 3.12 is a RecursionError and no ValueError.
            return None

    @staticmethod
    def _is_name(value: object, longest: int) -> bool:
        """Whether a field of the content is a short string of printable ASCII: nothing that can start a line."""
        return isinstance(value, str) and 0 < len(value) <= longest and value.isascii() and value.isprintable()


@dataclass(frozen=True)
class _Written:
    """How a write of the lock ended."""

    #: The write's ETag, when it is the lock's content now. ``None`` when S3 refused it.
    etag: Optional[str]
    #: What a look found in the write's place, after S3 refused it with 412. ``None`` for no lock.
    seen: Optional[_Version] = None


class S3Lock:  # pylint: disable=too-many-instance-attributes
    """
    One holder's hold on a lock in S3. Use it through :meth:`infrahouse_core.aws.s3_bucket.S3Bucket.lock`, which
    takes it, gives it to the ``with`` block and releases it.

    An object is for one :meth:`acquire` and one :meth:`release`.

    :param bucket_name: The bucket the lock is in.
    :param key: The lock's whole key in the bucket. The key is the lock's alone: an object there that wasn't written
        for a lease is taken for an expired lock and replaced.
    :param lease: How long the lock outlives a holder that died, in seconds, from :data:`MIN_LEASE` to
        :data:`MAX_LEASE`. A caller that finds the lock held judges it by its holder's lease, or by its own if that
        is longer.
    :param region: AWS region of the bucket.
    :param role_arn: IAM role to assume for the lock's S3 client. Ignored when ``session`` is given.
    :param session: A boto3 session to make the lock's S3 client from, instead of
        :func:`infrahouse_core.aws.get_client`.
    :raise ValueError: If ``lease`` is too small to be renewed safely, more than :data:`MAX_LEASE`, or not a
        number.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        bucket_name: str,
        key: str,
        lease: float = 60,
        *,
        region: Optional[str] = None,
        role_arn: Optional[str] = None,
        session: Optional[Session] = None,
    ) -> None:
        # Compared, not converted: an integer can be too large for a float, and NaN compares false.
        if isinstance(lease, bool) or not MIN_LEASE <= lease <= MAX_LEASE:
            raise ValueError(
                f"lease must be a number of seconds, at least {MIN_LEASE} to be renewed safely"
                f" and at most {MAX_LEASE}: {lease!r}"
            )
        self._bucket_name = bucket_name
        self._key = key
        self._lease = lease
        self._region = region
        self._role_arn = role_arn
        self._session = session
        self._client_instance: Optional[BaseClient] = None
        self._create_client_instance: Optional[BaseClient] = None
        self._holder = uuid.uuid4().hex
        self._host = socket.gethostname()
        self._pid = os.getpid()
        # The write in progress, or the last one: its number, its content, when the first attempt of it was about
        # to be sent, and whether its outcome is known.
        self._writes = 0
        self._content = b""
        self._sent = 0.0
        self._settled = True
        # What the caller's thread and the renewal thread share, under self._state.
        self._state = Lock()
        self._etag: Optional[str] = None
        self._expires: Optional[float] = None
        self._lost: Optional[str] = None
        self._cause: Optional[Exception] = None
        self._released = False
        self._stop = Event()
        self._thread: Optional[Thread] = None
        # The renewals that got no answer in time and are still out. Only the renewal thread adds to it, and the
        # release reads it once that thread has ended.
        self._given_up: List[_Call] = []

    def __str__(self) -> str:
        return f"s3://{self._bucket_name}/{self._key}"

    # --- Public properties ---

    @property
    def lost(self) -> bool:
        """
        Whether the holder lost the lock: S3 refused a renewal, or no write of the lock has succeeded for a lease,
        less the margin, by this host's clock, which also counts the time the host was suspended
        (:class:`HostClock`). It makes no call to S3. Once lost, the lock stays lost.

        ``False`` doesn't make the next step safe: the lock can be lost right after the answer. Work that must not
        be done twice needs a condition of its own, such as an upload with ``If-None-Match``.
        """
        return self._lost_by_now()

    # --- Public methods ---

    def acquire(self, timeout: float = 30) -> None:
        """
        Take the lock and start renewing it.

        :param timeout: How long to try, in seconds. ``0`` tries once and doesn't wait. No try starts after the
            timeout, also when a sleep between two tries returns late.
        :raise IHS3LockTimeout: If the lock was another holder's for the whole timeout.
        :raise IHS3LockLost: If taking the lock took the whole lease. The lock is deleted again.
        :raise ValueError: If ``timeout`` is negative or not a number.
        :raise RuntimeError: If this object had the lock before.
        :raise ClientError: For every answer of S3's that isn't about the lock, e.g. a missing permission, and at
            once. Also S3's 409, when it is the answer to the last try the timeout allows.
        :raise BotoCoreError: If S3 can't be reached.

        An error that is raised after S3 took the caller's write leaves that lock to its lease.
        """
        # Compared, not converted, like the lease: NaN compares false, and infinity is a timeout.
        if not 0 <= timeout <= math.inf:
            raise ValueError(f"timeout must be a number of seconds, 0 or more: {timeout!r}")
        if self._etag is not None:
            raise RuntimeError(f"This S3Lock had the lock {self} before: make a new one to take it again")
        try:
            deadline = monotonic() + timeout
        except OverflowError:
            # An integer too large for a float: more seconds than the clock counts, so for as long as it takes.
            deadline = math.inf
        while True:
            conflict = None
            try:
                how, seen = self._take()
            except ClientError as error:
                code = error.response["Error"]["Code"]
                if code != _CONFLICT:
                    raise
                # Another request on the key was in flight. That isn't a holder, and it is a reason to try again.
                how, seen, conflict = None, None, error
            if how is not None:
                break
            if not self._waited_for_next_try(deadline, conflict):
                if conflict is not None:
                    raise conflict
                held_by = "it was released while this try was under way" if seen is None else f"held by {seen.holder}"
                raise IHS3LockTimeout(f"Failed to take the lock {self} in {timeout:g} seconds: {held_by}")
        if self.lost:
            # The calls took the whole lease: somebody may be taking the lock over already.
            self.release(quiet=True)
            self.check()
        self._thread = Thread(target=self._keep, name=f"s3-lock:{self._key}", daemon=True)
        self._thread.start()
        if how == "free":
            LOG.info("Took the lock %s as %s: it was free", self, self._name)
        else:
            LOG.info(
                "Took the lock %s as %s: it was expired, written %g s ago by %s",
                self,
                self._name,
                seen.age,
                seen.holder,
            )

    def check(self) -> None:
        """
        Raise if the lock is lost. See :attr:`lost`.

        :raise IHS3LockLost: If the holder lost the lock.
        """
        if self.lost:
            with self._state:
                reason, cause = self._lost, self._cause
            raise IHS3LockLost(f"Lost the lock {self}: {reason}") from cause

    def release(self, quiet: bool = False) -> None:
        """
        Stop renewing the lock, then delete it if it is still this holder's. The renewal thread has ended before the
        delete is sent, and so has every renewal that was given up: the release waits for those calls, however long
        botocore takes to end them. So nothing writes the lock after the release, also when the release fails and
        the lock stays where it is.

        The clock is asked once more, first: the block is over, and the time the release itself takes doesn't lose
        the lock. S3 still can: a lock that is gone, or another holder's, when the release looks at it was lost, if
        the holder's lease was still running at that very look, the first or a later one. At a look after the lease,
        because the release had to wait or its delete was slow, it only means that the lease ran out, after the
        block.

        A lock that is lost is not an error here: :meth:`check` says so afterwards. Without a lock to release, it
        does nothing: before :meth:`acquire`, or a second time.

        :param quiet: Log an error of the release instead of raising it, whatever it is, for a caller that is
            already raising another. The lease then ends the lock.
        :raise ClientError: If S3 refuses the look or the delete for a reason that isn't about the lock, unless
            ``quiet`` or the lock is lost.
        :raise BotoCoreError: If S3 can't be reached, unless ``quiet`` or the lock is lost.
        :raise Exception: Whatever else the release fails with, as it is, unless ``quiet`` or the lock is lost.
        """
        self._lost_by_now()
        with self._state:
            if self._etag is None or self._released:
                return
            self._released = True
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        for call in self._given_up:
            call.finish()
        try:
            self._delete()
        except Exception as error:  # pylint: disable=broad-exception-caught
            # Any error, not only S3's and botocore's: credentials that can't be refreshed raise a RuntimeError. It
            # must not replace the exception of the block, or hide that the lock was lost. Otherwise it is raised.
            with self._state:
                lost = self._lost is not None
            if not (quiet or lost):
                raise
            LOG.warning("Couldn't delete the lock %s, its lease will end it: %r", self, error)

    # --- Private properties ---

    @property
    def _client(self) -> BaseClient:
        """The lock's own S3 client: short timeouts, and the bucket's region, role and session."""
        if self._client_instance is None:
            self._client_instance = self._new_client(_CALL_ATTEMPTS)
        return self._client_instance

    @property
    def _create_client(self) -> BaseClient:
        """The client for the create, which sends a request once: no copy of a create is ever under way."""
        if self._create_client_instance is None:
            self._create_client_instance = self._new_client(_CREATE_ATTEMPTS)
        return self._create_client_instance

    @property
    def _margin(self) -> float:
        """How long before the end of its lease the holder gives the lock up, in seconds."""
        return max(_MARGIN, self._lease * _MARGIN_SHARE)

    @property
    def _name(self) -> str:
        """The holder, for the log."""
        return f"{self._host}, PID {self._pid}, holder {self._holder}"

    @property
    def _renewal_budget(self) -> float:
        """How long the renewal thread waits for one try at a renewal, in seconds."""
        return min(_MAX_RENEWAL_BUDGET, self._lease * _RENEWAL_BUDGET_SHARE)

    # --- Private methods ---

    def _begin_write(self) -> None:
        """
        Start a new write: content that no write had, and the time before any attempt of it is sent. Both stay until
        the write's outcome is known.
        """
        self._writes += 1
        self._content = (
            json.dumps(
                {
                    "holder": self._holder,
                    "host": self._host,
                    "pid": self._pid,
                    "lease": self._lease,
                    "write": self._writes,
                },
                sort_keys=True,
            ).encode()
            + b"\n"
        )
        self._sent = monotonic()
        self._settled = False

    def _create(self) -> _Written:
        """
        Create the lock, with a request that is sent once.

        When no answer comes, S3 may have taken the request all the same. A look settles it: if this write is the
        lock, the lock is created, and no copy of the request is left that could create it again later. If it isn't,
        the error is raised as it is. The request may then still arrive, and leave a lock that nobody holds until
        its lease is over.

        An answer of S3's is never settled that way. Only a 412 is about the lock; every other one, a failure of
        S3's own included, is raised as it is, also when S3 took the write before it failed. That lock, too, goes
        with its lease.

        :return: The write's ETag, or no ETag and what a look found when S3 answered that there is a lock.
        :raise ClientError: For every answer of S3's but a 412, e.g. 403 or 500.
        :raise BotoCoreError: If there was no answer, and this write isn't the lock.
        """
        self._begin_write()
        try:
            answer = self._create_client.put_object(
                Bucket=self._bucket_name,
                Key=self._key,
                Body=self._content,
                ContentType="application/json",
                IfNoneMatch="*",
            )
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code != _PRECONDITION_FAILED:
                raise
            return _Written(None, self._look())
        except BotoCoreError as error:
            unanswered = error
        else:
            return _Written(answer["ETag"])
        seen = self._look()
        if seen is None or seen.content != self._content:
            raise unanswered
        LOG.debug("S3 took the create of the lock %s, to which no answer came: %r", self, unanswered)
        return _Written(seen.etag)

    def _delete(self) -> None:
        """
        Delete the lock if it is still this holder's: a look, then a delete on the version the look found, and
        another look whenever S3 refuses that delete or answers 409.

        A delete that finds no lock, after a look had found this holder's, succeeded: S3 had deleted it and the
        answer was lost (404, or, in a versioned bucket, 412 for the delete marker and no lock at the next look).

        A look that finds no lock before that, or another holder's, deletes nothing. It is a loss if the holder's
        lease was still running when that look was answered: nobody could take the lock over by then. After the
        lease it isn't: the lock ran out during the release, after the block.
        """
        seen_own = False
        refused: Optional[str] = None
        conflicts = 0
        while True:
            seen = self._look()
            lease_was_running = monotonic() < self._expires
            if seen is None and seen_own:
                break
            if seen is None or (seen.etag != self._etag and seen.content != self._content):
                found = "the lock was gone" if seen is None else f"it was another holder's, {seen.holder}"
                if lease_was_running:
                    LOG.warning("Didn't release the lock %s: %s", self, found)
                    self._lose(f"at its release, {found}")
                else:
                    LOG.info("The lease of the lock %s was over when its release looked at it: %s", self, found)
                return
            seen_own = True
            try:
                self._client.delete_object(Bucket=self._bucket_name, Key=self._key, IfMatch=seen.etag)
                break
            except ClientError as error:
                code = error.response["Error"]["Code"]
                if code == _NO_SUCH_KEY:
                    break
                if code == _CONFLICT and conflicts < _CONFLICT_ATTEMPTS - 1:
                    conflicts += 1
                    sleep(_CONFLICT_PAUSE)
                elif code != _PRECONDITION_FAILED or seen.etag == refused:
                    # Also the second 412 for one version: S3 refuses the version it shows, which says nothing
                    # about the lock.
                    raise
                else:
                    refused = seen.etag
        LOG.info("Released the lock %s", self)

    def _expired(self, seen: _Version) -> bool:
        """
        Whether a whole lease has passed, by S3's clock, since S3 took the write of this version: the lease its
        holder wrote into it, or this caller's own if that is longer. A version that doesn't say its lease, or says
        one above :data:`MAX_LEASE`, is judged by the caller's own.
        """
        return seen.age - _S3_TIME_RESOLUTION >= max(self._lease, seen.lease)

    def _keep(self) -> None:
        """The renewal thread: write the lock again and again, until it is released or lost."""
        wait = self._renewal_due_in()
        while not self._stop.wait(wait):
            if self.lost:
                break
            try:
                self._renew()
            except Exception as error:  # pylint: disable=broad-exception-caught
                # Any error, not only S3's and botocore's: a renewal that fails for any reason but a refusal is
                # tried again, e.g. after credentials that couldn't be refreshed. It isn't muted: it is logged, and
                # it is the cause of the loss if the lease runs out. No try is started once the lock is lost.
                with self._state:
                    self._cause = error
                wait = _RETRY_PAUSE
                if isinstance(error, ClientError):
                    code = error.response["Error"]["Code"]
                    if code == _CONFLICT:
                        wait = _CONFLICT_PAUSE
                LOG.warning("Couldn't renew the lock %s, trying again in %g s: %r", self, wait, error)
                continue
            if self.lost:
                break
            wait = self._renewal_due_in()

    def _look(self) -> Optional[_Version]:
        """
        Read the lock: its ETag, its content, and its age from that one answer's ``Date`` and ``Last-Modified``.

        :return: The lock's current version, or ``None`` when there is no lock.
        """
        try:
            answer = self._client.get_object(Bucket=self._bucket_name, Key=self._key)
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code == _NO_SUCH_KEY:
                return None
            raise
        with closing(answer["Body"]) as body:
            content = body.read(_MAX_CONTENT)
        now = parsedate_to_datetime(answer["ResponseMetadata"]["HTTPHeaders"]["date"])
        return _Version(etag=answer["ETag"], content=content, age=(now - answer["LastModified"]).total_seconds())

    def _lose(self, reason: str, cause: Optional[Exception] = None, within_lease: bool = False) -> None:
        """
        Take the lock for lost, for good. Only the first reason counts.

        :param reason: Why, for the error and the log.
        :param cause: The error that kept the lock from being renewed, if one did.
        :param within_lease: Do nothing unless the holder's lease is still running. A lock that is gone or another
            holder's while it runs was lost; after it, another caller may have it, and that is no loss.
        """
        with self._state:
            first = self._lost is None and not (within_lease and monotonic() >= self._expires)
            if first:
                self._lost = reason
                self._cause = cause
        if first:
            LOG.error("Lost the lock %s: %s", self, reason)

    def _lost_by_now(self) -> bool:
        """Whether the lock is lost, after asking the clock: a lease that ran out without a write loses it."""
        with self._state:
            lost = self._lost is not None
            late = not lost and not self._released and self._expires is not None and monotonic() >= self._expires
            cause = self._cause
        if late:
            self._lose(
                f"no write of it has succeeded for {self._lease - self._margin:g} s of its {self._lease:g} s lease",
                cause,
            )
        return lost or late

    def _new_client(self, attempts: int) -> BaseClient:
        """
        Make an S3 client for the lock: short timeouts, and the bucket's region, role and session.

        :param attempts: How many times the client sends a request that fails.
        :return: The client.
        """
        call_timeout = min(_MAX_CALL_TIMEOUT, max(_MIN_CALL_TIMEOUT, self._lease * _CALL_TIMEOUT_SHARE))
        config = Config(
            connect_timeout=call_timeout,
            read_timeout=call_timeout,
            retries={"total_max_attempts": attempts, "mode": "standard"},
        )
        if self._session is not None:
            client = self._session.client("s3", region_name=self._region, config=config)
        else:
            client = get_client("s3", region=self._region, role_arn=self._role_arn, config=config)
        LOG.debug("Created an S3 client of the lock %s in %s region", self, client.meta.region_name)
        return client

    def _renew(self) -> None:
        """
        Write the lock again, on the holder's own last version. A write whose outcome isn't known yet is sent again
        as it was, so that S3's refusal of it can be told from a lost answer.

        The write is a call in a thread of its own, and only the renewal's share of the lease is spent waiting for
        it.

        :raise TimeoutError: If the write got no answer in that time. It is given up, and the next try sends it
            again. The call is kept for the release, which waits for it, and it still records a loss that it learns
            of.
        """
        if self._settled:
            self._begin_write()
        content, number, last_etag = self._content, self._writes, self._etag
        call = _Call(lambda: self._try_renewal(content, number, last_etag), f"s3-lock-call:{self._key}")
        try:
            etag = call.result(self._renewal_budget)
        finally:
            if call.running:
                self._given_up.append(call)
        self._settled = True
        if etag is None:
            return
        with self._state:
            self._etag = etag
            if self._lost is None and monotonic() < self._expires:
                self._expires = self._sent + self._lease - self._margin
                self._cause = None

    def _renewal_due_in(self) -> float:
        """
        Seconds until the lock is written again: a part of a lease after the last write was first sent. The lease
        counts from that moment too, so a write that took long, or was sent again, is followed by the next at once.
        """
        return max(0.0, self._sent + self._lease / _RENEWALS_PER_LEASE - monotonic())

    def _take(self) -> Tuple[Optional[str], Optional[_Version]]:
        """
        Try once to take the lock: create it, or replace the version that expired.

        :return: How it was taken, ``"free"`` or ``"expired"``, with the expired version; or ``None`` with the
            version that holds it (``None`` when there was no lock at the last look or answer).
        """
        written = self._create()
        how, seen = "free", written.seen
        if written.etag is None and seen is not None and self._expired(seen):
            self._begin_write()
            written = self._write(self._content, IfMatch=seen.etag)
            how = "expired"
            if written.etag is None:
                seen = written.seen
        self._settled = True
        if written.etag is None:
            return None, seen
        with self._state:
            self._etag = written.etag
            self._expires = self._sent + self._lease - self._margin
        return how, seen

    def _try_renewal(self, content: bytes, number: int, last_etag: str) -> Optional[str]:
        """
        One try at a renewal: the write, on the holder's last version. It runs in the try's own thread.

        When S3 says that the lock is gone, or another holder's, the lock is lost, and this records it right here:
        the renewal thread may have stopped waiting for this call, and then nobody else would. That holds while the
        holder's lease still runs, also when the block is over and its release is waiting for this call. An answer
        that comes after the lease records nothing: by then another caller may have the lock, and that is no loss.

        A refusal that finds a *later* write of this holder's is none: this call was given up, its write was sent
        again, and that one or a later one is the lock now. One that finds an *earlier* write of this holder's is a
        loss like another holder's lock: the lock was gone, and a copy of an old create, held up until then, made
        it again. Whoever wanted the lock in between could have it.

        :param content: The write's content.
        :param number: Which of the holder's writes it is.
        :param last_etag: The version it replaces.
        :return: The write's ETag, or ``None`` when S3 refused it.
        """
        written = self._write(content, IfMatch=last_etag)
        seen = written.seen
        if written.etag is None:
            if seen is None:
                self._lose("S3 refused its renewal: the lock is gone", within_lease=True)
            elif seen.holder_id != self._holder:
                self._lose(f"S3 refused its renewal: it is another holder's now, {seen.holder}", within_lease=True)
            elif seen.write is None or seen.write < number:
                self._lose(
                    "S3 refused its renewal: the lock was gone, and is an earlier write of this holder's again,"
                    f" {seen.holder}",
                    within_lease=True,
                )
        return written.etag

    def _waited_for_next_try(self, deadline: float, conflict: Optional[ClientError]) -> bool:
        """
        Sleep until the next try at the lock: the poll interval for a busy lock, or the short pause after a 409.

        :param deadline: When the caller's timeout is over, on the lock's clock.
        :param conflict: S3's 409, when that ended the last try.
        :return: ``False`` when no further try may start: the timeout is over, or was over when the sleep returned.
        """
        left = deadline - monotonic()
        if left <= 0:
            return False
        sleep(min(_POLL_INTERVAL if conflict is None else _CONFLICT_PAUSE, left))
        return monotonic() <= deadline

    def _write(self, content: bytes, **condition: str) -> _Written:
        """
        Send a write under a condition, and find out whether it is the lock's content now. It reads and changes
        nothing of the lock's state, so a call of it that was given up does no harm when it ends.

        :param content: The write's content.
        :return: The write's ETag, when S3 took it, or had taken it already: after a 412, a look that finds this
            content there (a lost answer). Otherwise no ETag, and what is in the write's place: after a 412, what
            the look found; after a 404, nothing, without a look, since S3 has said that there is no lock.
        """
        try:
            answer = self._client.put_object(
                Bucket=self._bucket_name, Key=self._key, Body=content, ContentType="application/json", **condition
            )
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code == _NO_SUCH_KEY:
                # Not a lost answer: had S3 taken this write before, the lock would be there.
                return _Written(None)
            if code != _PRECONDITION_FAILED:
                raise
        else:
            return _Written(answer["ETag"])
        seen = self._look()
        if seen is not None and seen.content == content:
            LOG.debug("S3 refused a write of the lock %s that it had taken already", self)
            return _Written(seen.etag)
        return _Written(None, seen)
