"""``S3Bucket.lock()``: lost answers, 409, and the answers of S3 that aren't about the lock."""

import json
import logging

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError

from infrahouse_core.aws.exceptions import IHS3LockLost, IHS3LockTimeout
from infrahouse_core.aws.s3_lock import MIN_LEASE
from tests.aws.s3_bucket.fake_s3 import BUCKET, Errors, FakeS3, Fault

KEY = "locks/my-resource"
LEASE = MIN_LEASE
INTERVAL = 3.75
GIVEN_UP_AFTER = 13


# --- A lost answer: S3 took the write, the answer never arrived, and the same request, sent again, is refused. ---


def test_lost_answer_when_taking(clock, s3, bucket_of):
    """S3 created the lock and refuses the same request sent again: the lock is the caller's, not somebody else's."""
    holder = s3.client()
    holder.faults = [Fault("put_object", answer="again")]
    with bucket_of(holder).lock(KEY, timeout=0, lease=LEASE) as held:
        assert len(s3.written) == 1 and json.loads(s3.written[0])["write"] == 1
        clock.advance(LEASE)
        # The renewals go on with the ETag of the version that S3 had taken.
        assert holder.made("put_object")[1].arguments["IfMatch"] == s3.etag_of(s3.written[0])
        assert all(call.error is None for call in holder.made("put_object")[1:])
        assert not held.lost
    assert s3.content(KEY) is None


def test_lost_answer_when_taking_over(clock, s3, bucket_of):
    """S3 replaced the expired lock and refuses the same request sent again: the lock is the caller's."""
    stale = s3.leave_a_lock(KEY)
    clock.advance(LEASE + 1)
    holder = s3.client()
    holder.faults = [Fault("put_object"), Fault("put_object", answer="again")]
    with bucket_of(holder).lock(KEY, timeout=0, lease=LEASE) as held:
        assert holder.made("put_object")[1].arguments["IfMatch"] == stale
        assert len(s3.written) == 2 and json.loads(s3.written[1])["write"] == 2
        clock.advance(LEASE)
        assert holder.made("put_object")[2].arguments["IfMatch"] == s3.etag_of(s3.written[1])
        assert not held.lost
    assert s3.content(KEY) is None


def test_lost_answer_when_renewing(clock, s3, bucket_of):
    """S3 took a renewal and refuses the same request sent again: the lock isn't lost, and the next renewal works."""
    holder = s3.client()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [Fault("put_object", answer="again")]
        clock.advance(INTERVAL)
        assert holder.made("put_object")[1].error.response["Error"]["Code"] == "PreconditionFailed"
        assert not held.lost
        clock.advance(INTERVAL)
        renewal = holder.made("put_object")[2]
        assert renewal.arguments["IfMatch"] == s3.etag_of(s3.written[1]) and renewal.error is None
        clock.advance(5 * LEASE)
        assert not held.lost
    assert s3.content(KEY) is None


def test_renewal_whose_answer_never_came_is_sent_again_as_it_was(clock, s3, bucket_of):
    """
    S3 took a renewal, and botocore gave up waiting for the answer. The next try sends the same content, S3 refuses
    it, and the look finds it there: the renewal had succeeded. Its lease runs from before the first try was sent.
    """
    holder = s3.client()
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost):
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:

            def cut_off() -> None:
                holder.down = Errors.unreachable

            holder.faults = [
                Fault("put_object", answer=Errors.read_timeout(), after=2),
                Fault("put_object"),
                Fault("get_object", then=cut_off),
            ]
            clock.advance(INTERVAL + 2 + 1)
            first, second = holder.made("put_object")[1:3]
            assert isinstance(first.error, ReadTimeoutError)
            assert second.error.response["Error"]["Code"] == "PreconditionFailed"
            assert first.arguments == second.arguments
            assert len(s3.written) == 2
            assert not held.lost
            # S3 took the renewal at 3.75 s. From then on the holder is cut off.
            clock.advance(started + INTERVAL + GIVEN_UP_AFTER - 0.01 - clock.monotonic())
            assert not held.lost
            clock.advance(0.01)
            assert held.lost


