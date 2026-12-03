"""
VPC Endpoint resource wrapper.

Provides ``exists`` / ``delete()`` support for EC2 VPC endpoints.
"""

from __future__ import annotations

from logging import getLogger
from typing import Optional

from boto3 import Session
from botocore.exceptions import ClientError

from infrahouse_core.aws.base import AWSResource
from infrahouse_core.aws.exceptions import IHVPCEndpointDeletionRefused

LOG = getLogger(__name__)

# The codes EC2 gives for a VPC endpoint it doesn't know. EC2 doesn't model its error codes in botocore, so they
# come from live results (infrahouse/infrahouse-core#183, us-east-1, 2026-12-02), each from a different call:
# ``DescribeVpcEndpoints`` (``exists``) fails with ``InvalidVpcEndpointId.NotFound``, while ``DeleteVpcEndpoints``
# (``delete()``) succeeds and lists the endpoint under ``Unsuccessful`` with ``InvalidVpcEndpoint.NotFound``.
# EC2's API reference documents both as "the specified VPC endpoint does not exist", so both count everywhere.
_NOT_FOUND_CODES = frozenset({"InvalidVpcEndpoint.NotFound", "InvalidVpcEndpointId.NotFound"})

# ``State`` once the endpoint is deleted. The API returns it lowercase (``deleted``) although botocore's model spells
# the enum ``Deleted``, so it is compared case-insensitively.
_DELETED_STATE = "deleted"


class VPCEndpoint(AWSResource):
    """Wrapper around an EC2 VPC Endpoint.

    :param vpc_endpoint_id: VPC endpoint ID (e.g. ``vpce-0123456789abcdef0``).
    :param region: AWS region.
    :param role_arn: IAM role ARN for cross-account access.
    :param session: Pre-configured ``boto3.Session``.
    """

    def __init__(
        self,
        vpc_endpoint_id: str,
        region: Optional[str] = None,
        role_arn: Optional[str] = None,
        session: Optional[Session] = None,
    ):
        super().__init__(vpc_endpoint_id, "ec2", region=region, role_arn=role_arn, session=session)

    # --- Public properties ---

    @property
    def vpc_endpoint_id(self) -> str:
        """Return the VPC endpoint ID.

        :rtype: str
        """
        return self._resource_id

    @property
    def exists(self) -> bool:
        """Return ``True`` if the VPC endpoint exists and is not deleted.

        Returns ``False`` when EC2 doesn't know the endpoint (``InvalidVpcEndpointId.NotFound`` or
        ``InvalidVpcEndpoint.NotFound``), returns no endpoint, or lists it as ``deleted``.

        :raises ClientError: On other AWS API errors.
        """
        try:
            response = self._client.describe_vpc_endpoints(VpcEndpointIds=[self._resource_id])
        except ClientError as err:
            if err.response["Error"]["Code"] in _NOT_FOUND_CODES:
                return False
            raise
        endpoints = response.get("VpcEndpoints", [])
        if not endpoints:
            return False
        return str(endpoints[0].get("State", "")).lower() != _DELETED_STATE

    # --- Public methods ---

    def delete(self) -> None:
        """Delete the VPC endpoint.

        ``DeleteVpcEndpoints`` is a batch call: it doesn't fail when it can't delete the endpoint, it lists it under
        ``Unsuccessful``. A not-found entry means the endpoint is already gone, so ``delete()`` is idempotent: it
        does nothing then. Any other entry is a refusal, raised.

        :raises IHVPCEndpointDeletionRefused: If EC2 lists the endpoint under ``Unsuccessful`` with any code other
            than not-found, e.g. a Gateway Load Balancer endpoint whose routes still exist. It is a ``ClientError``
            carrying that code.
        :raises ClientError: On other AWS API errors.
        """
        try:
            response = self._client.delete_vpc_endpoints(VpcEndpointIds=[self._resource_id])
        except ClientError as err:
            if err.response["Error"]["Code"] in _NOT_FOUND_CODES:
                LOG.info("VPC endpoint %s does not exist.", self._resource_id)
                return
            raise
        # The request names this endpoint only, so every entry under ``Unsuccessful`` is about it.
        errors = [item["Error"] for item in response.get("Unsuccessful", [])]
        for error in errors:
            code = error["Code"]
            if code not in _NOT_FOUND_CODES:
                raise IHVPCEndpointDeletionRefused(self._resource_id, code, error.get("Message", ""))
        if errors:
            LOG.info("VPC endpoint %s does not exist.", self._resource_id)
        else:
            LOG.info("Deleted VPC endpoint %s", self._resource_id)
