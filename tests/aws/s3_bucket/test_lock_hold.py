"""``S3Bucket.lock()``: holding the lock, losing it, and the end of the block."""

import json
import logging
import threading
from contextlib import ExitStack

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from infrahouse_core.aws.exceptions import IHS3LockLost, IHS3LockTimeout
from infrahouse_core.aws.s3_lock import MIN_LEASE
from tests.aws.s3_bucket.fake_s3 import BUCKET, Errors, Fault

KEY = "locks/my-resource"
LEASE = MIN_LEASE
#: With a lease of 15 s the holder renews every 3.75 s, waits 1.875 s for a renewal's answer, and gives the lock up
#: 13 s after its last write was sent.
INTERVAL = 3.75
BUDGET = 1.875
GIVEN_UP_AFTER = 13


def test_holder_renews_several_times_in_a_lease_on_its_own_last_version(clock, s3, bucket_of):
    """The lock is written again four times in a lease, each time with If-Match on the version before."""
    holder = s3.client()
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        clock.advance(LEASE)
        writes = holder.made("put_object")
        assert [call.at - started for call in writes] == [0, 3.75, 7.5, 11.25, 15]
        assert [call.arguments.get("IfMatch") for call in writes[1:]] == [s3.etag_of(body) for body in s3.written[:-1]]
        assert [json.loads(body)["write"] for body in s3.written] == [1, 2, 3, 4, 5]
        assert len({json.loads(body)["holder"] for body in s3.written}) == 1
        assert not held.lost
    assert holder.made("delete_object")[0].arguments["IfMatch"] == s3.etag_of(s3.written[-1])


def test_holder_that_renews_is_never_taken_over_however_long_it_holds(clock, s3, bucket_of):
    """For twenty leases, a caller that tries every second never gets the lock, and the holder never loses it."""
    taker = s3.client()
    with bucket_of(s3.client()).lock(KEY, lease=LEASE) as held:
        for _ in range(20 * LEASE):
            clock.advance(1)
            with pytest.raises(IHS3LockTimeout):
                with bucket_of(taker).lock(KEY, timeout=0, lease=LEASE):
                    pytest.fail("the holder renews: the lock isn't free")
            assert not held.lost
        held.check()
    assert all("IfMatch" not in call.arguments for call in taker.made("put_object"))
    assert s3.content(KEY) is None


def test_every_write_of_the_lock_has_content_no_other_write_had(clock, s3, bucket_of):
    """No two writes share content, so no two versions share an ETag, across renewals and across holders."""
    for _ in range(3):
        with bucket_of(s3.client()).lock(KEY, lease=LEASE):
            clock.advance(2 * LEASE)
    assert len(s3.written) == 3 * 9
    assert len(set(s3.written)) == len(s3.written)


def test_s3_unreachable_for_a_lease_loses_the_lock_before_another_can_have_it(clock, s3, bucket_of):
    """
    A holder that can't reach S3 takes its lock for lost 13 s after its last write, by its own clock. Nobody can
    take the lock over before the lease is over by S3's clock: at no moment is the lock another caller's while the
    holder still believes it has it.
    """
    holder, taker = s3.client(), s3.client()
    started = clock.monotonic()
    lost_at = taken_at = None
    with pytest.raises(IHS3LockLost):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            holder.down = Errors.unreachable
            while taken_at is None and clock.monotonic() < started + 3 * LEASE:
                clock.advance(0.25)
                if lost_at is None and held.lost:
                    lost_at = clock.monotonic() - started
                try:
                    with bucket_of(taker).lock(KEY, timeout=0, lease=LEASE):
                        assert held.lost, "two holders: the first hasn't taken its lock for lost"
                        taken_at = clock.monotonic() - started
                except IHS3LockTimeout:
                    pass
    assert lost_at == GIVEN_UP_AFTER
    assert taken_at == 15.75  # S3 wrote the lock at 12:00:00.25, so its age reads 16 s from 12:00:16 on.
    assert taken_at - lost_at > 2


def test_s3_back_in_time_and_the_lock_is_not_lost(clock, s3, bucket_of):
    """S3 unreachable for most of a lease, then back: the next renewal succeeds and the lock was never lost."""
    holder, taker = s3.client(), s3.client()
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        clock.advance(1)
        holder.down = Errors.unreachable
        clock.advance_to(started, GIVEN_UP_AFTER - 1.5)
        assert not held.lost
        holder.down = None
        for _ in range(10 * LEASE):
            clock.advance(1)
            assert not held.lost
            with pytest.raises(IHS3LockTimeout):
                with bucket_of(taker).lock(KEY, timeout=0, lease=LEASE):
                    pytest.fail("the holder renewed in time")
        failed = [call for call in holder.made("put_object") if call.error is not None]
        # The renewal of 3.75 s failed, and was tried again every second until S3 was back.
        assert [call.at - started for call in failed] == [3.75, 4.75, 5.75, 6.75, 7.75, 8.75, 9.75, 10.75]
        assert len({call.arguments["Body"] for call in failed}) == 1
    assert s3.content(KEY) is None


def test_s3_back_late_is_followed_by_the_next_renewal_at_once(clock, s3, bucket_of):
    """
    S3 is back at 12.5 s, and every answer takes 0.2 s. The renewal that gets through at 12.75 s was first sent at
    3.75 s, and its lease counts from then: the next renewal goes out as soon as its answer is there, not a quarter of
    a lease later, when it would be too late.
    """
    holder = s3.client()
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        clock.advance(1)
        holder.down = Errors.unreachable
        clock.advance_to(started, 12.5)
        holder.down = None
        holder.faults = [Fault("put_object", after=0.2) for _ in range(40)]
        for _ in range(4 * LEASE):
            clock.advance(1)
            assert not held.lost
        good = [round(call.at - started, 2) for call in holder.made("put_object") if call.error is None]
        assert good[:4] == [0, 12.75, 12.95, 16.7]


def test_slow_take_is_followed_by_a_renewal_at_once(clock, s3, bucket_of):
    """
    S3 creates the lock at once and answers after 9.5 s. The lease counts from before the create was sent, so the
    first renewal goes out as soon as the lock is held, and the lock isn't lost at 13 s.
    """
    holder = s3.client()
    started = clock.monotonic()
    holder.faults = [Fault("put_object", after=9.5)]
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        clock.advance(0)
        assert [call.at - started for call in holder.made("put_object")] == [0, 9.5]
        clock.advance(4 * LEASE)
        assert not held.lost


