"""``S3Bucket.lock()``: what is at the lock's key is chosen by whoever wrote it, and is never trusted."""

import json
import logging
from types import SimpleNamespace

import pytest

from infrahouse_core.aws import s3_lock
from infrahouse_core.aws.exceptions import IHS3LockLost, IHS3LockTimeout
from infrahouse_core.aws.s3_lock import MAX_LEASE, MIN_LEASE
from tests.aws.s3_bucket.fake_s3 import BUCKET, Fault

KEY = "locks/my-resource"
LEASE = MIN_LEASE
#: With a lease of 15 s the holder renews every 3.75 s.
INTERVAL = 3.75

#: Content that made a call raise: a lease that is an integer too large for a float, and brackets nested deeper than
#: Python 3.11 follows them.
LEASE_TOO_LARGE_FOR_A_FLOAT = b'{"holder": "x", "lease": ' + b"9" * 400 + b"}"
NESTED_TOO_DEEP = b"[" * 1024

#: What a log would show as a record of its own, and what clears a terminal.
FAKE_RECORD = "\n2026-12-25 00:00:00,000: INFO: a record that the lock never wrote"
CLEAR_SCREEN = "\x1b[2J"

#: Content that tries to get a line break or an escape sequence into a message, as it is or through a field.
HOSTILE = {
    "text with a line break and an escape sequence": f"a holder{FAKE_RECORD}{CLEAR_SCREEN}".encode(),
    "bytes that are no text": b"\xff\xfe" + f"{FAKE_RECORD}{CLEAR_SCREEN}".encode(),
    "a carriage return": b"a holder\rERROR: a record that the lock never wrote",
    "more text than is shown": b"a" * 500 + FAKE_RECORD.encode(),
    "holder ID with a line break": json.dumps(
        {"holder": f"id{FAKE_RECORD}", "host": "builder-1", "pid": 4242}
    ).encode(),
    "host with an escape sequence": json.dumps({"holder": "id", "host": f"h{CLEAR_SCREEN}", "pid": 4242}).encode(),
    "host that isn't ASCII": json.dumps(
        {"holder": "id", "host": "builder\u2028-1\u202e", "pid": 4242}, ensure_ascii=False
    ).encode(),
    "host with a letter that isn't ASCII": json.dumps(
        {"holder": "id", "host": "b\u00fccher", "pid": 4242}, ensure_ascii=False
    ).encode(),
    "host longer than a host name": json.dumps({"holder": "id", "host": "h" * 300, "pid": 4242}).encode(),
    "holder ID longer than an ID": json.dumps({"holder": "i" * 300, "host": "builder-1", "pid": 4242}).encode(),
    "process ID that is a string": json.dumps({"holder": "id", "host": "builder-1", "pid": f"1{FAKE_RECORD}"}).encode(),
    "process ID of 400 digits": b'{"holder": "id", "host": "builder-1", "pid": ' + b"9" * 400 + b"}",
    "process ID that is a boolean": json.dumps({"holder": "id", "host": "builder-1", "pid": True}).encode(),
    "process ID that is negative": json.dumps({"holder": "id", "host": "builder-1", "pid": -1}).encode(),
    "process ID that is a fraction": json.dumps({"holder": "id", "host": "builder-1", "pid": 42.5}).encode(),
    "no process ID": json.dumps({"holder": "id", "host": "builder-1"}).encode(),
    "empty host": json.dumps({"holder": "id", "host": "", "pid": 4242}).encode(),
}


class Shown:
    """What an error message or a log record may show of the object at the lock's key."""

    #: A message names a holder in a few hundred characters at most, whatever is at the key.
    LONGEST = 600

    @classmethod
    def is_one_line(cls, message: str) -> bool:
        """Whether a message is one line of printable ASCII, of a length that a log can take."""
        return message.isascii() and message.isprintable() and len(message) <= cls.LONGEST


@pytest.fixture(params=list(HOSTILE), name="hostile")
def _hostile(request) -> bytes:
    """One content after another that tries to write into a log."""
    return HOSTILE[request.param]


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
    assert lost.value.__cause__ is None and Shown.is_one_line(str(lost.value))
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


def test_holder_is_named_by_the_fields_that_a_lock_writes(clock, s3, bucket_of, monkeypatch, caplog):
    """
    A lock's content names its holder in the error of a caller that didn't get the lock, and in the log of one that
    took it over: the host, the process ID and the holder's ID, as the holder's own log names it.
    """
    monkeypatch.setattr("infrahouse_core.aws.s3_lock.socket.gethostname", lambda: "builder-1")
    monkeypatch.setattr("infrahouse_core.aws.s3_lock.os.getpid", lambda: 4242)
    caplog.set_level(logging.INFO, logger="infrahouse_core.aws.s3_lock")
    lock_url = f"s3://{BUCKET}/{KEY}"
    with bucket_of(s3.client()).lock(KEY, lease=LEASE):
        died_with = s3.content(KEY)
        holder = f"builder-1, PID 4242, holder {json.loads(died_with)['holder']}"
        assert caplog.messages == [f"Took the lock {lock_url} as {holder}: it was free"]
        with pytest.raises(IHS3LockTimeout) as failure:
            with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
                pytest.fail("the lock is held")
        assert str(failure.value) == f"Failed to take the lock {lock_url} in 0 seconds: held by {holder}"

    caplog.clear()
    s3.leave_a_lock(KEY, died_with)
    clock.advance(LEASE + 1)
    with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
        taker = f"builder-1, PID 4242, holder {json.loads(s3.content(KEY))['holder']}"
    assert caplog.messages[0] == f"Took the lock {lock_url} as {taker}: it was expired, written 16 s ago by {holder}"