@pytest.mark.parametrize("versioned", [False, True], ids=["unversioned", "versioned"])
def test_lost_answer_when_releasing(clock, s3, bucket_of, versioned):
    """
    S3 deleted the lock and refuses the same request sent again, with 404, or with 412 in a versioned bucket, where
    the deleted lock left a delete marker. Either way no lock is left, and the release succeeded.
    """
    s3.versioned = versioned
    holder = s3.client()
    with bucket_of(holder).lock(KEY, lease=LEASE):
        holder.faults = [Fault("delete_object", answer="again")]
    code = holder.made("delete_object")[0].error.response["Error"]["Code"]
    assert code == ("PreconditionFailed" if versioned else "NoSuchKey")
    assert len(holder.made("delete_object")) == 1
    assert s3.content(KEY) is None
    # The next holder creates the lock over the delete marker.
    with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE) as held:
        clock.advance(LEASE)
        assert not held.lost
    assert s3.content(KEY) is None


def test_release_deletes_the_renewal_whose_answer_never_came(clock, s3, bucket_of):
    """
    The block ends right after S3 took a renewal whose answer never came. The release's look finds the holder's own
    latest write there, a version whose ETag it never got, and deletes that version.
    """
    holder = s3.client()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [Fault("put_object", answer=Errors.read_timeout())]
        clock.advance(INTERVAL)
        assert len(s3.written) == 2
        assert not held.lost
    deletes = holder.made("delete_object")
    assert [call.arguments["IfMatch"] for call in deletes] == [s3.etag_of(s3.written[1])]
    assert deletes[0].error is None
    assert s3.content(KEY) is None


def test_release_deletes_the_last_version_when_a_renewal_never_arrived(clock, s3, bucket_of):
    """
    The block ends right after a renewal that never reached S3. The release's look finds the version before it,
    which is the holder's too, and deletes it.
    """
    holder = s3.client()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [Fault("put_object", lands=False, answer=Errors.read_timeout())]
        clock.advance(INTERVAL)
        assert len(s3.written) == 1
        assert not held.lost
    assert [call.arguments["IfMatch"] for call in holder.made("delete_object")] == [s3.etag_of(s3.written[0])]
    assert s3.content(KEY) is None


# --- 409: another request on the same key was in flight. The request is sent again. ---


def test_conflict_when_taking_is_tried_again(clock, s3, bucket_of):
    """A 409 for the create, then success: the lock is taken, even with timeout=0."""
    holder = s3.client()
    holder.faults = [Fault("put_object", lands=False, answer=Errors.conflict("put_object"))]
    with bucket_of(holder).lock(KEY, timeout=0, lease=LEASE) as held:
        assert not held.lost
        assert len(holder.made("put_object")) == 2
        assert clock.sleeps == [0.2]
    assert s3.content(KEY) is None


def test_conflict_when_renewing_and_releasing_is_tried_again(clock, s3, bucket_of):
    """A 409 for a renewal and one for the delete, then success: the lock is kept, then released."""
    holder = s3.client()
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [Fault("put_object", lands=False, answer=Errors.conflict("put_object"))]
        clock.advance(LEASE)
        assert not held.lost
        # The renewal of 3.75 s was sent again after the pause. The next is due 3.75 s after it was first sent.
        sent_at = [round(call.at - started, 2) for call in holder.made("put_object")]
        assert sent_at == [0, 3.75, 3.95, 7.5, 11.25, 15]
        assert holder.made("put_object")[1].arguments == holder.made("put_object")[2].arguments
        assert len(s3.written) == 5
        holder.faults = [Fault("delete_object", lands=False, answer=Errors.conflict("delete_object"))]
    assert len(holder.made("delete_object")) == 2
    assert s3.content(KEY) is None


def test_conflict_that_ends_within_the_timeout_is_waited_out(clock, s3, bucket_of):
    """Five 409s in a row end one try. A caller with time left tries again a second later, and gets the lock."""
    holder = s3.client()
    holder.faults = [Fault("put_object", lands=False, answer=Errors.conflict("put_object")) for _ in range(5)]
    with bucket_of(holder).lock(KEY, timeout=30, lease=LEASE) as held:
        assert not held.lost
        assert len(holder.made("put_object")) == 6
        assert clock.sleeps == [0.2] * 4 + [1]
    assert s3.content(KEY) is None