def test_lease_counts_from_before_the_last_successful_write_was_sent(clock, s3, bucket_of):
    """
    S3 takes a renewal at once and answers 3 s later. The lease runs from when the renewal was sent, not from when
    its answer came: a taker counts from the moment S3 took it.
    """
    holder = s3.client()
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:

            def cut_off() -> None:
                holder.down = Errors.unreachable

            holder.faults = [Fault("put_object", after=3, then=cut_off)]
            clock.advance_to(started, INTERVAL + GIVEN_UP_AFTER - 0.01)
            assert len(s3.written) == 2
            assert not held.lost
            clock.advance(0.01)
            assert held.lost


def test_renewal_that_gets_no_answer_is_given_up_and_tried_again(clock, s3, bucket_of, caplog):
    """
    A renewal never reaches S3 and its call hangs for 100 s, however that may be: botocore's timeouts don't bound a
    call. The renewal thread waits 1.875 s for it, an eighth of the lease, logs that, and tries again a second
    later. That try sends the same write, whose lease counts from 3.75 s, so the next renewal follows soon.
    """
    holder = s3.client()
    started = clock.monotonic()
    caplog.set_level(logging.WARNING, logger="infrahouse_core.aws.s3_lock")
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [Fault("put_object", lands=False, answer=Errors.connect_timeout(), after=100)]
        clock.advance(4 * LEASE)
        assert not held.lost
        writes = holder.made("put_object")
        assert [call.at - started for call in writes[:5]] == [0, 3.75, 6.625, 7.5, 11.25]
        assert writes[1].arguments == writes[2].arguments
        assert [json.loads(body)["write"] for body in s3.written[:4]] == [1, 2, 3, 4]
        assert [record.getMessage() for record in caplog.records] == [
            f"Couldn't renew the lock s3://{BUCKET}/{KEY}, trying again in 1 s:"
            " TimeoutError('no answer within 1.875 s')"
        ]
        # The call that was given up is still out. When it ends, at 103.75 s, nothing comes of it.
        assert writes[1].error is None and not clock.threads[1].ended
        clock.advance(100)
        assert clock.threads[1].ended and len(caplog.records) == 1
        assert not held.lost
    assert s3.content(KEY) is None


def test_renewal_that_s3_took_and_never_answered_is_found_by_the_next_try(clock, s3, bucket_of):
    """
    S3 takes a renewal at once and its answer doesn't come for 100 s. The renewal thread gives the call up after
    1.875 s. The next try sends the same write, S3 refuses it, and the look finds it there: the lock is kept.
    """
    holder = s3.client()
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [Fault("put_object", after=100)]
        clock.advance(4 * LEASE)
        assert not held.lost
        writes = holder.made("put_object")
        assert [call.at - started for call in writes[:4]] == [0, 3.75, 6.625, 7.5]
        assert writes[2].error.response["Error"]["Code"] == "PreconditionFailed"
        assert writes[3].arguments["IfMatch"] == s3.etag_of(s3.written[1])
        assert len(set(s3.written)) == len(s3.written)
        clock.advance(100)
    assert s3.content(KEY) is None


@pytest.mark.parametrize("answer", ["404", "412"])
def test_refusal_that_a_given_up_renewal_learns_of_loses_the_lock(clock, s3, bucket_of, answer):
    """
    The lock is deleted at 3.7 s, and with "412" another caller creates it right then. The renewal of 3.75 s takes
    2 s to reach S3, so the renewal thread gives it up at 5.625 s. At 5.75 s S3 refuses it: with 404, or with 412
    and a look that finds the other holder. Nobody waits for that call any more, yet the holder has lost the lock
    with that answer, before its next try at 6.625 s: from then on its ``check()`` raises, the block's end raises,
    and the other holder's lock is left alone.
    """
    old = s3.client()
    started = clock.monotonic()
    taking = ExitStack()

    def take() -> None:
        taking.enter_context(bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE))

    refused_because = "the lock is gone" if answer == "404" else "it is another holder's now"
    with pytest.raises(IHS3LockLost, match=f"S3 refused its renewal: {refused_because}"):
        with bucket_of(old).lock(KEY, lease=LEASE) as held:
            old.faults = [Fault("put_object", before=2)]
            clock.advance_to(started, 3.7)
            s3.client().delete_object(Bucket=BUCKET, Key=KEY)
            if answer == "412":
                take()
            clock.advance_to(started, 5.7)
            assert not held.lost and not clock.threads[1].ended
            clock.advance_to(started, 5.75)
            assert held.lost
            late = old.made("put_object")[1]
            assert late.error.response["Error"]["Code"] == ("NoSuchKey" if answer == "404" else "PreconditionFailed")
            if answer == "404":
                clock.advance_to(started, 5.8)
                take()
            with pytest.raises(IHS3LockLost):
                held.check()
            new_content = s3.content(KEY)
            # The look of the release will be slow: nothing depends on it.
            old.faults = [Fault("get_object", after=8)]
            clock.advance_to(started, 7)
    # No renewal was sent after the refusal, and the release deleted nothing.
    assert len(old.made("put_object")) == 2 and old.made("delete_object") == []
    assert json.loads(s3.content(KEY))["holder"] == json.loads(new_content)["holder"]
    taking.close()
    assert s3.content(KEY) is None


def test_refusal_learnt_during_the_release_within_the_lease_loses_the_lock(clock, s3, bucket_of):
    """
    The lock is deleted at 4 s, during the block, and the block ends at 5 s without having asked. The renewal of
    3.75 s was held up and given up: the release waits for it, and S3 refuses it with 404 at 12.9 s, while the
    holder's lease still runs. The release's own look is slow and is answered at 13.9 s, after the lease, when a
    missing lock proves nothing. The renewal's answer does: the block's end raises IHS3LockLost.
    """
    holder = s3.client()
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost, match="S3 refused its renewal: the lock is gone"):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            holder.faults = [Fault("put_object", before=9.15), Fault("get_object", after=1)]
            clock.advance_to(started, 4)
            s3.client().delete_object(Bucket=BUCKET, Key=KEY)
            clock.advance_to(started, 5)
            assert not held.lost
    assert clock.monotonic() == started + 13.9
    assert holder.made("put_object")[1].error.response["Error"]["Code"] == "NoSuchKey"
    assert holder.made("delete_object") == [] and not any(thread.is_alive() for thread in clock.threads)


