"""``S3Bucket.lock()``: taking the lock, taking an expired one over, and giving up."""

import json
import logging
from contextlib import ExitStack

import pytest
from botocore.config import Config

from infrahouse_core.aws.exceptions import (
    IHAWSException,
    IHS3Exception,
    IHS3LockLost,
    IHS3LockTimeout,
)
from infrahouse_core.aws.s3_bucket import S3Bucket
from infrahouse_core.aws.s3_lock import MAX_LEASE, MIN_LEASE, S3Lock
from tests.aws.s3_bucket.fake_s3 import BUCKET, FakeSession, Fault, Race

KEY = "locks/my-resource"
LEASE = MIN_LEASE
TAKERS = 8
ROUNDS = 20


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


@pytest.mark.parametrize(
    "lease",
    [MIN_LEASE - 0.1, 1, 0, -60, MAX_LEASE + 0.5, MAX_LEASE + 1, 10**400, float("inf"), float("nan"), True],
)
def test_lease_outside_its_bounds_is_refused(s3, bucket_of, lease):
    """
    A lease under MIN_LEASE is a ValueError, before any call to S3: it can't be renewed safely. So is one over
    MAX_LEASE, which a taker wouldn't wait for, and one that is no number: with NaN the holder would never give the
    lock up. An integer that is too large for a float is refused like any other lease that is too long.
    """
    holder = s3.client()
    expected = f"lease must be a number of seconds, at least {MIN_LEASE} to be renewed safely and at most {MAX_LEASE}"
    with pytest.raises(ValueError, match=expected):
        with bucket_of(holder).lock(KEY, lease=lease):
            pytest.fail("the block must not run")
    assert holder.calls == []


@pytest.mark.parametrize("lease", [MIN_LEASE, MAX_LEASE])
def test_smallest_and_largest_lease_are_accepted(s3, bucket_of, lease):
    """MIN_LEASE and MAX_LEASE themselves are leases."""
    with bucket_of(s3.client()).lock(KEY, lease=lease) as lock:
        assert json.loads(s3.content(KEY))["lease"] == lease
        assert not lock.lost


@pytest.mark.parametrize("timeout", [-1, -0.001, float("nan")])
def test_timeout_that_is_negative_or_not_a_number_is_refused(s3, bucket_of, timeout):
    """A negative timeout, or NaN, with which no deadline would ever pass, is a ValueError before any call to S3."""
    holder = s3.client()
    with pytest.raises(ValueError, match="timeout must be a number of seconds, 0 or more"):
        with bucket_of(holder).lock(KEY, timeout=timeout):
            pytest.fail("the block must not run")
    assert holder.calls == []


@pytest.mark.parametrize("timeout", [float("inf"), 10**400], ids=["infinity", "an integer too large for a float"])
def test_timeout_without_an_end_waits_until_the_lock_is_free(clock, s3, bucket_of, timeout):
    """
    ``timeout=float("inf")`` is a caller that waits for as long as it takes. So is an integer of more seconds than a
    float holds: it is no OverflowError.
    """
    taker = s3.client()
    holding = ExitStack()
    holding.enter_context(bucket_of(s3.client()).lock(KEY, lease=LEASE))
    taker.faults = [Fault("put_object") for _ in range(99)] + [Fault("put_object", then=holding.close)]
    with bucket_of(taker).lock(KEY, timeout=timeout, lease=LEASE) as taken:
        assert clock.sleeps == [1] * 100
        assert not taken.lost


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


