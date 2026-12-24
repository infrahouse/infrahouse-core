"""The stand-in for S3 keeps what the lock's tests rely on: S3's conditions, its ETags, its clock, and the timeline."""

from email.utils import parsedate_to_datetime

import pytest
from botocore.exceptions import ClientError

from tests.aws.s3_bucket.fake_s3 import BUCKET, FakeS3

KEY = "locks/my-resource"


def _code(error: pytest.ExceptionInfo) -> str:
    return error.value.response["Error"]["Code"]


def test_put_with_if_none_match_creates_the_object_once(s3):
    """The first create succeeds; the second is a 412."""
    client = s3.client()
    client.put_object(Bucket=BUCKET, Key=KEY, Body=b"one", IfNoneMatch="*")
    with pytest.raises(ClientError) as refusal:
        client.put_object(Bucket=BUCKET, Key=KEY, Body=b"two", IfNoneMatch="*")
    assert _code(refusal) == "PreconditionFailed"
    assert refusal.value.response["ResponseMetadata"]["HTTPStatusCode"] == 412
    assert s3.content(KEY) == b"one"


def test_put_and_delete_with_if_match_act_on_that_version_only(s3):
    """If-Match: 404 for no object, 412 for another version, and the write or delete for that version."""
    client = s3.client()
    for call in (client.put_object, client.delete_object):
        arguments = {"Body": b"new"} if call == client.put_object else {}
        with pytest.raises(ClientError) as missing:
            call(Bucket=BUCKET, Key=KEY, IfMatch='"0123"', **arguments)
        assert _code(missing) == "NoSuchKey"
        first = client.put_object(Bucket=BUCKET, Key=KEY, Body=b"one", IfNoneMatch="*")["ETag"]
        second = client.put_object(Bucket=BUCKET, Key=KEY, Body=b"two", IfMatch=first)["ETag"]
        with pytest.raises(ClientError) as stale:
            call(Bucket=BUCKET, Key=KEY, IfMatch=first, **arguments)
        assert _code(stale) == "PreconditionFailed"
        assert s3.content(KEY) == b"two"
        call(Bucket=BUCKET, Key=KEY, IfMatch=second, **arguments)
        assert s3.content(KEY) == (b"new" if arguments else None)
        client.delete_object(Bucket=BUCKET, Key=KEY)


def test_versioned_bucket_answers_412_for_a_delete_marker(clock):
    """In a versioned bucket a deleted object leaves a delete marker: a conditional delete is then 412, not 404."""
    client = FakeS3(clock, versioned=True).client()
    with pytest.raises(ClientError) as never_there:
        client.delete_object(Bucket=BUCKET, Key=KEY, IfMatch='"0123"')
    assert _code(never_there) == "NoSuchKey"
    etag = client.put_object(Bucket=BUCKET, Key=KEY, Body=b"one", IfNoneMatch="*")["ETag"]
    client.delete_object(Bucket=BUCKET, Key=KEY, IfMatch=etag)
    with pytest.raises(ClientError) as marker:
        client.delete_object(Bucket=BUCKET, Key=KEY, IfMatch=etag)
    assert _code(marker) == "PreconditionFailed"
    with pytest.raises(ClientError) as gone:
        client.get_object(Bucket=BUCKET, Key=KEY)
    assert _code(gone) == "NoSuchKey"
    # A delete marker is no object: the create goes through.
    client.put_object(Bucket=BUCKET, Key=KEY, Body=b"two", IfNoneMatch="*")


def test_etag_is_the_md5_of_the_content(s3):
    """Two writes of the same content have the same ETag, so an old If-Match would match the new version."""
    client = s3.client()
    first = client.put_object(Bucket=BUCKET, Key=KEY, Body=b"same", IfNoneMatch="*")["ETag"]
    assert first == '"51037a4a37730f52c8732586d3aaa316"'
    client.put_object(Bucket=BUCKET, Key=KEY, Body=b"other", IfMatch=first)
    client.put_object(Bucket=BUCKET, Key=KEY, Body=b"same")
    assert client.put_object(Bucket=BUCKET, Key=KEY, Body=b"newest", IfMatch=first)["ETag"] != first


def test_times_are_whole_seconds_of_s3s_own_clock(clock, s3):
    """Last-Modified and Date are cut to seconds, follow the timeline, and move alone with skip()."""
    client = s3.client()
    clock.advance(0.7)  # 12:00:00.95
    client.put_object(Bucket=BUCKET, Key=KEY, Body=b"one")
    clock.advance(0.1)  # 12:00:01.05
    answer = client.get_object(Bucket=BUCKET, Key=KEY)
    date = parsedate_to_datetime(answer["ResponseMetadata"]["HTTPHeaders"]["date"])
    assert answer["LastModified"].microsecond == 0 and date.microsecond == 0
    assert (date - answer["LastModified"]).total_seconds() == 1
    assert answer["Body"].read() == b"one"

    before = clock.monotonic()
    s3.skip(100)
    answer = client.get_object(Bucket=BUCKET, Key=KEY)
    date = parsedate_to_datetime(answer["ResponseMetadata"]["HTTPHeaders"]["date"])
    assert (date - answer["LastModified"]).total_seconds() == 101
    assert clock.monotonic() == before


def test_argument_that_s3_does_not_have_is_refused(s3):
    """A misspelled or missing argument fails the call, as botocore's validation would."""
    client = s3.client()
    with pytest.raises(AssertionError, match="PutObject has no"):
        client.put_object(Bucket=BUCKET, Key=KEY, Body=b"one", IfNonMatch="*")
    with pytest.raises(AssertionError, match="GetObject needs"):
        client.get_object(Bucket=BUCKET)


def test_timeline_runs_background_threads_one_at_a_time_in_the_order_of_their_timers(clock):
    """advance() wakes each waiting thread at its own time, and returns when all of them wait again or have ended."""
    woken = []
    stop = clock.event_class()

    def tick(name: str, every: float) -> None:
        while not stop.wait(every):
            woken.append((name, clock.monotonic() - 1000))

    threads = [clock.thread_class(target=tick, args=arguments) for arguments in (("slow", 4.0), ("fast", 1.5))]
    for thread in threads:
        thread.start()
    clock.advance(5)
    assert woken == [("fast", 1.5), ("fast", 3.0), ("slow", 4.0), ("fast", 4.5)]
    assert clock.monotonic() == 1005
    stop.set()
    for thread in threads:
        thread.join()
    clock.advance(10)
    assert len(woken) == 4
