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
  never take a lock over before its holder gives it up.
- **Release.** A look, then ``DeleteObject`` with ``If-Match``, so nobody deletes another holder's lock. A lock that
  is gone or another holder's at that look was lost.

**The lease, on both sides.** A lock's age is S3's own: the ``Date`` header of an answer minus its
``Last-Modified``, both in whole seconds. So the age can read up to a second more than the time since the write, and
a taker waits until the age less :data:`_S3_TIME_RESOLUTION` is the lease: by then a whole lease has passed, by S3's
clock, since S3 took the holder's last write. The holder counts on its monotonic clock, from *before* it sent the
first attempt of that write, which is no later than when S3 took it, and gives the lock up a margin before the lease
is over: :data:`_MARGIN` seconds, or :data:`_MARGIN_SHARE` of the lease if that is more. The holder therefore takes
its lock for lost at least that margin before anybody can take it over. The margin is for a holder's clock that runs
slow and for S3's servers not agreeing on the time.

**A lost answer.** S3 can take a write whose answer never arrives. The same request is then sent again, by botocore
or by the renewal thread, and S3 refuses it, because the first one landed. So a refused write is followed by a look:
if the lock's content is this holder's latest write, the write succeeded. A write whose outcome isn't known keeps its
content and its start time until it is.
"""

from __future__ import annotations

import json
import math
import os
import socket
import uuid
from contextlib import closing
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from logging import getLogger
from threading import Event, Lock, Thread
from time import monotonic, sleep
from typing import Any, Callable, Dict, Optional, Tuple

from boto3 import Session
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from infrahouse_core.aws import get_client
from infrahouse_core.aws.exceptions import IHS3LockLost, IHS3LockTimeout

LOG = getLogger(__name__)

#: The smallest lease, in seconds. With the lock's client (:data:`_CALL_ATTEMPTS` attempts, timeouts of
#: :data:`_MIN_CALL_TIMEOUT` s) one call can hang for 5 s. A lease of 15 s is renewed after 3.75 s and given up after
#: 13 s, which leaves time for one renewal that hangs and for the next one.
MIN_LEASE = 15

# S3's answers that aren't failures. Every other error is raised as it is.
#: 412: the condition didn't hold. For ``If-None-Match: *`` the object exists; for ``If-Match`` it is another version
#: (or, in a versioned bucket, a delete marker).
_PRECONDITION_FAILED = "PreconditionFailed"
#: 404: there is no object. S3 answers so only to a caller with ``s3:ListBucket``; without it, 403.
_NO_SUCH_KEY = "NoSuchKey"
#: 409: another request on the same key was in flight. The request is sent again.
_CONFLICT = "ConditionalRequestConflict"
#: The two answers by which S3 refuses a conditional write.
_REFUSALS = frozenset({"PreconditionFailed", "NoSuchKey"})

#: How many times a request that S3 answers with 409 is sent, and the pause between two of them, in seconds.
_CONFLICT_ATTEMPTS = 5
_CONFLICT_PAUSE = 0.2

#: Seconds between two tries to take a lock that somebody holds.
_POLL_INTERVAL = 1.0

#: The holder writes the lock again every lease / _RENEWALS_PER_LEASE seconds.
_RENEWALS_PER_LEASE = 4
#: Seconds before a renewal that failed, but wasn't refused, is tried again.
_RETRY_PAUSE = 1.0

#: The resolution of S3's ``Date`` and ``Last-Modified``, in seconds: an age can read that much more than it is.
_S3_TIME_RESOLUTION = 1.0
#: The holder gives the lock up this many seconds before its lease is over, or this share of the lease if that is
#: more.
_MARGIN = 2.0
_MARGIN_SHARE = 0.05

#: The lock's client: its connect and read timeouts are this share of the lease, within the two bounds, in seconds.
#: botocore's defaults, 60 s each, would let one hanging call outlast a lease.
_CALL_TIMEOUT_SHARE = 0.05
_MIN_CALL_TIMEOUT = 1.0
_MAX_CALL_TIMEOUT = 5.0
#: The lock's client sends a request that failed once more, so that one error of S3's doesn't fail a caller.
_CALL_ATTEMPTS = 2

#: A lock is far smaller. No more than this is read of whatever is at the lock's key.
_MAX_CONTENT = 1024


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
        """What the content says about who wrote it, for a log or an error message."""
        return self.content.decode("utf-8", errors="replace").strip()

    @property
    def lease(self) -> float:
        """The lease its holder wrote into it, in seconds, or 0 when the content doesn't say."""
        try:
            lease = json.loads(self.content).get("lease")
        except (ValueError, AttributeError):
            return 0.0
        if isinstance(lease, bool) or not isinstance(lease, (int, float)) or not math.isfinite(lease):
            return 0.0
        return float(lease)


