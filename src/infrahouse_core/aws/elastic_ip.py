"""
Elastic IP resource wrapper.

Provides ``exists`` / ``delete()`` support for EC2 Elastic IP addresses.
"""

from __future__ import annotations

from logging import getLogger
from typing import Optional

from boto3 import Session
from botocore.exceptions import ClientError

from infrahouse_core.aws.base import AWSResource

LOG = getLogger(__name__)

# The codes EC2 returns for an address it doesn't know. EC2 doesn't model its error codes in botocore, so they come
# from live results (infrahouse/infrahouse-core#183, us-east-1, 2026-12-02): for an allocation ID already released,
# both ``DescribeAddresses --allocation-ids`` and ``ReleaseAddress --allocation-id`` fail with
# ``InvalidAllocationID.NotFound``. ``InvalidAddressID.NotFound`` is the code EC2's API reference gives for an
# address it can't find, kept as well.
_NOT_FOUND_CODES = frozenset({"InvalidAllocationID.NotFound", "InvalidAddressID.NotFound"})


class ElasticIP(AWSResource):
    """Wrapper around an EC2 Elastic IP address.

    :param allocation_id: Allocation ID (e.g. ``eipalloc-0123456789abcdef0``).
    :param region: AWS region.
    :param role_arn: IAM role ARN for cross-account access.
    :param session: Pre-configured ``boto3.Session``.
    """

    def __init__(
        self,
        allocation_id: str,
        region: Optional[str] = None,
        role_arn: Optional[str] = None,
        session: Optional[Session] = None,
    ):
        super().__init__(allocation_id, "ec2", region=region, role_arn=role_arn, session=session)

    # --- Public properties ---

    @property
    def allocation_id(self) -> str:
        """Return the allocation ID.

        :rtype: str
        """
        return self._resource_id

    @property
    def exists(self) -> bool:
        """Return ``True`` if the Elastic IP exists.

        Returns ``False`` when EC2 doesn't know the allocation ID (``InvalidAllocationID.NotFound`` or
        ``InvalidAddressID.NotFound``), e.g. for an address already released, or returns no address.

        :raises ClientError: On other AWS API errors.
        """
        try:
            response = self._client.describe_addresses(AllocationIds=[self._resource_id])
            return bool(response.get("Addresses"))
        except ClientError as err:
            if err.response["Error"]["Code"] in _NOT_FOUND_CODES:
                return False
            raise

    # --- Public methods ---

    def delete(self) -> None:
        """Release the Elastic IP.

        Idempotent: does nothing if the address does not exist (``InvalidAllocationID.NotFound`` or
        ``InvalidAddressID.NotFound``), e.g. when it is already released.

        :raises ClientError: On other AWS API errors.
        """
        try:
            self._client.release_address(AllocationId=self._resource_id)
            LOG.info("Released Elastic IP %s", self._resource_id)
        except ClientError as err:
            if err.response["Error"]["Code"] in _NOT_FOUND_CODES:
                LOG.info("Elastic IP %s does not exist.", self._resource_id)
            else:
                raise
