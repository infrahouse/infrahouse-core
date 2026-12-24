"""``S3Bucket.lock()``: taking the lock, taking an expired one over, and giving up."""

import json
import logging
import threading
from contextlib import ExitStack
from typing import Callable, List

import pytest
from botocore.config import Config

from infrahouse_core.aws.exceptions import (
    IHAWSException,
    IHS3Exception,
    IHS3LockLost,
    IHS3LockTimeout,
)
from infrahouse_core.aws.s3_bucket import S3Bucket
from infrahouse_core.aws.s3_lock import MIN_LEASE, S3Lock
from tests.aws.s3_bucket.fake_s3 import (
    BUCKET,
    FakeS3,
    FakeS3Client,
    FakeSession,
    Fault,
    LockClock,
)

KEY = "locks/my-resource"
LEASE = MIN_LEASE
TAKERS = 8
ROUNDS = 20


def _leave_a_lock(s3: FakeS3, key: str = KEY, content: bytes = b"a holder that died\n") -> str:
    """Write a lock as a holder does that then dies: nobody renews it. Returns its ETag."""
    return s3.client().put_object(Bucket=BUCKET, Key=key, Body=content, IfNoneMatch="*")["ETag"]


def _race(clock: LockClock, s3: FakeS3, bucket_of: Callable[[FakeS3Client], S3Bucket], key: str) -> List[ExitStack]:
    """Let TAKERS threads try for one lock at the same moment, once each. Returns the winners, still holding it."""
    gate = threading.Barrier(TAKERS)
    winners: List[ExitStack] = []
    failures: List[BaseException] = []

    def attempt() -> None:
        holding = ExitStack()
        gate.wait()
        try:
            holding.enter_context(bucket_of(s3.client()).lock(key, timeout=0, lease=LEASE))
        except IHS3LockTimeout:
            return
        except BaseException as error:  # pylint: disable=broad-exception-caught
            failures.append(error)
            return
        winners.append(holding)

    threads = [threading.Thread(target=attempt) for _ in range(TAKERS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    clock.wait_for_threads()
    assert not failures
    return winners


def test_takes_a_free_lock_and_releases_it(clock, s3, bucket_of, monkeypatch):
    """The lock is created with If-None-Match, names its holder while it is held, and is deleted with If-Match."""
    monkeypatch.setattr("infrahouse_core.aws.s3_lock.socket.gethostname", lambda: "builder-1")
    monkeypatch.setattr("infrahouse_core.aws.s3_lock.os.getpid", lambda: 4242)
    holder = s3.client()

    with bucket_of(holder).lock(KEY, timeout=30, lease=60) as lock:
        content = json.loads(s3.content(KEY))
        assert content["host"] == "builder-1"
        assert content["pid"] == 4242
        assert content["lease"] == 60
        assert content["write"] == 1
        assert len(content["holder"]) == 32
        assert not lock.lost
        lock.check()

    assert s3.content(KEY) is None
    created, deleted = holder.made("put_object")[0], holder.made("delete_object")[0]
    assert created.arguments["IfNoneMatch"] == "*" and "IfMatch" not in created.arguments
    assert deleted.arguments["IfMatch"] == s3.etag_of(s3.written[-1])
    assert clock.sleeps == []
    # A lock that was released wasn't lost, however much later one asks.
    clock.advance(10 * 60)
    assert not lock.lost
    lock.check()


@pytest.mark.parametrize("lease", [MIN_LEASE - 0.1, 1, 0, -60])
def test_lease_too_small_to_renew_is_refused(s3, bucket_of, lease):
    """A lease under MIN_LEASE is a ValueError, before any call to S3."""
    holder = s3.client()
    with pytest.raises(ValueError, match=f"lease must be at least {MIN_LEASE} seconds"):
        with bucket_of(holder).lock(KEY, lease=lease):
            pytest.fail("the block must not run")
    assert holder.calls == []


def test_smallest_lease_is_accepted(s3, bucket_of):
    """MIN_LEASE itself is a lease."""
    with bucket_of(s3.client()).lock(KEY, lease=MIN_LEASE) as lock:
        assert not lock.lost


def test_negative_timeout_is_refused(s3, bucket_of):
    """A negative timeout is a ValueError, before any call to S3."""
    holder = s3.client()
    with pytest.raises(ValueError, match="timeout must not be negative"):
        with bucket_of(holder).lock(KEY, timeout=-1):
            pytest.fail("the block must not run")
    assert holder.calls == []


def test_timeout_zero_tries_once_and_does_not_wait(clock, s3, bucket_of):
    """With timeout=0 a busy lock is one attempt and no sleep."""
    taker = s3.client()
    with bucket_of(s3.client()).lock(KEY, lease=LEASE) as held:
        started = clock.monotonic()
        with pytest.raises(IHS3LockTimeout):
            with bucket_of(taker).lock(KEY, timeout=0, lease=LEASE):
                pytest.fail("the block must not run")
        assert clock.sleeps == [] and clock.monotonic() == started
        assert len(taker.made("put_object")) == 1
        assert not held.lost


def test_timeout_runs_out_with_a_named_error(clock, s3, bucket_of):
    """A lock that stays busy raises IHS3LockTimeout after the timeout: an S3 error of ours, naming lock and holder."""
    taker = s3.client()
    with bucket_of(s3.client()).lock(KEY, lease=LEASE) as held:
        started = clock.monotonic()
        with pytest.raises(IHS3LockTimeout) as failure:
            with bucket_of(taker).lock(KEY, timeout=4.5, lease=LEASE):
                pytest.fail("the block must not run")
        assert clock.sleeps == [1, 1, 1, 1, 0.5] and clock.monotonic() == started + 4.5
        assert len(taker.made("put_object")) == 6
        assert not held.lost
        holder_id = json.loads(s3.content(KEY))["holder"]

    assert isinstance(failure.value, IHS3Exception) and isinstance(failure.value, IHAWSException)
    assert not isinstance(failure.value, (IHS3LockLost, OSError))
    assert f"s3://{BUCKET}/{KEY}" in str(failure.value) and "4.5 seconds" in str(failure.value)
    assert holder_id in str(failure.value)


def test_lock_released_while_a_caller_waits_is_taken(clock, s3, bucket_of):
    """A caller that waits gets the lock at its next try after the holder released it."""
    taker = s3.client()
    holding = ExitStack()
    holding.enter_context(bucket_of(s3.client()).lock(KEY, lease=LEASE))
    # The holder leaves right after the taker's third refused write.
    taker.faults = [Fault("put_object"), Fault("put_object"), Fault("put_object", then=holding.close)]

    with bucket_of(taker).lock(KEY, timeout=30, lease=LEASE) as taken:
        assert clock.sleeps == [1, 1, 1]
        assert not taken.lost
        assert json.loads(s3.content(KEY))["write"] == 4

    assert s3.content(KEY) is None


@pytest.mark.parametrize("phase", [0.0, 0.3, 0.749, 0.75, 0.999])
def test_dead_holders_lock_is_taken_over_after_the_lease_and_not_before(clock, s3, bucket_of, phase):
    """
    A lock nobody renews stays its holder's for the whole lease, wherever in S3's second it was written, and is
    another caller's one second after that at the latest.
    """
    clock.advance(phase)
    stale = _leave_a_lock(s3)
    taker = s3.client()

    clock.advance(LEASE)
    with pytest.raises(IHS3LockTimeout):
        with bucket_of(taker).lock(KEY, timeout=0, lease=LEASE):
            pytest.fail("the lease isn't over")
    assert [call.arguments.get("IfMatch") for call in taker.made("put_object")] == [None]

    clock.advance(1)
    with bucket_of(taker).lock(KEY, timeout=0, lease=LEASE) as taken:
        assert not taken.lost
        assert json.loads(s3.content(KEY))["lease"] == LEASE
    # The second try created nothing: it replaced the version whose age it had read.
    assert [call.arguments.get("IfMatch") for call in taker.made("put_object")] == [None, None, stale]
    assert s3.content(KEY) is None


def test_age_is_s3s_own_and_a_second_of_it_is_not_trusted(clock, s3, bucket_of):
    """
    The age is Date minus Last-Modified, in whole seconds, so it can read a second more than the time that passed.
    A lock written at the very end of one of S3's seconds reads LEASE + 1 s old after LEASE + 0.3 s.
    """
    clock.advance(0.749)  # S3's clock: 12:00:00.999
    _leave_a_lock(s3)
    clock.advance(LEASE - 0.2)  # 14.8 s later, the age reads 15 s
    with pytest.raises(IHS3LockTimeout):
        with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
            pytest.fail("14.8 s isn't a lease of 15 s, though the age reads 15 s")
    clock.advance(0.5)  # 15.3 s later, the age reads 16 s
    with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE) as taken:
        assert not taken.lost


def test_takeover_is_refused_when_the_holder_renewed_between_the_look_and_the_write(clock, s3, bucket_of):
    """
    A holder whose host was suspended has a lock that reads expired. It wakes and renews between a taker's look at
    the age and the taker's write: S3 refuses the takeover, and the lock stays the holder's.
    """
    holder, taker = s3.client(), s3.client()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        s3.skip(LEASE + 2)  # The holder's host slept: S3's clock moved on, the holder's didn't.
        # Right after the taker's look, the holder's renewal thread wakes up and renews.
        taker.faults = [Fault("get_object", then=lambda: clock.advance(LEASE / 4))]

        with pytest.raises(IHS3LockTimeout):
            with bucket_of(taker).lock(KEY, timeout=0, lease=LEASE):
                pytest.fail("the holder renewed: the lock isn't the taker's")

        # The taker's write was on the version whose age it had read, the holder's first, and S3 refused it.
        takeover = taker.made("put_object")[1]
        assert takeover.arguments["IfMatch"] == s3.etag_of(s3.written[0])
        assert takeover.error.response["Error"]["Code"] == "PreconditionFailed"
        assert len(holder.made("put_object")) == 2 and len(s3.written) == 2
        assert json.loads(s3.content(KEY))["write"] == 2
        assert not held.lost
    assert s3.content(KEY) is None


def test_many_threads_at_a_free_lock_have_one_winner(clock, s3, bucket_of):
    """Of many callers that try at the same moment, exactly one creates the lock, every time."""
    s3.jitter = 0.002
    for number in range(ROUNDS):
        key = f"locks/race-{number}"
        winners = _race(clock, s3, bucket_of, key)
        assert len(winners) == 1, f"round {number}"
        winners[0].close()
        assert s3.content(key) is None


def test_many_threads_at_an_expired_lock_have_one_winner(clock, s3, bucket_of):
    """Of many callers that see the same expired lock, exactly one takes it over, every time."""
    s3.jitter = 0.002
    for number in range(ROUNDS):
        key = f"locks/race-{number}"
        _leave_a_lock(s3, key)
        clock.advance(LEASE + 1)
        winners = _race(clock, s3, bucket_of, key)
        assert len(winners) == 1, f"round {number}"
        assert json.loads(s3.content(key))["write"] == 2
        winners[0].close()
        assert s3.content(key) is None


def test_taking_that_takes_the_whole_lease_is_not_a_lock(clock, s3, bucket_of):
    """When S3 took the write but its answer came after the lease ran out, the block doesn't run and the lock goes."""
    holder = s3.client()
    holder.faults = [Fault("put_object", after=LEASE - 1)]
    with pytest.raises(IHS3LockLost, match="no write of it has succeeded for 13 s of its 15 s lease"):
        with bucket_of(holder).lock(KEY, lease=LEASE):
            pytest.fail("the block must not run")
    assert s3.content(KEY) is None
    assert clock.threads == []


def test_lock_object_is_for_one_acquire_and_one_release(clock, s3):
    """
    ``S3Lock`` by itself: a release before the lock is taken does nothing, and the lock is renewed all the same; a
    second release sends nothing; and a lock that was released isn't taken again with the same object.
    """
    holder = s3.client()
    lock = S3Lock(BUCKET, KEY, LEASE, session=FakeSession(holder))
    lock.release()
    assert holder.calls == [] and not lock.lost

    lock.acquire(timeout=0)
    clock.advance(LEASE)
    assert len(s3.written) == 5 and not lock.lost
    lock.release()
    lock.release()
    assert [call.operation for call in holder.calls] == ["put_object"] * 5 + ["delete_object"]
    assert s3.content(KEY) is None and not lock.lost
    assert not clock.threads[0].is_alive()

    with pytest.raises(RuntimeError, match="make a new one to take it again"):
        lock.acquire(timeout=0)
    assert len(holder.calls) == 6


def test_session_and_region_hold_for_the_lock(s3):
    """The lock's client comes from the bucket's session, in the bucket's region."""
    session = FakeSession(s3.client())
    with S3Bucket(BUCKET, region="eu-west-1", session=session).lock(KEY, lease=LEASE):
        pass
    assert len(session.asked) == 1
    assert session.asked[0]["service_name"] == "s3" and session.asked[0]["region_name"] == "eu-west-1"
    assert isinstance(session.asked[0]["config"], Config)


def test_role_arn_and_region_hold_for_the_lock(s3, monkeypatch):
    """Without a session, the lock's client assumes the bucket's role, in the bucket's region."""
    asked = []

    def get_client(service_name, **arguments):
        asked.append({"service_name": service_name, **arguments})
        return s3.client()

    monkeypatch.setattr("infrahouse_core.aws.s3_lock.get_client", get_client)
    role_arn = "arn:aws:iam::123456789012:role/lock-user"
    with S3Bucket(BUCKET, region="eu-west-1", role_arn=role_arn).lock(KEY, lease=LEASE):
        pass
    assert len(asked) == 1
    assert asked[0]["service_name"] == "s3" and asked[0]["region"] == "eu-west-1" and asked[0]["role_arn"] == role_arn
    assert isinstance(asked[0]["config"], Config)


@pytest.mark.parametrize("lease, call_timeout", [(15, 1), (20, 1), (60, 3), (100, 5), (3600, 5)])
def test_one_hanging_call_cannot_outlast_the_lease(s3, lease, call_timeout):
    """The lock's client has timeouts that follow the lease, and one retry: a call hangs for a third of it at most."""
    session = FakeSession(s3.client())
    with S3Bucket(BUCKET, session=session).lock(KEY, lease=lease):
        pass
    config = session.asked[0]["config"]
    assert config.connect_timeout == call_timeout and config.read_timeout == call_timeout
    assert config.retries == {"total_max_attempts": 2, "mode": "standard"}
    longest_call = 2 * (config.connect_timeout + config.read_timeout) + 1
    assert longest_call <= lease / 3


def test_log_says_who_took_the_lock_how_and_that_it_was_released(clock, s3, bucket_of, monkeypatch, caplog):
    """INFO: the holder and whether the lock was free or expired, then the release."""
    monkeypatch.setattr("infrahouse_core.aws.s3_lock.socket.gethostname", lambda: "builder-1")
    monkeypatch.setattr("infrahouse_core.aws.s3_lock.os.getpid", lambda: 4242)
    caplog.set_level(logging.INFO, logger="infrahouse_core.aws.s3_lock")
    lock_url = f"s3://{BUCKET}/{KEY}"

    with bucket_of(s3.client()).lock(KEY, lease=LEASE):
        holder_id = json.loads(s3.content(KEY))["holder"]
    assert caplog.messages == [
        f"Took the lock {lock_url} as builder-1, PID 4242, holder {holder_id}: it was free",
        f"Released the lock {lock_url}",
    ]

    caplog.clear()
    _leave_a_lock(s3)
    clock.advance(LEASE + 1)
    with bucket_of(s3.client()).lock(KEY, lease=LEASE):
        holder_id = json.loads(s3.content(KEY))["holder"]
    assert caplog.messages == [
        f"Took the lock {lock_url} as builder-1, PID 4242, holder {holder_id}:"
        " it was expired, written 16 s ago by a holder that died",
        f"Released the lock {lock_url}",
    ]
    assert all(record.levelno == logging.INFO for record in caplog.records)