def test_content_that_names_no_holder_is_shown_as_its_repr(clock, s3, bucket_of):
    """Content that isn't a lock's is shown as Python writes bytes, and no more than its first 100 bytes."""
    lock_url = f"s3://{BUCKET}/{KEY}"
    for content, shown in [
        (b"a holder that died\n", r"b'a holder that died\n'"),
        (b'{"lease": 60}', """b'{"lease": 60}'"""),
        (b"x" * 100, f"b'{'x' * 100}'"),
        (b"x" * 101, f"b'{'x' * 100}'..."),
        (b"", "b''"),
    ]:
        s3.leave_a_lock(KEY, content)
        with pytest.raises(IHS3LockTimeout) as failure:
            with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
                pytest.fail("the lock is held")
        assert str(failure.value) == f"Failed to take the lock {lock_url} in 0 seconds: held by {shown}"
        s3.client().delete_object(Bucket=BUCKET, Key=KEY)


def test_content_cannot_start_a_line_in_the_error_of_a_caller_that_waited(clock, s3, bucket_of, hostile):
    """IHS3LockTimeout names what holds the lock in one line of printable ASCII, whatever the content is."""
    s3.leave_a_lock(KEY, hostile)
    with pytest.raises(IHS3LockTimeout) as failure:
        with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
            pytest.fail("the lock is held")
    assert Shown.is_one_line(str(failure.value)), str(failure.value)
    assert "held by b'" in str(failure.value)


def test_content_cannot_start_a_line_in_the_log_of_a_takeover(clock, s3, bucket_of, caplog, hostile):
    """The INFO record of a takeover names what was replaced in one line of printable ASCII."""
    caplog.set_level(logging.INFO, logger="infrahouse_core.aws.s3_lock")
    s3.leave_a_lock(KEY, hostile)
    clock.advance(LEASE + 1)
    with bucket_of(s3.client()).lock(KEY, timeout=0, lease=LEASE):
        pass
    assert len(caplog.messages) == 2 and "it was expired, written 16 s ago by b'" in caplog.messages[0]
    assert all(Shown.is_one_line(message) for message in caplog.messages), caplog.messages


def test_content_cannot_start_a_line_when_a_renewal_is_refused(clock, s3, bucket_of, caplog, hostile):
    """
    Something replaces a held lock, and the renewal of 3.75 s is refused: the ERROR record and the message of
    IHS3LockLost name what is there in one line of printable ASCII.
    """
    caplog.set_level(logging.INFO, logger="infrahouse_core.aws.s3_lock")
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost, match="S3 refused its renewal: it is another holder's now, b'") as lost:
        with bucket_of(s3.client()).lock(KEY, lease=LEASE) as held:
            clock.advance_to(started, 1)
            s3.client().put_object(Bucket=BUCKET, Key=KEY, Body=hostile)
            clock.advance_to(started, INTERVAL)
            assert held.lost
    assert Shown.is_one_line(str(lost.value)), str(lost.value)
    assert logging.ERROR in [record.levelno for record in caplog.records]
    assert all(Shown.is_one_line(message) for message in caplog.messages), caplog.messages
    assert s3.content(KEY) == hostile


def test_content_cannot_start_a_line_when_the_release_finds_it(clock, s3, bucket_of, caplog, hostile):
    """
    Something replaces a held lock, and the block ends before the next renewal: the release finds it, deletes
    nothing, and its WARNING record, the ERROR record and the message of IHS3LockLost are one line each.
    """
    caplog.set_level(logging.INFO, logger="infrahouse_core.aws.s3_lock")
    holder = s3.client()
    started = clock.monotonic()
    with pytest.raises(IHS3LockLost, match="at its release, it was another holder's, b'") as lost:
        with bucket_of(holder).lock(KEY, lease=LEASE) as held:
            clock.advance_to(started, 1)
            s3.client().put_object(Bucket=BUCKET, Key=KEY, Body=hostile)
            clock.advance_to(started, 2)
            assert not held.lost
    assert Shown.is_one_line(str(lost.value)), str(lost.value)
    assert {logging.WARNING, logging.ERROR} <= {record.levelno for record in caplog.records}
    assert all(Shown.is_one_line(message) for message in caplog.messages), caplog.messages
    assert holder.made("delete_object") == [] and s3.content(KEY) == hostile


def test_content_cannot_start_a_line_when_the_release_finds_it_after_the_lease(clock, s3, bucket_of, caplog, hostile):
    """
    Something replaces a held lock at 1 s, and the block ends at 2 s. The look of the release takes a lease to reach
    S3, so its answer comes after the holder's lease: what it finds is no loss, and the INFO record that says so is
    one line.
    """
    caplog.set_level(logging.INFO, logger="infrahouse_core.aws.s3_lock")
    holder = s3.client()
    started = clock.monotonic()
    with bucket_of(holder).lock(KEY, lease=LEASE) as held:
        clock.advance_to(started, 1)
        s3.client().put_object(Bucket=BUCKET, Key=KEY, Body=hostile)
        clock.advance_to(started, 2)
        holder.faults = [Fault("get_object", before=LEASE)]
    assert not held.lost
    over = [message for message in caplog.messages if "was over when its release looked at it" in message]
    assert len(over) == 1 and "it was another holder's, b'" in over[0]
    assert all(Shown.is_one_line(message) for message in caplog.messages), caplog.messages
    assert holder.made("delete_object") == [] and s3.content(KEY) == hostile