def test_no_try_starts_after_the_timeout_when_a_sleep_returns_late(clock, s3, bucket_of, monkeypatch):
    """
    A caller with a timeout of 5 s whose sleeps of 1 s take 4 s: it tries at 0 s and at 4 s. Its second sleep
    returns at 8 s, after the timeout, and though the lock is free by then, it doesn't try again.
    """
    monkeypatch.setattr("infrahouse_core.aws.s3_lock.sleep", lambda seconds: clock.sleep(seconds + 3))
    taker = s3.client()
    holding = ExitStack()
    holding.enter_context(bucket_of(s3.client()).lock(KEY, lease=LEASE))
    started = clock.monotonic()
    # The holder releases the lock right after the taker's second look.
    taker.faults = [Fault("get_object"), Fault("get_object", then=holding.close)]

    with pytest.raises(IHS3LockTimeout):
        with bucket_of(taker).lock(KEY, timeout=5, lease=LEASE):
            pytest.fail("a try after the timeout took the lock")
    assert [call.at - started for call in taker.made("put_object")] == [0, 4]
    assert clock.monotonic() == started + 8
    assert s3.content(KEY) is None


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
    stale = s3.leave_a_lock(KEY)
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
    s3.leave_a_lock(KEY)
    clock.advance(LEASE - 0.2)  # 14.8 s later, the age reads 15 s
    with pytest.raises(IHS3LockTimeout):
        with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
            pytest.fail("14.8 s isn't a lease of 15 s, though the age reads 15 s")
    clock.advance(0.5)  # 15.3 s later, the age reads 16 s
    with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE) as taken:
        assert not taken.lost


def test_holder_with_a_longer_lease_is_not_taken_over_by_a_caller_with_a_shorter_one(clock, s3, bucket_of):
    """
    A holder with a lease of 120 s renews every 30 s. A caller with a lease of 15 s sees a lock 17 s old, which is
    over its own lease: it judges the lock by the lease its holder wrote into it, and waits.
    """
    taker = s3.client()
    with bucket_of(s3.client()).lock(KEY, lease=120) as held:
        for _ in range(240):
            clock.advance(1)
            with pytest.raises(IHS3LockTimeout):
                with bucket_of(taker).lock(KEY, timeout=0, lease=LEASE):
                    pytest.fail("two holders: the first renews, by its own lease")
            assert not held.lost
    assert all("IfMatch" not in call.arguments for call in taker.made("put_object"))


@pytest.mark.parametrize(
    "holders_lease, takers_lease, taken_over_after",
    [(120, 15, 121), (15, 120, 121), (15.5, 15, 17), (15, 15.5, 17), (MAX_LEASE, 15, MAX_LEASE + 1)],
    ids=[
        "holder's is longer",
        "taker's is longer",
        "holder's has a fraction",
        "taker's has a fraction",
        "holder's is the largest there is",
    ],
)
def test_dead_holders_lock_is_judged_by_the_longer_of_the_two_leases(
    clock, s3, bucket_of, holders_lease, takers_lease, taken_over_after
):
    """A dead holder's lock is taken over a second after the longer lease, the holder's or the taker's: no sooner."""
    with bucket_of(s3.client()).lock(KEY, lease=holders_lease):
        died_with = s3.content(KEY)
    s3.leave_a_lock(KEY, died_with)
    taker = s3.client()

    clock.advance(taken_over_after - 1)
    with pytest.raises(IHS3LockTimeout):
        with bucket_of(taker).lock(KEY, timeout=0, lease=takers_lease):
            pytest.fail("the longer lease isn't over")
    clock.advance(1)
    with bucket_of(taker).lock(KEY, timeout=0, lease=takers_lease) as taken:
        assert not taken.lost


@pytest.mark.parametrize(
    "content",
    [
        b"not JSON\n",
        b"\xff\xfe not text \x00",
        b"[60]\n",
        b"[" * 1024,
        b'{"lease": "600"}\n',
        b'{"lease": true}\n',
        b'{"lease": Infinity}\n',
        b'{"lease": NaN}\n',
        b'{"lease": 0}\n',
        b'{"lease": -600}\n',
        b'{"holder": "x", "lease": 1e308}\n',
        b'{"holder": "x", "lease": ' + b"9" * 400 + b"}",
        b'{"holder": "x", "lease": %d}\n' % (MAX_LEASE + 1),
        b'{"holder": "x", "lease": %d.5}\n' % MAX_LEASE,
    ],
    ids=[
        "not JSON",
        "not text",
        "not an object",
        "1,024 brackets: nested deeper than Python 3.11 follows",
        "lease is a string",
        "lease is a boolean",
        "lease is infinite",
        "lease is NaN",
        "lease is zero",
        "lease is negative",
        "lease is 1e308",
        "lease is an integer too large for a float",
        "lease is a second over the largest",
        "lease is half a second over the largest",
    ],
)
def test_lock_that_does_not_say_its_lease_is_judged_by_the_callers_own(clock, s3, bucket_of, content):
    """
    Content that gives no usable lease doesn't keep a lock: the caller's own lease decides. That goes for content
    that can't be read at all, which raises nothing, and for a lease over MAX_LEASE, which no holder has: whatever
    is written to the key once is replaced after a lease.
    """
    s3.leave_a_lock(KEY, content)
    clock.advance(LEASE + 1)
    with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE) as taken:
        assert not taken.lost