class S3Lock:  # pylint: disable=too-many-instance-attributes
    """
    One holder's hold on a lock in S3. Use it through :meth:`infrahouse_core.aws.s3_bucket.S3Bucket.lock`, which
    takes it, gives it to the ``with`` block and releases it.

    An object is for one :meth:`acquire` and one :meth:`release`.

    :param bucket_name: The bucket the lock is in.
    :param key: The lock's whole key in the bucket. The key is the lock's alone: an object there that wasn't written
        for a lease is taken for an expired lock and replaced.
    :param lease: How long the lock outlives a holder that died, in seconds, at least :data:`MIN_LEASE`. A caller
        that finds the lock held judges it by its holder's lease, or by its own if that is longer.
    :param region: AWS region of the bucket.
    :param role_arn: IAM role to assume for the lock's S3 client. Ignored when ``session`` is given.
    :param session: A boto3 session to make the lock's S3 client from, instead of
        :func:`infrahouse_core.aws.get_client`.
    :raise ValueError: If ``lease`` is too small to be renewed safely.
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
        if lease < MIN_LEASE:
            raise ValueError(f"lease must be at least {MIN_LEASE} seconds to be renewed safely: {lease}")
        self._bucket_name = bucket_name
        self._key = key
        self._lease = lease
        self._region = region
        self._role_arn = role_arn
        self._session = session
        self._client_instance: Optional[BaseClient] = None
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

    def __str__(self) -> str:
        return f"s3://{self._bucket_name}/{self._key}"

    # --- Public properties ---

    @property
    def lost(self) -> bool:
        """
        Whether the holder lost the lock: S3 refused a renewal, or no write of the lock has succeeded for a lease,
        less the margin, by this host's monotonic clock. It makes no call to S3. Once lost, the lock stays lost.

        ``False`` doesn't make the next step safe: the lock can be lost right after the answer. Work that must not
        be done twice needs a condition of its own, such as an upload with ``If-None-Match``.
        """
        return self._lost_by_now()

    # --- Public methods ---

    def acquire(self, timeout: float = 30) -> None:
        """
        Take the lock and start renewing it.

        :param timeout: How long to try, in seconds. ``0`` tries once and doesn't wait.
        :raise IHS3LockTimeout: If the lock was another holder's for the whole timeout.
        :raise IHS3LockLost: If taking the lock took the whole lease. The lock is deleted again.
        :raise ValueError: If ``timeout`` is negative.
        :raise RuntimeError: If this object had the lock before.
        :raise ClientError: For every answer of S3's that isn't about the lock, e.g. a missing permission, and at
            once. Also S3's 409, when it still answers so at the end of the timeout.
        :raise BotoCoreError: If S3 can't be reached.

        An error that is raised after S3 took the caller's write leaves that lock to its lease.
        """
        if timeout < 0:
            raise ValueError(f"timeout must not be negative: {timeout}")
        if self._etag is not None:
            raise RuntimeError(f"This S3Lock had the lock {self} before: make a new one to take it again")
        deadline = monotonic() + timeout
        while True:
            conflict = None
            try:
                how, seen = self._take()
            except ClientError as error:
                code = error.response["Error"]["Code"]
                if code != _CONFLICT:
                    raise
                # Others are writing the key right now: that is a reason to try again, as a busy lock is.
                how, seen, conflict = None, None, error
            if how is not None:
                break
            left = deadline - monotonic()
            if left <= 0:
                if conflict is not None:
                    raise conflict
                held_by = "it was released while this try was under way" if seen is None else f"held by {seen.holder}"
                raise IHS3LockTimeout(f"Failed to take the lock {self} in {timeout:g} seconds: {held_by}")
            LOG.debug("The lock %s is busy, waiting: %s", self, "just released" if seen is None else seen.holder)
            sleep(min(_POLL_INTERVAL, left))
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
        delete is sent, so nothing writes the lock after it.

        The clock is asked once more, first: the block is over, and the time the release itself takes doesn't lose
        the lock. S3 still can: a lock that is gone, or another holder's, when the release looks at it was lost.

        A lock that is lost is not an error here: :meth:`check` says so afterwards. Without a lock to release, it
        does nothing: before :meth:`acquire`, or a second time.

        :param quiet: Log an error of the delete instead of raising it, for a caller that is already raising
            another. The lease then ends the lock.
        :raise ClientError: If S3 refuses the delete for a reason that isn't about the lock, unless ``quiet`` or the
            lock is lost.
        :raise BotoCoreError: If S3 can't be reached, unless ``quiet`` or the lock is lost.
        """
        self._lost_by_now()
        with self._state:
            if self._etag is None or self._released:
                return
            self._released = True
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        try:
            not_this_holders = self._delete()
        except (ClientError, BotoCoreError) as error:
            with self._state:
                lost = self._lost is not None
            if not (quiet or lost):
                raise
            LOG.warning("Couldn't delete the lock %s, its lease will end it: %s", self, error)
            return
        if not_this_holders is None:
            LOG.info("Released the lock %s", self)
        else:
            LOG.warning("Didn't release the lock %s: %s", self, not_this_holders)
            self._lose(f"at its release, {not_this_holders}")

    # --- Private properties ---

    @property
    def _client(self) -> BaseClient:
        """The lock's own S3 client: short timeouts, and the bucket's region, role and session."""
        if self._client_instance is None:
            call_timeout = min(_MAX_CALL_TIMEOUT, max(_MIN_CALL_TIMEOUT, self._lease * _CALL_TIMEOUT_SHARE))
            config = Config(
                connect_timeout=call_timeout,
                read_timeout=call_timeout,
                retries={"total_max_attempts": _CALL_ATTEMPTS, "mode": "standard"},
            )
            if self._session is not None:
                self._client_instance = self._session.client("s3", region_name=self._region, config=config)
            else:
                self._client_instance = get_client("s3", region=self._region, role_arn=self._role_arn, config=config)
            LOG.debug("Created the S3 client of the lock %s in %s region", self, self._client_instance.meta.region_name)
        return self._client_instance

    @property
    def _margin(self) -> float:
        """How long before the end of its lease the holder gives the lock up, in seconds."""
        return max(_MARGIN, self._lease * _MARGIN_SHARE)

    @property
    def _name(self) -> str:
        """The holder, for the log."""
        return f"{self._host}, PID {self._pid}, holder {self._holder}"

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

    def _delete(self) -> Optional[str]:
        """
        Delete the lock if it is still this holder's: a look, then a delete on the version the look found.

        :return: ``None`` when the lock was this holder's and is deleted. That includes a delete that finds no lock
            after the look had found this holder's: S3 had deleted it and the answer was lost (404, or, in a
            versioned bucket, 412 for the delete marker and no lock at the next look). Otherwise what the look found
            in its place, for the log.
        """
        seen_own = False
        refused: Optional[str] = None
        while True:
            seen = self._look()
            if seen is None:
                return None if seen_own else "the lock was gone"
            if seen.etag != self._etag and seen.content != self._content:
                return f"it was another holder's, {seen.holder}"
            seen_own = True
            try:
                self._send(self._client.delete_object, IfMatch=seen.etag)
                return None
            except ClientError as error:
                code = error.response["Error"]["Code"]
                if code == _NO_SUCH_KEY:
                    return None
                if code != _PRECONDITION_FAILED or seen.etag == refused:
                    # The second 412 for one version: S3 refuses the version it shows, which says nothing about
                    # the lock.
                    raise
            refused = seen.etag

    def _expired(self, seen: _Version) -> bool:
        """
        Whether a whole lease has passed, by S3's clock, since S3 took the write of this version: the lease its
        holder wrote into it, or this caller's own if that is longer.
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
            except (ClientError, BotoCoreError) as error:
                with self._state:
                    self._cause = error
                LOG.warning("Couldn't renew the lock %s, trying again in %g s: %s", self, _RETRY_PAUSE, error)
                wait = _RETRY_PAUSE
                continue
            except Exception as error:
                # Not S3's answer and not botocore's failure: nothing renews the lock from here on. The holder
                # learns it now, with the reason, and the thread ends with the error.
                self._lose(f"its renewal thread ended with {error!r}", error)
                raise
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

    def _lose(self, reason: str, cause: Optional[Exception] = None) -> None:
        """Take the lock for lost, for good. Only the first reason counts."""
        with self._state:
            first = self._lost is None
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

    def _put(self, **condition: str) -> Optional[str]:
        """
        Send the write in progress under a condition.

        :return: The ETag S3 gave it, or ``None`` when S3 refused it: another version is there (412), or none (404).
        """
        try:
            answer = self._send(
                self._client.put_object, Body=self._content, ContentType="application/json", **condition
            )
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code in _REFUSALS:
                return None
            raise
        return answer["ETag"]

    def _renew(self) -> None:
        """
        Write the lock again, on the holder's own last version. A write whose outcome isn't known yet is sent again
        as it was, so that S3's refusal of it can be told from a lost answer.
        """
        if self._settled:
            self._begin_write()
        etag, seen = self._write(IfMatch=self._etag)
        self._settled = True
        if etag is None:
            whose = "the lock is gone" if seen is None else f"it is another holder's now, {seen.holder}"
            self._lose(f"S3 refused its renewal: {whose}")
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

    def _send(self, call: Callable[..., Dict[str, Any]], **arguments: Any) -> Dict[str, Any]:
        """Make a call on the lock's key. While S3 answers 409, another request was in flight: send it again."""
        attempts = 0
        while True:
            attempts += 1
            try:
                return call(Bucket=self._bucket_name, Key=self._key, **arguments)
            except ClientError as error:
                code = error.response["Error"]["Code"]
                if code != _CONFLICT or attempts == _CONFLICT_ATTEMPTS:
                    raise
            sleep(_CONFLICT_PAUSE)

    def _take(self) -> Tuple[Optional[str], Optional[_Version]]:
        """
        Try once to take the lock: create it, or replace the version that expired.

        :return: How it was taken, ``"free"`` or ``"expired"``, with the expired version; or ``None`` with the
            version that holds it (``None`` when it was released between the write and the look).
        """
        self._begin_write()
        etag, seen = self._write(IfNoneMatch="*")
        how = "free"
        if etag is None and seen is not None and self._expired(seen):
            expired = seen
            self._begin_write()
            etag, seen = self._write(IfMatch=expired.etag)
            how = "expired"
            if etag is not None:
                seen = expired
        self._settled = True
        if etag is None:
            return None, seen
        with self._state:
            self._etag = etag
            self._expires = self._sent + self._lease - self._margin
        return how, seen

    def _write(self, **condition: str) -> Tuple[Optional[str], Optional[_Version]]:
        """
        Send the write in progress under a condition, and find out whether it is the lock's content now.

        :return: The write's ETag, when S3 took it or had taken it already (a lost answer). Otherwise ``None`` and
            what a look found in its place, ``None`` for no lock.
        """
        etag = self._put(**condition)
        if etag is not None:
            return etag, None
        seen = self._look()
        if seen is not None and seen.content == self._content:
            LOG.debug("S3 refused a write of the lock %s that it had taken already", self)
            return seen.etag, None
        return None, seen
