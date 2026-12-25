"""
S3 Bucket resource wrapper.

Provides ``exists`` / ``delete()`` support with dependency-aware teardown
(delete all object versions and delete markers, then delete the bucket),
and ``lock()``, a lock that needs nothing but the bucket.
"""

from __future__ import annotations

import contextlib
from logging import getLogger
from typing import Iterator

from botocore.exceptions import ClientError

from infrahouse_core.aws.base import AWSResource
from infrahouse_core.aws.s3_lock import S3Lock

LOG = getLogger(__name__)

# S3 delete_objects accepts at most 1000 keys per call.
_MAX_KEYS_PER_DELETE = 1000


class S3Bucket(AWSResource):
    """Wrapper around an S3 bucket.

    :param bucket_name: Name of the S3 bucket.
    :param region: AWS region.
    :param role_arn: IAM role ARN for cross-account access.
    """

    def __init__(self, bucket_name, region=None, role_arn=None, session=None):
        super().__init__(bucket_name, "s3", region=region, role_arn=role_arn, session=session)

    @property
    def bucket_name(self) -> str:
        """Return the name of the bucket.

        :rtype: str
        """
        return self._resource_id

    @property
    def exists(self) -> bool:
        """Return ``True`` if the bucket exists."""
        try:
            self._client.head_bucket(Bucket=self._resource_id)
            return True
        except ClientError as err:
            error_code = int(err.response["Error"]["Code"])
            if error_code == 404:
                return False
            raise

    # -- Delete --------------------------------------------------------------

    def delete(self) -> None:
        """Delete the bucket after removing all objects.

        Teardown order:
        1. Delete all object versions and delete markers.
        2. Delete the bucket itself.

        Idempotent -- does nothing if the bucket does not exist.
        """
        try:
            self._delete_all_objects()
            self._client.delete_bucket(Bucket=self._resource_id)
            LOG.info("Deleted S3 bucket %s", self._resource_id)
        except ClientError as err:
            error_code = err.response["Error"]["Code"]
            if error_code in ("NoSuchBucket", "404"):
                LOG.info("S3 bucket %s does not exist.", self._resource_id)
            else:
                raise

    @contextlib.contextmanager
    def lock(self, key: str, timeout: float = 30, lease: float = 60) -> Iterator[S3Lock]:
        """Global exclusive lock context manager, held by S3's conditional requests: no DynamoDB table.

        The lock is an object in the bucket that S3 lets one caller create (``If-None-Match``). While the ``with``
        block runs, a background thread writes the lock again four times in a lease (``If-Match``). A holder that
        died stops writing it, and once the lock wasn't written for a whole lease, by S3's own clock, another
        caller takes it over. The end of the block deletes the lock, whether the block raised or not.

        A holder that can't renew its lock loses it: S3 refuses a renewal, because another caller took the lock
        over or the lock is gone, or no write succeeds for a lease, e.g. because S3 can't be reached or the host
        was suspended: the lease is counted on a clock that goes on while the host sleeps. ``lock.lost``
        says so without a call to S3, and ``lock.check()`` raises :class:`IHS3LockLost`. A block that ends normally
        after the lock was lost raises it too, at its end; an exception of the block itself is never replaced. The
        release looks at the lock before it deletes it: a lock that is gone or another holder's by then, while the
        lease still ran, was lost. Before that it waits for every renewal that got no answer and is still out, so
        that nothing writes the lock after the block, also when the release fails.

        A lock protects only what checks it, and a check is no guarantee for the next moment: work that must not be
        done twice needs a condition of its own, such as an upload with ``If-None-Match``.

        The caller needs ``s3:GetObject``, ``s3:PutObject`` and ``s3:DeleteObject`` on the key, and
        ``s3:ListBucket`` on the bucket: without it S3 answers 403 for a lock that isn't there, not 404. A missing
        permission, a missing bucket or an unreachable S3 raise botocore's own error at once: they never look like
        a busy lock. In a versioned bucket every renewal leaves a version, so the locks' prefix needs a lifecycle
        rule that expires noncurrent versions and delete markers.

        :param key: The lock's whole key in the bucket, e.g. ``locks/my-resource``. The key is the lock's alone: an
            object there that wasn't written for a lease is taken for an expired lock and replaced, whatever its
            content is. The content is never trusted: none of it makes a call raise, and an error message or a
            log record names what is there in one line of printable ASCII: by the host, process ID and ID that a
            lock writes, or else by the ``repr()`` of the content.
        :param timeout: How long to try to take the lock, in seconds. ``0`` tries once and doesn't wait. No try
            starts after the timeout.
        :param lease: How long the lock outlives a holder that died, in seconds, from
            :data:`infrahouse_core.aws.s3_lock.MIN_LEASE` to :data:`infrahouse_core.aws.s3_lock.MAX_LEASE`, a day.
            The block may run for longer than the lease: the lock is renewed for as long as the block runs and the
            client's credentials last. With ``role_arn`` that is the role's session, an hour unless the role says
            otherwise; for longer work pass a ``session`` whose credentials refresh. Callers of one lock may use
            different leases: a held lock is judged by its holder's lease, or by the caller's own if that is
            longer. A lock that doesn't say its lease, or says more than a day, is judged by the caller's own.
        :return: The lock, for ``lost`` and ``check()``.
        :raises IHS3LockTimeout: If the lock was another holder's for the whole timeout.
        :raises IHS3LockLost: At the end of a block that ended normally, if the lock was lost meanwhile. Before the
            block, if taking the lock took the whole lease.
        :raises ValueError: If ``lease`` is too small to be renewed safely, more than a day or not a number, or
            ``timeout`` is negative or not a number.
        :raises ClientError: For every answer of S3's that isn't about the lock, e.g. 403.
        :raises BotoCoreError: If S3 can't be reached while the lock is taken or released.

        Example::

            bucket = S3Bucket("my-bucket", region="us-east-1")
            with bucket.lock("locks/my-resource", timeout=30, lease=60) as lock:
                # Only one process holds this lock at a time.
                build_image()
                lock.check()  # Raises IHS3LockLost if the lock was lost meanwhile.
                publish_image()
        """
        lock = S3Lock(
            self._resource_id, key, lease, region=self._region, role_arn=self._role_arn, session=self._session
        )
        lock.acquire(timeout)
        block_raised = True
        try:
            yield lock
            block_raised = False
        finally:
            # The block's own exception is never replaced: an error of the release is then logged, not raised.
            lock.release(quiet=block_raised)
        lock.check()

    def _delete_all_objects(self) -> None:
        """Delete all object versions and delete markers from the bucket.

        Paginates through ``list_object_versions`` and uses batch
        ``delete_objects`` calls (up to 1000 keys per call) to remove
        all versions and delete markers.

        :raises ClientError: If the S3 API call to list or delete objects fails.
            ``NoSuchBucket`` errors are not caught here; the caller is
            responsible for handling them.
        """
        paginator = self._client.get_paginator("list_object_versions")
        total_deleted = 0

        for page in paginator.paginate(Bucket=self._resource_id):
            objects = []
            for version in page.get("Versions", []):
                objects.append({"Key": version["Key"], "VersionId": version["VersionId"]})
            for marker in page.get("DeleteMarkers", []):
                objects.append({"Key": marker["Key"], "VersionId": marker["VersionId"]})

            if not objects:
                continue

            # Batch into chunks of _MAX_KEYS_PER_DELETE
            for i in range(0, len(objects), _MAX_KEYS_PER_DELETE):
                batch = objects[i : i + _MAX_KEYS_PER_DELETE]
                self._client.delete_objects(
                    Bucket=self._resource_id,
                    Delete={"Objects": batch, "Quiet": True},
                )
                total_deleted += len(batch)
                LOG.debug(
                    "Deleted batch of %d objects from bucket %s",
                    len(batch),
                    self._resource_id,
                )

        if total_deleted:
            LOG.info("Deleted %d object versions from bucket %s", total_deleted, self._resource_id)

    # -- Tag helpers (S3-specific) ----------------------------------------------

    @property
    def tags(self) -> dict:
        """Return current tags as a ``{key: value}`` dict."""
        try:
            response = self._client.get_bucket_tagging(Bucket=self._resource_id)
            return {t["Key"]: t["Value"] for t in response.get("TagSet", [])}
        except ClientError as err:
            if err.response["Error"]["Code"] == "NoSuchTagSet":
                return {}
            raise

    def set_tag(self, key: str, value: str) -> bool:
        current = self.tags
        if current.get(key) == value:
            return False
        current[key] = value
        self._put_tags(current)
        LOG.info("Set tag %s=%s on bucket %s", key, value, self._resource_id)
        return True

    def set_tags(self, tags: dict) -> int:
        current = self.tags
        to_write = {k: v for k, v in tags.items() if current.get(k) != v}
        if not to_write:
            return 0
        current.update(to_write)
        self._put_tags(current)
        LOG.info("Set %d tag(s) on bucket %s", len(to_write), self._resource_id)
        return len(to_write)

    def remove_tag(self, key: str) -> bool:
        current = self.tags
        if key not in current:
            return False
        del current[key]
        if current:
            self._put_tags(current)
        else:
            self._client.delete_bucket_tagging(Bucket=self._resource_id)
        LOG.info("Removed tag %s from bucket %s", key, self._resource_id)
        return True

    def _put_tags(self, tags: dict) -> None:
        tag_set = [{"Key": k, "Value": v} for k, v in tags.items()]
        self._client.put_bucket_tagging(Bucket=self._resource_id, Tagging={"TagSet": tag_set})