@pytest.mark.parametrize("retries", [1, None], ids=["sent twice", "no count in the answer"])
def test_create_that_may_have_a_copy_under_way_is_replaced_before_the_block_starts(clock, s3, bucket_of, retries):
    """
    S3's answer to the create says that botocore sent it twice, or doesn't say how often: a copy of it may still be
    on its way. Before the block starts, the caller replaces the create's version with a second write, on the
    create's ETag. The renewals are due as always, counted from that write.
    """
    holder = s3.client()
    holder.faults = [Fault("put_object", retries=retries)]
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        assert [json.loads(body)["write"] for body in s3.written] == [1, 2]
        second = holder.made("put_object")[1]
        assert second.arguments["IfMatch"] == s3.etag_of(s3.written[0]) and "IfNoneMatch" not in second.arguments
        clock.advance(LEASE)
        assert [call.at - started for call in holder.made("put_object")] == [0, 0, 3.75, 7.5, 11.25, 15]
        assert not held.lost
    assert s3.content(KEY) is None


def test_block_starts_only_when_a_copy_of_the_create_can_no_longer_pass_for_the_lock(clock, s3, bucket_of):
    """
    The create was sent twice, and a copy of it is still on its way. The second write, which replaces the create's
    version, takes 2 s to reach S3. Meanwhile the lock is deleted, another caller takes it at 0.125 s and releases
    it at 0.5 s, and then the copy arrives and makes the lock again, as the first write. At 2 s the second write
    lands on that. Only then is the lock taken: the block starts at 2 s, when the other caller is long done, and on
    a version that no copy can bring back.
    """
    holder = s3.client()
    holder.faults = [Fault("put_object", retries=1), Fault("put_object", before=2)]
    started = clock.monotonic()
    other_had_it = []
    alarm = clock.event_class()

    def take_it_in_between() -> None:
        alarm.wait(0.125)
        first_write = holder.made("put_object")[0].arguments["Body"]
        s3.client().delete_object(Bucket=BUCKET, Key=KEY)
        with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
            taken_at = clock.monotonic() - started
            alarm.wait(0.375)
        other_had_it.append((taken_at, clock.monotonic() - started))
        s3.client().put_object(Bucket=BUCKET, Key=KEY, Body=first_write, IfNoneMatch="*")

    clock.thread_class(target=take_it_in_between).start()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        assert clock.monotonic() == started + 2
        assert other_had_it == [(0.125, 0.5)]
        assert json.loads(s3.content(KEY))["write"] == 2
        assert s3.written[0] == s3.written[-2] and json.loads(s3.written[0])["write"] == 1
        clock.advance(LEASE)
        assert not held.lost
        held.check()
    assert s3.content(KEY) is None


def test_block_is_not_entered_when_the_creates_version_cannot_be_replaced(clock, s3, bucket_of):
    """
    The create was sent twice. While its version is being replaced, the lock is deleted and another caller takes it
    and keeps it. S3 refuses the second write, and the look finds the other holder: the lock isn't taken, and the
    block doesn't run.
    """
    holder = s3.client()
    holder.faults = [Fault("put_object", retries=1), Fault("put_object", before=2)]
    taking = ExitStack()
    alarm = clock.event_class()

    def take_it_and_keep_it() -> None:
        alarm.wait(0.125)
        s3.client().delete_object(Bucket=BUCKET, Key=KEY)
        taking.enter_context(bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE))

    clock.thread_class(target=take_it_and_keep_it).start()
    with pytest.raises(IHS3LockTimeout):
        with bucket_of(holder).lock(KEY, timeout=0, lease=LEASE):
            pytest.fail("the block must not run")
    second = holder.made("put_object")[1]
    assert second.error.response["Error"]["Code"] == "PreconditionFailed"
    assert len(clock.threads) == 2 and clock.threads[1].name == f"s3-lock:{KEY}" and not clock.threads[1].ended
    other = json.loads(s3.content(KEY))
    assert other["holder"] != json.loads(s3.written[0])["holder"]
    taking.close()
    assert s3.content(KEY) is None


def test_error_of_the_second_write_is_raised_and_the_block_is_not_entered(clock, s3, bucket_of):
    """The create was sent twice and S3 answers the write that replaces its version with 403: raised as it is."""
    holder = s3.client()
    refusal = Errors.access_denied("put_object")
    holder.faults = [Fault("put_object", retries=1), Fault("put_object", lands=False, answer=refusal)]
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, timeout=30, lease=LEASE):
            pytest.fail("the block must not run")
    assert failure.value is refusal
    assert clock.threads == [] and clock.sleeps == []
    assert json.loads(s3.content(KEY))["write"] == 1


def test_lost_answer_of_the_second_write_is_found_before_the_block_starts(clock, s3, bucket_of):
    """The create was sent twice, and S3 takes the write that replaces its version but the answer is lost."""
    holder = s3.client()
    holder.faults = [Fault("put_object", retries=1), Fault("put_object", answer="again")]
    with bucket_of(holder).lock(KEY, timeout=0, lease=LEASE) as held:
        assert [json.loads(body)["write"] for body in s3.written] == [1, 2]
        clock.advance(LEASE)
        assert holder.made("put_object")[2].arguments["IfMatch"] == s3.etag_of(s3.written[1])
        assert not held.lost
    assert s3.content(KEY) is None


def test_takeover_that_was_sent_twice_needs_no_second_write(clock, s3, bucket_of):
    """A copy of a takeover is conditional on the version it replaced, which is gone: it can never land."""
    s3.leave_a_lock(KEY)
    clock.advance(LEASE + 1)
    holder = s3.client()
    holder.faults = [Fault("put_object"), Fault("put_object", retries=1)]
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, timeout=0, lease=LEASE) as held:
        assert [json.loads(body)["write"] for body in s3.written[1:]] == [2]
        clock.advance(LEASE)
        assert [call.at - started for call in holder.made("put_object")] == [0, 0, 3.75, 7.5, 11.25, 15]
        assert not held.lost


def test_copy_of_the_create_that_comes_back_at_once_does_not_hide_a_lost_lock(clock, s3, bucket_of):
    """
    botocore sent the create twice, and a copy of it is still on its way when the lock is taken. At 1 s the lock is
    deleted, and another caller takes it and releases it at 1.5 s. Then the copy arrives and creates the lock again,
    with the content of the holder's first write and so with its ETag. Had that still been the holder's version,
    its next renewal would have gone through. It isn't: the holder replaced it before its block started. The renewal
    of 3.75 s is refused, finds its own earlier write, and the holder has lost the lock.
    """
    holder = s3.client()
    holder.faults = [Fault("put_object", retries=1)]
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost, match="the lock was gone, and is an earlier write of this holder's again"):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            first_write = holder.made("put_object")[0].arguments["Body"]
            clock.advance_to(started, 1)
            assert json.loads(s3.content(KEY))["write"] == 2
            s3.client().delete_object(Bucket=BUCKET, Key=KEY)
            with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
                clock.advance_to(started, 1.5)
            s3.client().put_object(Bucket=BUCKET, Key=KEY, Body=first_write, IfNoneMatch="*")
            assert not held.lost

            clock.advance_to(started, INTERVAL)
            renewal = holder.made("put_object")[2]
            assert renewal.arguments["IfMatch"] == s3.etag_of(s3.written[1])
            assert renewal.error.response["Error"]["Code"] == "PreconditionFailed"
            assert held.lost and s3.content(KEY) == first_write


