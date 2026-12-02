"""
EFS file system resource wrapper.

Provides ``exists`` / ``delete()`` support for Amazon EFS file systems, and lists their mount targets.
EFS deletes a file system only once nothing is attached to it, so ``delete()`` goes in this order:

1. Delete the file system's access points.
2. Delete its mount targets.
3. Wait until no mount target is left: ``delete_file_system`` fails with ``FileSystemInUse`` while one is
   still deleting, and boto3 has no waiter for it.
4. Delete the file system.
"""

from __future__ import annotations

from dataclasses import dataclass
from logging import getLogger
from time import monotonic, sleep
from typing import List, Optional

import boto3
from botocore.exceptions import ClientError

from infrahouse_core.aws.base import AWSResource
from infrahouse_core.aws.exceptions import IHEFSMountTargetsTimeout

LOG = getLogger(__name__)

# File system states that mean the resource is effectively gone.
_GONE_STATES = frozenset({"deleting", "deleted"})

# Mount target states that need no delete_mount_target call: already on their way out, or out.
_MOUNT_TARGET_LEAVING_STATES = frozenset({"deleting", "deleted"})

# How long to wait for the mount targets to go, and how often to check. Deleting a mount target
# usually takes a minute or two.
_MOUNT_TARGETS_TIMEOUT_SECONDS = 600
_MOUNT_TARGETS_POLL_INTERVAL_SECONDS = 10


@dataclass(frozen=True)
class EFSMountTarget:
    """A mount target of an EFS file system.

    The mount target's network interface is in the mount target's security groups, so while the mount
    target exists those groups can't be deleted.

    :param mount_target_id: ID of the mount target (e.g. ``fsmt-0123456789abcdef0``).
    :param network_interface_id: ID of the network interface EFS created for the mount target.
    :param subnet_id: ID of the subnet the mount target is in.
    :param lifecycle_state: ``creating``, ``available``, ``updating``, ``deleting``, ``deleted`` or ``error``.
    """

    mount_target_id: str
    network_interface_id: str
    subnet_id: str
    lifecycle_state: str