@pytest.mark.parametrize("timeout, tries", [(0, 1), (2, 2)])
def test_conflict_that_outlasts_the_timeout_is_raised_as_it_is(clock, s3, bucket_of, timeout, tries):
    """409s to the end of the timeout are S3's error, not a busy lock: nobody is known to hold it."""
    holder = s3.client()
    conflict = Errors.conflict("put_object")
    holder.down = lambda: conflict
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, timeout=timeout, lease=LEASE):
            pytest.fail("the block must not run")
    assert failure.value is conflict
    assert not isinstance(failure.value, IHS3LockTimeout)
    assert len(holder.calls) == 5 * tries


# --- Everything else is raised as it is: a missing permission never looks like a busy lock. ---


def test_403_for_the_create_is_raised_as_it_is(clock, s3, bucket_of):
    """Without s3:PutObject the caller gets S3's 403 at once, not a timeout."""
    holder = s3.client()
    refusal = Errors.access_denied("put_object")
    holder.faults = [Fault("put_object", lands=False, answer=refusal)]
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, timeout=30, lease=LEASE):
            pytest.fail("the block must not run")
    assert failure.value is refusal
    assert len(holder.calls) == 1 and clock.sleeps == []
    assert s3.content(KEY) is None


def test_403_for_the_look_is_raised_as_it_is(clock, s3, bucket_of):
    """Without s3:GetObject, or without s3:ListBucket when no lock is there, the look is a 403: raised, not waited."""
    s3.leave_a_lock(KEY)
    holder = s3.client()
    refusal = Errors.access_denied("get_object")
    holder.faults = [Fault("get_object", lands=False, answer=refusal)]
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, timeout=30, lease=LEASE):
            pytest.fail("the block must not run")
    assert failure.value is refusal
    assert [call.operation for call in holder.calls] == ["put_object", "get_object"] and clock.sleeps == []


def test_403_for_the_takeover_is_raised_as_it_is(clock, s3, bucket_of):
    """A 403 for the write that replaces an expired lock is raised, and the expired lock is as it was."""
    s3.leave_a_lock(KEY)
    clock.advance(LEASE + 1)
    holder = s3.client()
    refusal = Errors.access_denied("put_object")
    holder.faults = [Fault("put_object"), Fault("put_object", lands=False, answer=refusal)]
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, timeout=30, lease=LEASE):
            pytest.fail("the block must not run")
    assert failure.value is refusal
    assert clock.sleeps == []
    assert s3.content(KEY) == b"a holder that died\n"


def test_403_for_the_release_is_raised_as_it_is(s3, bucket_of):
    """Without s3:DeleteObject the block's end raises S3's 403. The lock is left to its lease."""
    holder = s3.client()
    refusal = Errors.access_denied("delete_object")
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE):
            holder.faults = [Fault("delete_object", lands=False, answer=refusal)]
    assert failure.value is refusal
    assert s3.content(KEY) is not None


def test_403_for_the_look_of_the_release_is_raised_as_it_is(s3, bucket_of):
    """The release looks before it deletes. A 403 for that look is raised, and nothing is deleted."""
    holder = s3.client()
    refusal = Errors.access_denied("get_object")
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE):
            holder.faults = [Fault("get_object", lands=False, answer=refusal)]
    assert failure.value is refusal
    assert holder.made("delete_object") == [] and s3.content(KEY) is not None


@pytest.mark.parametrize("operation", ["get_object", "delete_object"])
def test_missing_bucket_at_the_release_is_not_a_released_lock(s3, bucket_of, operation):
    """S3's 404 for the bucket is neither "no lock" at the look nor "deleted" at the delete: it is raised as it is."""
    holder = s3.client()
    refusal = FakeS3.error("NoSuchBucket", 404, "GetObject" if operation == "get_object" else "DeleteObject")
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE):
            holder.faults = [Fault(operation, lands=False, answer=refusal)]
    assert failure.value is refusal