def test_earlier_write_of_the_holders_that_comes_back_does_not_hide_a_lost_lock(clock, s3, bucket_of):
    """
    A copy of the holder's create is held up on its way: botocore had sent the request twice, and the second was
    answered first. The holder renews at 3.75 s. At 4 s the lock is deleted, and another caller takes it and
    releases it at 4.5 s. Then the copy arrives and creates the lock again, as the holder's first write. The renewal
    of 7.5 s is refused, and its look finds this holder's ID, on a write that is older than the one it replaces. That
    is no continuation of its lock: another caller had it in between, so the holder has lost it.
    """
    holder = s3.client()
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost, match="the lock was gone, and is an earlier write of this holder's again"):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            first_write = holder.made("put_object")[0].arguments["Body"]
            clock.advance_to(started, 4)
            assert json.loads(s3.content(KEY))["write"] == 2
            s3.client().delete_object(Bucket=BUCKET, Key=KEY)
            with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
                clock.advance_to(started, 4.5)
            s3.client().put_object(Bucket=BUCKET, Key=KEY, Body=first_write, IfNoneMatch="*")
            assert not held.lost

            clock.advance_to(started, 7.5)
            renewal = holder.made("put_object")[2]
            assert json.loads(renewal.arguments["Body"])["write"] == 3
            assert renewal.error.response["Error"]["Code"] == "PreconditionFailed"
            assert s3.content(KEY) == first_write
            assert held.lost
            with pytest.raises(IHS3LockLost):
                held.check()
            # The look of the release is slow: the block's end doesn't depend on it.
            holder.faults = [Fault("get_object", after=10)]
    assert len(holder.made("put_object")) == 3 and holder.made("delete_object") == []


def test_given_up_renewal_that_arrives_after_its_write_was_replaced_is_harmless(clock, s3, bucket_of):
    """
    A renewal takes 20 s to reach S3 and is given up. Its write is sent again and the renewals go on. When the old
    request arrives at 23.75 s, S3 refuses it, and the look finds a later write of this very holder: that is no
    refusal of the lock, and the holder keeps it.
    """
    holder = s3.client()
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [Fault("put_object", before=20)]
        clock.advance_to(started, 23.7)
        assert not held.lost and not clock.threads[1].ended
        clock.advance_to(started, 23.75)
        late = holder.made("put_object")[1]
        assert late.at == started + INTERVAL and late.error.response["Error"]["Code"] == "PreconditionFailed"
        assert clock.threads[1].ended and not held.lost
        clock.advance(4 * LEASE)
        assert not held.lost
        held.check()
        assert len({json.loads(body)["holder"] for body in s3.written}) == 1
    assert s3.content(KEY) is None


def test_release_waits_for_a_renewal_that_was_given_up(clock, s3, bucket_of):
    """
    A renewal is held up on its way to S3 for 100 s and given up. The block ends meanwhile. Nothing can interrupt
    that call, so the release waits for it. It arrives at 103.75 s, and S3 takes it, since the lock is still this
    holder's. Then the release looks, and deletes that version. No thread is left, and nothing writes the lock later.
    """
    holder = s3.client()
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [Fault("put_object", before=100)]
        clock.advance_to(started, INTERVAL + 1)
        assert not held.lost
    assert clock.monotonic() == started + INTERVAL + 100
    assert len(clock.threads) == 2 and not any(thread.is_alive() for thread in clock.threads)
    assert not held.lost
    assert len(s3.written) == 2 and s3.content(KEY) is None
    release = holder.made("delete_object")[0]
    assert release.arguments["IfMatch"] == s3.etag_of(s3.written[1]) and release.at == started + INTERVAL + 100
    calls = len(holder.calls)
    clock.advance(10 * LEASE)
    assert len(holder.calls) == calls and len(s3.written) == 2


@pytest.mark.parametrize("failing", ["get_object", "delete_object"])
def test_no_renewal_arrives_after_a_release_that_failed(clock, s3, bucket_of, failing):
    """
    A renewal is held up for 11.25 s and given up, and the block ends at 4.75 s. The release fails with a 403, on
    its look or on its delete, so the lock stays where it is, and the version the renewal is conditional on with it.
    Had the release not waited for that call, it would have written the lock at 15 s, long after the block. The
    release waits: the write lands while the release is still going on, the 403 is raised at 15 s, no thread is left
    and nothing writes the lock after that. The lock goes with its lease, counted from that write.
    """
    holder, taker = s3.client(), s3.client()
    started = clock.monotonic()
    refusal = Errors.access_denied(failing)
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE):
            holder.faults = [Fault("put_object", before=11.25), Fault(failing, lands=False, answer=refusal)]
            clock.advance_to(started, 4.75)
    assert failure.value is refusal
    assert clock.monotonic() == started + 15
    assert len(clock.threads) == 2 and not any(thread.is_alive() for thread in clock.threads)
    assert [call.at - started for call in holder.made("put_object")] == [0, 3.75]
    assert len(s3.written) == 2 and json.loads(s3.content(KEY))["write"] == 2

    calls = len(holder.calls)
    clock.advance_to(started, 30)
    with pytest.raises(IHS3LockTimeout):
        with bucket_of(taker).lock(KEY, timeout=0, lease=LEASE):
            pytest.fail("the lease of the write of 15 s isn't over")
    clock.advance(1)
    with bucket_of(taker).lock(KEY, timeout=0, lease=LEASE) as taken:
        assert not taken.lost
    assert len(holder.calls) == calls
    assert len({json.loads(body)["holder"] for body in s3.written[:2]}) == 1 and len(s3.written) == 3


def test_release_that_waited_past_its_lease_leaves_the_next_holders_lock_alone(clock, s3, bucket_of):
    """
    The block ends at 4.75 s, with the lock, and the release waits 100 s for a renewal that was given up. The lease
    runs out meanwhile, and at 20 s another caller takes the lock over, as it may. The late renewal is refused. The
    release finds the other holder's lock, deletes nothing and raises nothing: the block had the lock to its end.
    """
    holder = s3.client()
    started = clock.monotonic()
    taking = ExitStack()
    alarm = clock.event_class()

    def take_over_at_20_seconds() -> None:
        alarm.wait(20 - 4.75)
        taking.enter_context(bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE))

    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [Fault("put_object", before=100)]
        clock.advance_to(started, 4.75)
        assert not held.lost
        clock.thread_class(target=take_over_at_20_seconds).start()
    assert clock.monotonic() == started + INTERVAL + 100
    assert not held.lost
    late = holder.made("put_object")[1]
    assert late.at == started + INTERVAL and late.error.response["Error"]["Code"] == "PreconditionFailed"
    assert holder.made("delete_object") == []
    assert json.loads(s3.content(KEY))["holder"] != json.loads(s3.written[0])["holder"]
    taking.close()
    assert s3.content(KEY) is None