def test_callers_own_write_that_lands_late_is_not_its_lock(clock, s3, bucket_of):
    """
    A create that S3 refused arrives a second time, late, after the holder is gone: a copy that was held up on the
    way. The lock now has the caller's ID, but not its latest write, and nobody knows since when: the caller doesn't
    take it for its own. It waits for the lease, as for anybody's lock.
    """
    taker = s3.client()
    holding = ExitStack()
    holding.enter_context(bucket_of(s3.client()).lock(KEY, lease=LEASE))

    def the_copy_arrives() -> None:
        holding.close()
        s3.client().put_object(
            Bucket=BUCKET, Key=KEY, Body=taker.made("put_object")[0].arguments["Body"], IfNoneMatch="*"
        )

    # After the taker's second look, the holder releases the lock and the copy of the first create lands.
    taker.faults = [Fault("get_object"), Fault("get_object", then=the_copy_arrives)]
    with pytest.raises(IHS3LockTimeout):
        with bucket_of(taker).lock(KEY, timeout=LEASE - 1, lease=LEASE):
            pytest.fail("the caller took a write of unknown age for its lock")
    orphan = json.loads(s3.content(KEY))
    assert (
        orphan["write"] == 1
        and orphan["holder"] == json.loads(taker.made("put_object")[-1].arguments["Body"])["holder"]
    )

    # Once its lease is over, the caller takes it over like any expired lock.
    clock.advance(3)
    with bucket_of(taker).lock(KEY, timeout=0, lease=LEASE) as taken:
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


def test_expired_lock_that_goes_before_the_takeover_is_created_at_the_next_try(clock, s3, bucket_of):
    """
    The expired lock is deleted between the taker's look and its write. S3 answers the takeover with 404: there is
    no lock to replace, which is final, so the taker doesn't look again. Its next try creates the lock.
    """
    s3.leave_a_lock(KEY)
    clock.advance(LEASE + 1)
    taker = s3.client()
    taker.faults = [Fault("get_object", then=lambda: s3.client().delete_object(Bucket=BUCKET, Key=KEY))]
    with bucket_of(taker).lock(KEY, timeout=30, lease=LEASE) as taken:
        assert not taken.lost
        writes = taker.made("put_object")
        assert [call.arguments.get("IfNoneMatch") for call in writes] == ["*", None, "*"]
        assert writes[1].error.response["Error"]["Code"] == "NoSuchKey"
        assert len(taker.made("get_object")) == 1 and clock.sleeps == [1]
        assert json.loads(s3.content(KEY))["write"] == 3
    assert s3.content(KEY) is None


def test_many_threads_at_a_free_lock_have_one_winner(clock, s3, bucket_of):
    """Of many callers that try at the same moment, exactly one creates the lock, every time."""
    s3.jitter = 0.002
    for number in range(ROUNDS):
        key = f"locks/race-{number}"
        winners = Race(clock, TAKERS).run(lambda key=key: bucket_of(s3.client()).lock(key, timeout=0, lease=LEASE))
        assert len(winners) == 1, f"round {number}"
        winners[0].close()
        assert s3.content(key) is None


