"""``S3Bucket.lock()``: what is at the lock's key is chosen by whoever wrote it, and is never trusted."""

import json
import logging
from types import SimpleNamespace

import pytest

from infrahouse_core.aws import s3_lock
from infrahouse_core.aws.exceptions import IHS3LockLost, IHS3LockTimeout
from infrahouse_core.aws.s3_lock import MAX_LEASE, MIN_LEASE
from tests.aws.s3_bucket.fake_s3 import BUCKET

KEY = "locks/my-resource"
LEASE = MIN_LEASE
#: With a lease of 15 s the holder renews every 3.75 s.
INTERVAL = 3.75

#: Content that made a call raise: a lease that is an integer too large for a float, and brackets nested deeper than
#: Python 3.11 follows them.
LEASE_TOO_LARGE_FOR_A_FLOAT = b'{"holder": "x", "lease": ' + b"9" * 400 + b"}"
NESTED_TOO_DEEP = b"[" * 1024


@pytest.fixture(name="as_python_3_11")
def _as_python_3_11(monkeypatch) -> None:
    """
    Read deeply nested JSON as Python 3.11 does, on any Python: ``json.loads()`` raises RecursionError for it, where
    Python 3.12 and later raise a JSONDecodeError, which is a ValueError.
    """

    def loads(content: bytes) -> object:
        if content.startswith(b"[[[["):
            raise RecursionError("maximum recursion depth exceeded while decoding a JSON array from a unicode string")
        return json.loads(content)

    monkeypatch.setattr(s3_lock, "json", SimpleNamespace(loads=loads, dumps=json.dumps))


def test_content_nested_too_deep_does_not_keep_a_lock_on_python_3_11(clock, s3, bucket_of, as_python_3_11):
    """
    1,024 brackets raise RecursionError in ``json.loads()`` on Python 3.11. That is content that doesn't say its
    lease, not an error of every caller's at every try: the lock is taken over after the caller's own lease.
    """
    s3.leave_a_lock(KEY, NESTED_TOO_DEEP)
    clock.advance(LEASE)
    with pytest.raises(IHS3LockTimeout):
        with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
            pytest.fail("the caller's own lease isn't over")
    clock.advance(1)
    with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE) as taken:
        assert not taken.lost
    assert s3.content(KEY) is None


@pytest.mark.parametrize(
    "content, reads_as",
    [
        (LEASE_TOO_LARGE_FOR_A_FLOAT, "this Python"),
        (NESTED_TOO_DEEP, "this Python"),
        (NESTED_TOO_DEEP, "Python 3.11"),
    ],
    ids=["lease too large for a float", "nested too deep", "nested too deep, as Python 3.11 reads it"],
)
def test_held_lock_replaced_by_content_that_cannot_be_read_is_lost_at_the_refusal(
    clock, s3, bucket_of, request, caplog, content, reads_as
):
    """
    Something replaces a held lock at 1 s with content that can't be read. The renewal of 3.75 s is refused, and its
    look finds content that isn't this holder's: the lock is lost with that answer, as for any other holder's
    content. Reading the content raises nothing, so the loss doesn't wait for the holder's clock, 13 s after its
    last write, and no renewal is tried again. What replaced the lock is left alone.
    """
    if reads_as == "Python 3.11":
        request.getfixturevalue("as_python_3_11")
    caplog.set_level(logging.WARNING, logger="infrahouse_core.aws.s3_lock")
    holder = s3.client()
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost, match="S3 refused its renewal: it is another holder's now") as lost:
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            clock.advance_to(started, 1)
            s3.client().put_object(Bucket=BUCKET, Key=KEY, Body=content)
            clock.advance_to(started, INTERVAL - 0.25)
            assert not held.lost
            clock.advance_to(started, INTERVAL)
            assert held.lost
            with pytest.raises(IHS3LockLost):
                held.check()
            clock.advance_to(started, LEASE)
    assert lost.value.__cause__ is None
    assert len(holder.made("put_object")) == 2 and holder.made("delete_object") == []
    assert s3.content(KEY) == content
    # The loss is the only thing to log: no renewal failed, and none was tried again.
    assert [record.levelno for record in caplog.records] == [logging.ERROR]
    assert clock.threads[0].ended


def test_no_single_write_keeps_the_lock_for_longer_than_a_day(clock, s3, bucket_of):
    """
    A lock whose content says the largest lease, a day, is its holder's for a day. One that says more, here 1e308
    seconds, says no lease that a holder can have: it goes with the caller's own lease, not never.
    """
    s3.leave_a_lock(KEY, json.dumps({"holder": "x", "lease": MAX_LEASE}).encode())
    clock.advance(MAX_LEASE)
    with pytest.raises(IHS3LockTimeout):
        with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
            pytest.fail("the day isn't over")
    clock.advance(1)
    with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE) as taken:
        assert not taken.lost

    s3.leave_a_lock(KEY, b'{"holder": "x", "lease": 1e308}')
    clock.advance(LEASE)
    with pytest.raises(IHS3LockTimeout):
        with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
            pytest.fail("the caller's own lease isn't over")
    clock.advance(1)
    with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE) as taken:
        assert not taken.lost