def test_failed_renewal_is_logged_and_tried_again(clock, s3, bucket_of, caplog):
    """A renewal that fails, but isn't refused, is a WARNING and another try a second later."""
    holder = s3.client()
    started = clock.monotonic()
    caplog.set_level(logging.WARNING, logger="infrahouse_core.aws.s3_lock")
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [Fault("put_object", lands=False, answer=Errors.read_timeout())]
        clock.advance(INTERVAL + 1)
        assert [call.at - started for call in holder.made("put_object")] == [0, 3.75, 4.75]
        assert not held.lost
    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert caplog.messages[0].startswith(f"Couldn't renew the lock s3://{BUCKET}/{KEY}, trying again in 1 s: ")
    assert "Read timeout" in caplog.messages[0]


def test_holder_that_slept_through_its_lease_knows_on_waking_without_s3(clock, s3, bucket_of):
    """
    The holder's host is suspended for longer than the lease. Its clock counts the sleep. Another caller takes the
    lock over meanwhile. When the host wakes, before the old holder's renewal thread has run and before any call to
    S3, ``lost`` is true and ``check()`` raises: at no moment do both believe they have the lock.
    """
    old, new = s3.client(), s3.client()
    leaving = ExitStack()
    held = leaving.enter_context(bucket_of(old).lock(KEY, lease=LEASE))
    clock.advance(1)
    calls = len(old.calls)
    assert not held.lost

    clock.suspend(LEASE + 2)
    with bucket_of(new).lock(KEY, timeout=0, lease=LEASE) as taken:
        assert held.lost and not taken.lost
        with pytest.raises(IHS3LockLost, match="no write of it has succeeded for 13 s of its 15 s lease"):
            held.check()
        assert len(old.calls) == calls and len(clock.threads[0].joining) == 0 and not clock.threads[0].ended

        # The old holder's thread wakes for its renewal, which is due, and sends nothing.
        clock.advance(INTERVAL)
        assert len(old.calls) == calls and clock.threads[0].ended
        with pytest.raises(IHS3LockLost):
            leaving.close()
        assert old.made("delete_object") == []
        assert not taken.lost
    assert s3.content(KEY) is None


@pytest.mark.parametrize("asleep, lost_on_waking", [(11.99, False), (12, True)])
def test_time_asleep_counts_towards_the_lease(clock, s3, bucket_of, asleep, lost_on_waking):
    """
    The lock is 1 s old when its holder's host goes to sleep. After 12 s asleep the holder wakes 13 s after its last
    write, and has lost the lock; a hundredth of a second sooner it hasn't.
    """
    leaving = ExitStack()
    held = leaving.enter_context(bucket_of(s3.client()).lock(KEY, lease=LEASE))
    clock.advance(1)
    clock.suspend(asleep)
    assert held.lost is lost_on_waking
    if lost_on_waking:
        with pytest.raises(IHS3LockLost):
            leaving.close()
    else:
        leaving.close()
    assert s3.content(KEY) is None


def test_old_holder_comes_back_and_s3_refuses_its_renewal(clock, s3, bucket_of):
    """
    A holder's virtual machine is frozen from outside for longer than the lease: its clock stood still, so it can't
    know. Another caller takes the lock over. Back, the old holder's renewal is refused, so it learns that it lost the
    lock; its release finds the new holder's lock and leaves it alone.
    """
    old, new = s3.client(), s3.client()
    leaving = ExitStack()
    held = leaving.enter_context(bucket_of(old).lock(KEY, lease=LEASE))
    s3.skip(LEASE + 2)
    assert not held.lost

    with bucket_of(new).lock(KEY, timeout=0, lease=LEASE) as taken:
        new_content = s3.content(KEY)
        assert json.loads(new_content)["write"] == 2

        clock.advance(INTERVAL)
        renewal = old.made("put_object")[1]
        assert renewal.arguments["IfMatch"] == s3.etag_of(s3.written[0])
        assert renewal.error.response["Error"]["Code"] == "PreconditionFailed"
        assert held.lost
        with pytest.raises(IHS3LockLost, match="S3 refused its renewal: it is another holder's now"):
            held.check()

        with pytest.raises(IHS3LockLost, match="S3 refused its renewal"):
            leaving.close()
        assert old.made("delete_object") == []

        # The new holder's lock is as it was, but for its own renewal.
        assert json.loads(s3.content(KEY))["holder"] == json.loads(new_content)["holder"]
        assert not taken.lost
        assert len(old.made("put_object")) == 2
        clock.advance(5 * LEASE)
        assert not taken.lost
        assert len(old.made("put_object")) == 2
    assert s3.content(KEY) is None


def test_old_holder_comes_back_and_s3_refuses_its_release(clock, s3, bucket_of):
    """
    The old holder's block ends, and its release still sees its own lock. Before its delete arrives, another caller
    takes the lock over: S3 refuses the delete, which was on the old holder's version, and the new holder's lock
    stays. The old holder learns from it that it lost the lock.
    """
    old, new = s3.client(), s3.client()
    leaving = ExitStack()
    held = leaving.enter_context(bucket_of(old).lock(KEY, lease=LEASE))
    s3.skip(LEASE + 2)
    taking = ExitStack()

    def take_over() -> None:
        taking.enter_context(bucket_of(new).lock(KEY, timeout=0, lease=LEASE))

    old.faults = [Fault("get_object", then=take_over)]
    with pytest.raises(IHS3LockLost, match="at its release, it was another holder's"):
        leaving.close()
    release = old.made("delete_object")[0]
    assert release.arguments["IfMatch"] == s3.etag_of(s3.written[0])
    assert release.error.response["Error"]["Code"] == "PreconditionFailed"
    assert held.lost and len(old.made("delete_object")) == 1

    assert json.loads(s3.content(KEY))["write"] == 2
    taking.close()
    assert s3.content(KEY) is None