def test_many_threads_at_an_expired_lock_have_one_winner(clock, s3, bucket_of):
    """Of many callers that see the same expired lock, exactly one takes it over, every time."""
    s3.jitter = 0.002
    for number in range(ROUNDS):
        key = f"locks/race-{number}"
        s3.leave_a_lock(key)
        clock.advance(LEASE + 1)
        winners = Race(clock, TAKERS).run(lambda key=key: bucket_of(s3.client()).lock(key, timeout=0, lease=LEASE))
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
    assert [call.operation for call in holder.calls] == ["put_object"] * 5 + ["get_object", "delete_object"]
    assert s3.content(KEY) is None and not lock.lost
    assert not clock.threads[0].is_alive()

    with pytest.raises(RuntimeError, match="make a new one to take it again"):
        lock.acquire(timeout=0)
    assert len(holder.calls) == 7


def test_session_and_region_hold_for_the_lock(s3):
    """Both of the lock's clients come from the bucket's session, in the bucket's region."""
    session = FakeSession(s3.client())
    with S3Bucket(BUCKET, region="eu-west-1", session=session).lock(KEY, lease=LEASE):
        pass
    assert len(session.asked) == 2
    for asked in session.asked:
        assert asked["service_name"] == "s3" and asked["region_name"] == "eu-west-1"
        assert isinstance(asked["config"], Config)


def test_role_arn_and_region_hold_for_the_lock(s3, monkeypatch):
    """Without a session, both of the lock's clients assume the bucket's role, in the bucket's region."""
    asked = []
    client = s3.client()

    def get_client(service_name, **arguments):
        asked.append({"service_name": service_name, **arguments})
        return client

    monkeypatch.setattr("infrahouse_core.aws.s3_lock.get_client", get_client)
    role_arn = "arn:aws:iam::123456789012:role/lock-user"
    with S3Bucket(BUCKET, region="eu-west-1", role_arn=role_arn).lock(KEY, lease=LEASE):
        pass
    assert len(asked) == 2
    for one in asked:
        assert one["service_name"] == "s3" and one["region"] == "eu-west-1" and one["role_arn"] == role_arn
        assert isinstance(one["config"], Config)


@pytest.mark.parametrize("lease, call_timeout", [(15, 1), (20, 1), (60, 3), (100, 5), (3600, 5)])
def test_locks_clients_have_timeouts_that_follow_the_lease(s3, lease, call_timeout):
    """
    The lock's clients wait for a connection, and for data, a twentieth of the lease, between 1 s and 5 s, not
    botocore's 60 s. One sends a request twice at most; the other, for the create, once. That doesn't bound a
    call: the renewal's own budget does.
    """
    session = FakeSession(s3.client())
    with S3Bucket(BUCKET, session=session).lock(KEY, lease=lease):
        pass
    configs = [asked["config"] for asked in session.asked]
    assert all(config.connect_timeout == call_timeout and config.read_timeout == call_timeout for config in configs)
    assert sorted(config.retries["total_max_attempts"] for config in configs) == [1, 2]
    assert all(config.retries["mode"] == "standard" for config in configs)


def test_create_is_sent_once_and_everything_else_may_be_sent_again(clock, s3):
    """
    Every create goes through the client that sends a request once, so no copy of a create is ever under way.
    The look, the takeover, the renewals and the delete go through the other client.
    """
    sent_once, others = s3.client(), s3.client()
    s3.leave_a_lock(KEY)
    bucket = S3Bucket(BUCKET, session=FakeSession(others, sent_once=sent_once))
    with bucket.lock(KEY, timeout=LEASE + 1, lease=LEASE) as held:
        clock.advance(LEASE)
        assert not held.lost
    assert len(sent_once.calls) == LEASE + 2
    assert all(call.operation == "put_object" and call.arguments["IfNoneMatch"] == "*" for call in sent_once.calls)
    assert all("IfNoneMatch" not in call.arguments for call in others.calls)
    assert {call.operation for call in others.calls} == {"get_object", "put_object", "delete_object"}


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
    s3.leave_a_lock(KEY)
    clock.advance(LEASE + 1)
    with bucket_of(s3.client()).lock(KEY, lease=LEASE):
        holder_id = json.loads(s3.content(KEY))["holder"]
    assert caplog.messages == [
        f"Took the lock {lock_url} as builder-1, PID 4242, holder {holder_id}:"
        r" it was expired, written 16 s ago by b'a holder that died\n'",
        f"Released the lock {lock_url}",
    ]
    assert all(record.levelno == logging.INFO for record in caplog.records)
