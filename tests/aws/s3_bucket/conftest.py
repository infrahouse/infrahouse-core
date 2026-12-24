import logging
import uuid
from typing import Callable, Iterator

import boto3
import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.s3_bucket import S3Bucket
from tests.aws.s3_bucket.fake_s3 import (
    BUCKET,
    STUCK_AFTER,
    FakeS3,
    FakeS3Client,
    FakeSession,
    LockClock,
)

LOG = logging.getLogger()

S3_REGION = "us-west-1"


@pytest.fixture
def s3_bucket():
    """
    Create a temporary S3 bucket for integration testing.

    Yields (bucket_name, region) tuple, then deletes the bucket after the test.
    Skips the test if the current AWS credentials lack the required permissions.
    """
    bucket_name = f"ih-core-test-{uuid.uuid4().hex[:8]}"
    s3 = boto3.client("s3", region_name=S3_REGION)

    try:
        s3.create_bucket(
            Bucket=bucket_name,
            CreateBucketConfiguration={"LocationConstraint": S3_REGION},
        )
    except ClientError as exc:
        error_code = exc.response["Error"]["Code"]
        if error_code in ("AccessDeniedException", "InvalidClientTokenId"):
            pytest.skip(f"AWS credentials not usable ({error_code}): {exc}")
        raise

    s3.get_waiter("bucket_exists").wait(Bucket=bucket_name)

    LOG.info("Created S3 bucket: %s", bucket_name)

    yield bucket_name, S3_REGION

    # Cleanup
    s3.delete_bucket(Bucket=bucket_name)
    LOG.info("Deleted S3 bucket: %s", bucket_name)


@pytest.fixture
def clock(monkeypatch) -> Iterator[LockClock]:
    """
    The timeline of a lock test, in place of the lock module's clock, sleep, stop event and renewal thread.

    When the test is over, every renewal thread it started must have ended.
    """
    timeline = LockClock()
    monkeypatch.setattr("infrahouse_core.aws.s3_lock.monotonic", timeline.monotonic)
    monkeypatch.setattr("infrahouse_core.aws.s3_lock.sleep", timeline.sleep)
    monkeypatch.setattr("infrahouse_core.aws.s3_lock.Event", timeline.event_class)
    monkeypatch.setattr("infrahouse_core.aws.s3_lock.Thread", timeline.thread_class)
    yield timeline
    for thread in timeline.threads:
        thread.join(timeout=STUCK_AFTER)
    assert not [thread.name for thread in timeline.threads if thread.is_alive()], "a renewal thread is left"


@pytest.fixture
def s3(clock) -> FakeS3:  # pylint: disable=redefined-outer-name
    """An S3 in memory with one bucket, :data:`BUCKET`, that keeps no versions."""
    return FakeS3(clock)


@pytest.fixture
def bucket_of() -> Callable[[FakeS3Client], S3Bucket]:
    """Make the ``S3Bucket`` of one caller: its locks talk to S3 through the given client."""

    def _bucket(client: FakeS3Client) -> S3Bucket:
        return S3Bucket(BUCKET, session=FakeSession(client))

    return _bucket