def test_release_tells_a_holder_that_never_asked_that_its_lock_is_anothers(clock, s3, bucket_of):
    """
    The old holder's block ends before its next renewal: its release finds another holder's lock, deletes nothing,
    and the block's end raises IHS3LockLost.
    """
    old = s3.client()
    leaving = ExitStack()
    held = leaving.enter_context(bucket_of(old).lock(KEY, lease=LEASE))
    s3.skip(LEASE + 2)

    with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE) as taken:
        assert not held.lost
        with pytest.raises(IHS3LockLost, match="at its release, it was another holder's"):
            leaving.close()
        assert held.lost
        assert len(old.made("put_object")) == 1 and old.made("delete_object") == []
        assert not taken.lost and s3.content(KEY) is not None
    assert s3.content(KEY) is None


def test_release_tells_a_holder_that_never_asked_that_its_lock_is_gone(clock, s3, bucket_of):
    """
    While the old holder's virtual machine was frozen, and its clock with it, another caller took the lock over, did
    its work and released it. The old holder's block ends before its next renewal: its release finds no lock, so it
    wasn't alone, and the block's end raises IHS3LockLost.
    """
    old = s3.client()
    leaving = ExitStack()
    held = leaving.enter_context(bucket_of(old).lock(KEY, lease=LEASE))
    s3.skip(LEASE + 2)
    with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
        pass
    assert s3.content(KEY) is None and not held.lost

    with pytest.raises(IHS3LockLost, match="at its release, the lock was gone"):
        leaving.close()
    assert held.lost and old.made("delete_object") == []


def test_calls_that_hang_do_not_keep_the_holder_from_knowing(clock, s3, bucket_of):
    """
    S3 can't be reached and every call hangs for 5 s before it fails. Each renewal is given up after 1.875 s and
    tried again a second later. ``lost`` asks the clock, not the thread: it is true at 13 s, while two calls are
    still out.
    """
    holder = s3.client()
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost) as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            holder.down, holder.down_for = Errors.connect_timeout, 5
            clock.advance_to(started, GIVEN_UP_AFTER - 0.01)
            assert not held.lost
            clock.advance(0.01)
            assert held.lost
            tries = holder.made("put_object")[1:]
            assert [call.at - started for call in tries] == [3.75, 6.625, 9.5, 12.375]
            assert [call.error is None for call in tries] == [False, False, True, True]
            holder.down_for = 0
    assert isinstance(failure.value.__cause__, TimeoutError)
    assert len(holder.made("put_object")) == 5
    # The two calls that were out end by themselves.
    clock.advance(10)
    assert all(thread.ended for thread in clock.threads)
    assert len(s3.written) == 1


@pytest.mark.parametrize("answer", ["412", "409"])
def test_takeover_during_a_slow_delete_is_no_loss(clock, s3, bucket_of, answer):
    """
    The block ends at 1 s, with the lock, and the release's look finds it. The delete then takes 16 s: it is held up
    on its way, or S3 answers it late with 409. The lease runs out meanwhile, and another caller takes the lock
    over at 16 s, as it may. The delete is refused, or sent again after a look, and the next look finds the other
    holder's lock. That look comes after the lease, so it is no loss: the old context exits normally, having deleted
    nothing, and the new holder's lock is as it was.
    """
    holder = s3.client()
    started = clock.monotonic()
    taking = ExitStack()
    alarm = clock.event_class()

    def take_over_at_16_seconds() -> None:
        alarm.wait(15)
        taking.enter_context(bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE))

    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        clock.advance_to(started, 1)
        if answer == "412":
            holder.faults = [Fault("delete_object", before=16)]
        else:
            holder.faults = [Fault("delete_object", lands=False, answer=Errors.conflict("delete_object"), after=16)]
        clock.thread_class(target=take_over_at_16_seconds).start()
    assert not held.lost
    held.check()
    looks, deletes = holder.made("get_object"), holder.made("delete_object")
    assert [call.at - started for call in looks] == [1, 17 if answer == "412" else 17.25]
    assert len(deletes) == 1 and deletes[0].arguments["IfMatch"] == s3.etag_of(s3.written[0])
    assert deletes[0].error.response["Error"]["Code"] == (
        "PreconditionFailed" if answer == "412" else "ConditionalRequestConflict"
    )
    # The new holder's lock is there, and it is still its holder's.
    new_holder = json.loads(s3.content(KEY))
    assert new_holder["holder"] != json.loads(s3.written[0])["holder"] and new_holder["write"] >= 2
    clock.advance(LEASE)
    assert json.loads(s3.content(KEY))["holder"] == new_holder["holder"]
    taking.close()
    assert s3.content(KEY) is None


def test_block_that_ended_with_the_lock_is_not_told_it_lost_it_during_the_release(clock, s3, bucket_of):
    """
    The block ends at 12.5 s, with the lock, while a renewal waits for an answer. The release waits for the renewal
    thread, and for the two calls it gave up, until the last of them fails at 17.375 s: past the 13 s at which the
    lock would have been given up. That is the release's time, not the block's: the block held the lock to its end,
    so nothing is raised, and the lock is deleted.
    """
    holder = s3.client()
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.down, holder.down_for = Errors.read_timeout, 5
        clock.advance_to(started, 12.5)
        assert not held.lost
        # The renewals sent at 9.5 s and 12.375 s are still out. S3 is back for what comes after them.
        holder.down = None
    assert clock.monotonic() == started + 12.375 + 5
    assert not held.lost
    assert not any(thread.is_alive() for thread in clock.threads)
    assert s3.content(KEY) is None and len(s3.written) == 1


def test_lost_lock_stays_lost_and_is_never_written_again(clock, s3, bucket_of):
    """Once the lease ran out, S3 coming back changes nothing: the holder doesn't renew, and ``lost`` stays true."""
    holder = s3.client()
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            holder.down = Errors.unreachable
            clock.advance_to(started, GIVEN_UP_AFTER)
            assert held.lost
            holder.down = None
            written = len(s3.written)
            for _ in range(5 * LEASE):
                clock.advance(1)
                assert held.lost
            assert len(s3.written) == written == 1
            assert all(not thread.is_alive() for thread in clock.threads)
    # The lock was still this holder's in S3, so the end of the block deleted it.
    assert s3.content(KEY) is None


def test_renewal_answered_after_the_lease_ran_out_is_too_late(clock, s3, bucket_of):
    """
    No renewal gets through until 11.5 s. S3 takes the one of 11.75 s, but its answer comes at 13.25 s, after the
    holder had to give the lock up at 13 s. The lock is lost and stays lost, and is not written again; the end of the
    block deletes the version S3 took.
    """
    holder = s3.client()
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost, match="no write of it has succeeded for 13 s of its 15 s lease"):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            holder.down = Errors.unreachable
            clock.advance_to(started, 11.5)
            holder.down = None
            holder.faults = [Fault("put_object", after=1.5)]
            clock.advance_to(started, GIVEN_UP_AFTER - 0.01)
            assert len(s3.written) == 2
            assert not held.lost
            clock.advance(0.01)
            assert held.lost
            clock.advance(5 * LEASE)
            assert held.lost
            assert len(s3.written) == 2
            assert holder.made("put_object")[-1].at == started + 11.75
            assert holder.made("put_object")[-1].error is None
    assert holder.made("delete_object")[0].arguments["IfMatch"] == s3.etag_of(s3.written[1])
    assert s3.content(KEY) is None