class EFSFileSystem(AWSResource):
    """Wrapper around an Amazon EFS file system.

    The file system ID is the last part of its ARN,
    ``arn:aws:elasticfilesystem:<region>:<account>:file-system/fs-...``.

    :param file_system_id: ID of the file system (e.g. ``fs-0123456789abcdef0``).
    :param region: AWS region.
    :param role_arn: IAM role ARN for cross-account access.
    :param session: Pre-configured ``boto3.Session``.
    """

    def __init__(
        self,
        file_system_id: str,
        region: Optional[str] = None,
        role_arn: Optional[str] = None,
        session: Optional[boto3.Session] = None,
    ):
        super().__init__(file_system_id, "efs", region=region, role_arn=role_arn, session=session)

    # --- Public properties ---

    @property
    def exists(self) -> bool:
        """Return ``True`` if the file system exists and is not being deleted.

        A file system in the ``deleting`` or ``deleted`` state is considered non-existent. One in the
        ``error`` state exists: it's still there, and ``delete()`` is how to remove it. Returns ``False``
        if the API returns no file systems or raises ``FileSystemNotFound``.
        """
        try:
            response = self._client.describe_file_systems(FileSystemId=self._resource_id)
        except ClientError as err:
            if err.response["Error"]["Code"] == "FileSystemNotFound":
                return False
            raise
        file_systems = response.get("FileSystems", [])
        if not file_systems:
            return False
        return file_systems[0].get("LifeCycleState", "") not in _GONE_STATES

    @property
    def file_system_id(self) -> str:
        """Return the ID of the file system.

        :rtype: str
        """
        return self._resource_id

    @property
    def mount_targets(self) -> List[EFSMountTarget]:
        """Return the file system's mount targets, in any state, with their network interfaces.

        Empty if the file system doesn't exist.

        :rtype: list(EFSMountTarget)
        """
        try:
            return self._describe_mount_targets()
        except ClientError as err:
            if err.response["Error"]["Code"] == "FileSystemNotFound":
                return []
            raise

    # --- Public methods ---

    def delete(self) -> None:
        """Delete the file system's access points and mount targets, wait for the mount targets to go,
        then delete the file system.

        Idempotent -- does nothing if the file system does not exist, and skips an access point or
        a mount target that is already gone.

        :raises IHEFSMountTargetsTimeout: If mount targets are still there after the wait.
        :raises ClientError: For other AWS API errors, such as ``FileSystemInUse``.
        """
        try:
            self._delete_access_points()
            self._delete_mount_targets()
            self._client.delete_file_system(FileSystemId=self._resource_id)
            LOG.info("Deleted EFS file system %s", self._resource_id)
        except ClientError as err:
            if err.response["Error"]["Code"] == "FileSystemNotFound":
                LOG.info("EFS file system %s does not exist.", self._resource_id)
            else:
                raise

    # --- Private methods ---

    def _delete_access_points(self) -> None:
        """Delete every access point of the file system.

        :raises ClientError: ``FileSystemNotFound`` if the file system doesn't exist, or another error.
        """
        paginator = self._client.get_paginator("describe_access_points")
        for page in paginator.paginate(FileSystemId=self._resource_id):
            for access_point in page.get("AccessPoints", []):
                access_point_id = access_point["AccessPointId"]
                try:
                    self._client.delete_access_point(AccessPointId=access_point_id)
                    LOG.info("Deleted access point %s of EFS file system %s", access_point_id, self._resource_id)
                except ClientError as err:
                    if err.response["Error"]["Code"] == "AccessPointNotFound":
                        LOG.info("Access point %s does not exist.", access_point_id)
                    else:
                        raise

    def _delete_mount_targets(self) -> None:
        """Delete every mount target of the file system and wait until none is left.

        A mount target already ``deleting`` isn't deleted again, but is waited for.

        :raises ClientError: ``FileSystemNotFound`` if the file system doesn't exist, or another error.
        :raises IHEFSMountTargetsTimeout: If mount targets are still there after the wait.
        """
        mount_targets = [
            mount_target for mount_target in self._describe_mount_targets() if mount_target.lifecycle_state != "deleted"
        ]
        for mount_target in mount_targets:
            if mount_target.lifecycle_state in _MOUNT_TARGET_LEAVING_STATES:
                continue
            try:
                self._client.delete_mount_target(MountTargetId=mount_target.mount_target_id)
                LOG.info(
                    "Deleted mount target %s (%s) of EFS file system %s",
                    mount_target.mount_target_id,
                    mount_target.network_interface_id,
                    self._resource_id,
                )
            except ClientError as err:
                if err.response["Error"]["Code"] == "MountTargetNotFound":
                    LOG.info("Mount target %s does not exist.", mount_target.mount_target_id)
                else:
                    raise
        if mount_targets:
            self._wait_for_mount_targets(_MOUNT_TARGETS_TIMEOUT_SECONDS, _MOUNT_TARGETS_POLL_INTERVAL_SECONDS)

    def _describe_mount_targets(self) -> List[EFSMountTarget]:
        """List the file system's mount targets, all pages.

        :raises ClientError: ``FileSystemNotFound`` if the file system doesn't exist, or another error.
        """
        paginator = self._client.get_paginator("describe_mount_targets")
        return [
            EFSMountTarget(
                mount_target_id=mount_target["MountTargetId"],
                network_interface_id=mount_target["NetworkInterfaceId"],
                subnet_id=mount_target["SubnetId"],
                lifecycle_state=mount_target["LifeCycleState"],
            )
            for page in paginator.paginate(FileSystemId=self._resource_id)
            for mount_target in page.get("MountTargets", [])
        ]

    def _wait_for_mount_targets(self, timeout_seconds: float, poll_interval: float) -> None:
        """Wait until the file system has no mount target left, other than ``deleted`` ones.

        A deadline on :func:`time.monotonic`, not the SIGALRM-based ``timeout()``, so the wait works
        outside the main thread too.

        :param timeout_seconds: How long to wait.
        :param poll_interval: How long to sleep between two checks.
        :raises IHEFSMountTargetsTimeout: If mount targets are still there after ``timeout_seconds``.
        """
        deadline = monotonic() + timeout_seconds
        while True:
            remaining = [
                mount_target for mount_target in self.mount_targets if mount_target.lifecycle_state != "deleted"
            ]
            if not remaining:
                return
            if monotonic() >= deadline:
                still_there = ", ".join(
                    f"{mount_target.mount_target_id} ({mount_target.lifecycle_state}, "
                    f"{mount_target.network_interface_id})"
                    for mount_target in remaining
                )
                raise IHEFSMountTargetsTimeout(
                    f"EFS file system {self._resource_id} still has mount targets after {timeout_seconds} seconds: "
                    f"{still_there}"
                )
            LOG.info(
                "Waiting %s seconds for %d mount target(s) of EFS file system %s to go.",
                poll_interval,
                len(remaining),
                self._resource_id,
            )
            sleep(poll_interval)