def test_403_for_the_renewals_loses_the_lock_and_is_its_cause(clock, s3, bucket_of, caplog):
    """
    The renewal thread can't raise to the caller: a 403 is logged and tried again like every failure that isn't a
    refusal. When the lease runs out the lock is lost, and the 403 is the cause of IHS3LockLost.
    """
    holder = s3.client()
    caplog.set_level(logging.WARNING, logger="infrahouse_core.aws.s3_lock")
    with pytest.raises(IHS3LockLost) as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            holder.down = lambda: Errors.access_denied("put_object")
            clock.advance(GIVEN_UP_AFTER - 0.01)
            assert not held.lost
            clock.advance(0.01)
            assert held.lost
    assert isinstance(failure.value.__cause__, ClientError)
    assert failure.value.__cause__.response["Error"]["Code"] == "AccessDenied"
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 10 + 1 and all("AccessDenied" in warning for warning in warnings)


def test_look_that_fails_after_a_refused_renewal_is_tried_again(clock, s3, bucket_of):
    """S3 refuses a renewal and the look that would say why fails: nothing is concluded, and the next try finds out."""
    holder = s3.client()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        holder.faults = [
            Fault("put_object", answer="again"),
            Fault("get_object", lands=False, answer=Errors.read_timeout()),
        ]
        clock.advance(INTERVAL)
        assert not held.lost
        clock.advance(1)
        first, second = holder.made("put_object")[1:3]
        assert first.arguments == second.arguments
        assert len(holder.made("get_object")) == 2 and holder.made("get_object")[1].error is None
        clock.advance(5 * LEASE)
        assert not held.lost
        assert len(set(s3.written)) == len(s3.written)


def test_412_for_the_version_s3_shows_is_raised_as_it_is(s3, bucket_of):
    """
    S3 refuses to delete the version it shows as the lock, and after a second look refuses it again: that says
    nothing about the lock, so the second refusal is raised.
    """
    holder = s3.client()
    refusals = [FakeS3.error("PreconditionFailed", 412, "DeleteObject") for _ in range(2)]
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, lease=LEASE):
            holder.faults = [Fault("delete_object", lands=False, answer=refusal) for refusal in refusals]
    assert failure.value is refusals[1]
    assert [call.operation for call in holder.calls] == [
        "put_object",
        "get_object",
        "delete_object",
        "get_object",
        "delete_object",
    ]
    assert s3.content(KEY) is not None


def test_missing_bucket_at_the_look_is_not_a_free_lock(clock, s3, bucket_of):
    """S3 refuses the create and then answers the look with NoSuchBucket: raised as it is, not tried again."""
    s3.leave_a_lock(KEY)
    holder = s3.client()
    refusal = FakeS3.error("NoSuchBucket", 404, "GetObject")
    holder.faults = [Fault("get_object", lands=False, answer=refusal)]
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, timeout=30, lease=LEASE):
            pytest.fail("the block must not run")
    assert failure.value is refusal
    assert len(holder.calls) == 2 and clock.sleeps == []


def test_unreachable_s3_is_not_a_busy_lock(clock, s3, bucket_of):
    """When S3 can't be reached the caller gets botocore's error at once, whatever the timeout."""
    holder = s3.client()
    holder.down = Errors.unreachable
    with pytest.raises(EndpointConnectionError):
        with bucket_of(holder).lock(KEY, timeout=300, lease=LEASE):
            pytest.fail("the block must not run")
    assert len(holder.calls) == 1 and clock.sleeps == []


def test_missing_bucket_is_not_a_busy_lock(clock, s3, bucket_of):
    """S3's 404 for the bucket, NoSuchBucket, isn't its 404 for the lock: it is raised as it is."""
    holder = s3.client()
    refusal = FakeS3.error("NoSuchBucket", 404, "PutObject")
    holder.faults = [Fault("put_object", lands=False, answer=refusal)]
    with pytest.raises(ClientError) as failure:
        with bucket_of(holder).lock(KEY, timeout=300, lease=LEASE):
            pytest.fail("the block must not run")
    assert failure.value is refusal
    assert not isinstance(failure.value, IHS3LockTimeout)
    assert len(holder.calls) == 1 and clock.sleeps == []