def test_renewal_answered_too_late_loses_the_lock_though_nobody_asked_meanwhile(clock, s3, bucket_of):
    """
    The same late answer, and nobody reads ``lost`` between 13 s and the answer. From 13 s on the holder couldn't
    know that it had the lock, so the lock is lost all the same: what ``lost`` says doesn't depend on who asked when.
    """
    holder = s3.client()
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            holder.down = Errors.unreachable
            clock.advance_to(started, 11.5)
            holder.down = None
            holder.faults = [Fault("put_object", after=1.5)]
            clock.advance_to(started, 14)
            assert len(s3.written) == 2 and holder.made("put_object")[-1].error is None
            assert held.lost
            clock.advance(5 * LEASE)
            assert len(s3.written) == 2
    assert s3.content(KEY) is None


def test_lock_that_is_gone_is_lost(clock, s3, bucket_of):
    """
    Somebody deletes the lock's object. S3 answers the next renewal with 404: there is no lock. That is final, so
    the holder has lost the lock with that answer, without a look at the lock.
    """
    holder = s3.client()
    with pytest.raises(IHS3LockLost, match="S3 refused its renewal: the lock is gone"):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            s3.client().delete_object(Bucket=BUCKET, Key=KEY)
            assert not held.lost
            clock.advance(INTERVAL)
            assert holder.made("put_object")[1].error.response["Error"]["Code"] == "NoSuchKey"
            assert held.lost and holder.made("get_object") == []
            clock.advance(LEASE)
            assert len(holder.made("put_object")) == 2
    assert s3.content(KEY) is None


@pytest.mark.parametrize("look", ["slow", "failing"])
def test_renewal_answered_with_404_loses_the_lock_whatever_a_look_would_say(clock, s3, bucket_of, look):
    """
    The lock's object is deleted, and the holder's next look at the lock would take 20 s, or fail. The renewal of
    3.75 s is answered with 404, and the holder has lost the lock right then: it doesn't wait for a look to tell it.
    Another caller creates the lock at 4.75 s. At no moment do both believe they have it. The old block ends with
    IHS3LockLost, and the new holder's lock is as it was.
    """
    old, new = s3.client(), s3.client()
    started = clock.monotonic()
    slow_or_failing = (
        Fault("get_object", after=20)
        if look == "slow"
        else Fault("get_object", lands=False, answer=Errors.read_timeout())
    )
    with pytest.raises(IHS3LockLost, match="S3 refused its renewal: the lock is gone"):
        with bucket_of(old).lock(KEY, lease=LEASE) as held:
            s3.client().delete_object(Bucket=BUCKET, Key=KEY)
            old.faults = [slow_or_failing]
            clock.advance_to(started, INTERVAL)
            assert held.lost and old.made("get_object") == []
            with pytest.raises(IHS3LockLost):
                held.check()

            clock.advance_to(started, 4.75)
            taking = ExitStack()
            taken = taking.enter_context(bucket_of(new).lock(KEY, timeout=0, lease=LEASE))
            assert held.lost and not taken.lost
            new_content = s3.content(KEY)
    # The old holder's release looked, slowly or not at all, and deleted nothing.
    assert old.made("delete_object") == [] and len(old.made("put_object")) == 2
    assert json.loads(s3.content(KEY))["holder"] == json.loads(new_content)["holder"]
    assert not taken.lost
    taking.close()
    assert s3.content(KEY) is None


def test_failure_that_was_overcome_is_not_the_cause_of_a_later_loss(clock, s3, bucket_of):
    """
    A renewal fails once and the next succeeds. Much later the holder's process doesn't run for a lease: the lock is
    lost by the clock, and the old failure, long overcome, is not given as its cause.
    """
    holder = s3.client()
    with pytest.raises(IHS3LockLost) as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            holder.faults = [Fault("put_object", lands=False, answer=Errors.read_timeout())]
            clock.advance(3 * LEASE)
            assert not held.lost and holder.made("put_object")[1].error is not None
            # The process is stopped for a lease: the clock moves, the renewal thread doesn't run.
            clock.now += LEASE
            assert held.lost
    assert failure.value.__cause__ is None


def test_renewal_that_fails_in_an_unusual_way_is_tried_again_too(clock, s3, bucket_of, caplog):
    """
    A failure that is neither S3's answer nor botocore's own error, as when botocore can't refresh the credentials
    and raises a RuntimeError, isn't a refusal either: it is logged and the renewal is tried again a second later,
    with the same write.
    """
    holder = s3.client()
    started = clock.monotonic()
    caplog.set_level(logging.WARNING, logger="infrahouse_core.aws.s3_lock")
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [Fault("put_object", lands=False, answer=RuntimeError("the credentials are still expired"))]
        clock.advance(4 * LEASE)
        assert not held.lost
        writes = holder.made("put_object")
        assert [call.at - started for call in writes[:4]] == [0, 3.75, 4.75, 7.5]
        assert writes[1].arguments == writes[2].arguments and writes[2].error is None
    assert [record.getMessage() for record in caplog.records] == [
        f"Couldn't renew the lock s3://{BUCKET}/{KEY}, trying again in 1 s:"
        " RuntimeError('the credentials are still expired')"
    ]
    assert s3.content(KEY) is None


def test_renewal_that_keeps_failing_in_an_unusual_way_loses_the_lock_with_that_cause(clock, s3, bucket_of):
    """The same failure at every try: the lock is lost when the lease runs out, with the failure as its cause."""
    holder = s3.client()
    bug = RuntimeError("the credentials are still expired")
    with pytest.raises(IHS3LockLost) as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            holder.down = lambda: bug
            clock.advance(GIVEN_UP_AFTER - 0.01)
            assert not held.lost and len(holder.made("put_object")) == 11
            clock.advance(0.01)
            assert held.lost
            clock.advance(LEASE)
            assert len(holder.made("put_object")) == 11
            assert clock.threads[0].ended
    assert failure.value.__cause__ is bug


@pytest.mark.parametrize("content", [b"not a lock\n", b"[1, 2]\n", b'{"holder": 7}\n'])
def test_lock_that_was_overwritten_is_lost(clock, s3, bucket_of, content):
    """
    Somebody writes something else over the lock's object. S3 refuses the next renewal, and the look finds content
    that doesn't name this holder: the lock is lost, and the release leaves that object alone.
    """
    holder = s3.client()
    with pytest.raises(IHS3LockLost, match="S3 refused its renewal: it is another holder's now"):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            s3.client().put_object(Bucket=BUCKET, Key=KEY, Body=content)
            clock.advance(INTERVAL)
            assert held.lost
    assert s3.content(KEY) == content and holder.made("delete_object") == []


def test_lost_error_names_the_lock_and_has_the_last_failure_as_its_cause(clock, s3, bucket_of):
    """``check()`` raises IHS3LockLost, which says why, and what kept the lock from being renewed."""
    holder = s3.client()
    with pytest.raises(IHS3LockLost) as at_the_end:
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            held.check()
            holder.down = Errors.unreachable
            clock.advance(GIVEN_UP_AFTER)
            with pytest.raises(IHS3LockLost) as checked:
                held.check()
    for failure in (checked, at_the_end):
        assert str(failure.value) == (
            f"Lost the lock s3://{BUCKET}/{KEY}: no write of it has succeeded for 13 s of its 15 s lease"
        )
        assert isinstance(failure.value.__cause__, EndpointConnectionError)


def test_lost_asks_the_clock_and_not_s3(clock, s3, bucket_of):
    """``lost`` and ``check()`` make no call: they turn true by the clock alone, between two renewals."""
    holder = s3.client()
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            holder.down = Errors.unreachable
            clock.advance_to(started, GIVEN_UP_AFTER - 0.5)
            calls = len(holder.calls)
            assert not held.lost
            held.check()
            # No renewal is due in this half second: nothing runs but the clock.
            clock.now += 0.5
            assert held.lost
            with pytest.raises(IHS3LockLost):
                held.check()
            assert len(holder.calls) == calls


def test_block_that_ends_normally_after_the_lock_was_lost_raises_at_its_end(clock, s3, bucket_of):
    """A caller that never asked must not believe it was alone: the block's end raises IHS3LockLost."""
    holder = s3.client()
    finished = []
    with pytest.raises(IHS3LockLost):
        with bucket_of(holder).lock(KEY, lease=LEASE):
            holder.down = Errors.unreachable
            clock.advance(2 * LEASE)
            finished.append("the block ran to its end")
    assert finished


def test_block_that_raises_releases_the_lock(clock, s3, bucket_of):
    """The block's own exception goes through, and the lock is released."""
    holder = s3.client()
    with pytest.raises(RuntimeError, match="the build failed"):
        with bucket_of(holder).lock(KEY, lease=LEASE):
            clock.advance(LEASE)
            raise RuntimeError("the build failed")
    assert s3.content(KEY) is None
    assert len(holder.made("delete_object")) == 1


def test_exception_of_the_block_is_not_replaced_when_the_lock_was_lost(clock, s3, bucket_of):
    """The block raises after the lock was lost: its own exception goes through, not IHS3LockLost."""
    holder = s3.client()
    with pytest.raises(RuntimeError, match="the build failed") as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            holder.down = Errors.unreachable
            clock.advance(2 * LEASE)
            assert held.lost
            raise RuntimeError("the build failed")
    assert failure.value.__cause__ is None and failure.value.__context__ is None


def test_exception_of_the_block_is_not_replaced_by_an_error_of_the_release(s3, bucket_of, caplog):
    """The block raises and S3 refuses the delete with 403: the block's exception goes through, the 403 is logged."""
    holder = s3.client()
    caplog.set_level(logging.WARNING, logger="infrahouse_core.aws.s3_lock")
    with pytest.raises(RuntimeError, match="the build failed") as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE):
            holder.faults = [Fault("delete_object", lands=False, answer=Errors.access_denied("delete_object"))]
            raise RuntimeError("the build failed")
    assert failure.value.__context__ is None
    assert len(caplog.messages) == 1 and "AccessDenied" in caplog.messages[0]
    assert caplog.messages[0].startswith(f"Couldn't delete the lock s3://{BUCKET}/{KEY}")


def test_no_thread_is_left_and_nothing_writes_the_lock_after_the_block(clock, s3, bucket_of):
    """When the block is over the renewal thread has ended, and so has each renewal's call. Nothing writes the lock."""
    holder = s3.client()
    before = threading.active_count()
    with bucket_of(holder).lock(KEY, lease=LEASE):
        clock.advance(LEASE)
        assert threading.active_count() == before + 1
        assert clock.threads[0].name == f"s3-lock:{KEY}" and clock.threads[0].daemon and not clock.threads[0].ended
        # Each of the four renewals had a thread of its own, which is gone.
        assert [thread.name for thread in clock.threads[1:]] == [f"s3-lock-call:{KEY}"] * 4
        assert all(thread.ended and thread.daemon for thread in clock.threads[1:])
    assert threading.active_count() == before
    assert not any(thread.is_alive() for thread in clock.threads)
    calls = len(holder.calls)
    assert holder.calls[-1].operation == "delete_object"
    clock.advance(10 * LEASE)
    assert len(holder.calls) == calls
    assert s3.content(KEY) is None


def test_release_waits_for_a_renewal_that_is_under_way(clock, s3, bucket_of):
    """
    The block ends while a renewal waits for S3's answer. The release lets the thread finish first, and deletes the
    version that renewal wrote: the delete is the lock's last request, and no thread is left.
    """
    holder = s3.client()
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, lease=LEASE):
        holder.faults = [Fault("put_object", after=1)]
        clock.advance_to(started, INTERVAL + 0.5)
        assert len(s3.written) == 2 and len(holder.calls) == 2
    assert not any(thread.is_alive() for thread in clock.threads)
    # The answer came 1 s after the renewal was sent, and only then was the delete sent.
    release = holder.calls[-1]
    assert release.operation == "delete_object" and release.at == started + INTERVAL + 1
    assert release.arguments["IfMatch"] == s3.etag_of(s3.written[1]) and release.error is None
    assert len(holder.made("delete_object")) == 1
    assert s3.content(KEY) is None


def test_no_thread_is_left_when_the_release_fails(clock, s3, bucket_of):
    """S3 refuses the delete with 403: the error is raised as it is, the thread has ended, nothing is written."""
    holder = s3.client()
    refusal = Errors.access_denied("delete_object")
    before = threading.active_count()
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE):
            clock.advance(LEASE)
            holder.faults = [Fault("delete_object", lands=False, answer=refusal)]
    assert failure.value is refusal
    assert threading.active_count() == before
    written = len(s3.written)
    clock.advance(10 * LEASE)
    assert len(s3.written) == written
    assert s3.content(KEY) is not None
