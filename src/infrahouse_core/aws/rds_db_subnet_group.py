"""
RDS DB subnet group resource wrapper.

Provides ``exists`` / ``delete()`` support for RDS DB subnet groups.
"""

from __future__ import annotations

from logging import getLogger
from typing import Optional

from boto3 import Session
from botocore.exceptions import ClientError

from infrahouse_core.aws.base import AWSResource
from infrahouse_core.aws.exceptions import IHRDSDBSubnetGroupInUse

LOG = getLogger(__name__)


class RDSDBSubnetGroup(AWSResource):
    """Wrapper around an RDS DB subnet group.

    The name is the part after ``subgrp:`` in the group's ARN, e.g. ``my-db-subnet-group`` for
    ``arn:aws:rds:us-east-1:123456789012:subgrp:my-db-subnet-group``.

    A DB subnet group references subnets of its VPC: while it exists, those subnets, and so the VPC, can't be
    deleted. RDS doesn't delete a group that a DB instance or cluster still uses.

    :param db_subnet_group_name: Name of the DB subnet group.
    :param region: AWS region.
    :param role_arn: IAM role ARN for cross-account access.
    :param session: Pre-configured ``boto3.Session``.
    """

    def __init__(
        self,
        db_subnet_group_name: str,
        region: Optional[str] = None,
        role_arn: Optional[str] = None,
        session: Optional[Session] = None,
    ):
        super().__init__(db_subnet_group_name, "rds", region=region, role_arn=role_arn, session=session)

    # --- Public properties ---

    @property
    def db_subnet_group_name(self) -> str:
        """Return the DB subnet group name.

        :rtype: str
        """
        return self._resource_id

    @property
    def exists(self) -> bool:
        """Return ``True`` if the DB subnet group exists.

        Returns ``False`` if the API raises ``DBSubnetGroupNotFoundFault`` or returns no group.

        :raises ClientError: On other AWS API errors.
        """
        try:
            response = self._client.describe_db_subnet_groups(DBSubnetGroupName=self.db_subnet_group_name)
            return bool(response.get("DBSubnetGroups"))
        except ClientError as err:
            if err.response["Error"]["Code"] == "DBSubnetGroupNotFoundFault":
                return False
            raise

    # --- Public methods ---

    def delete(self) -> None:
        """Delete the DB subnet group.

        Idempotent: does nothing if the group doesn't exist.

        :raises IHRDSDBSubnetGroupInUse: If a DB instance or cluster still uses the group. It is the
            ``InvalidDBSubnetGroupStateFault`` ``ClientError`` RDS returned, chained to it: delete the group again
            once the instances and clusters in it are deleted.
        :raises ClientError: On other AWS API errors.
        """
        try:
            self._client.delete_db_subnet_group(DBSubnetGroupName=self.db_subnet_group_name)
            LOG.info("Deleted RDS DB subnet group %s", self.db_subnet_group_name)
        except ClientError as err:
            code = err.response["Error"]["Code"]
            if code == "DBSubnetGroupNotFoundFault":
                LOG.info("RDS DB subnet group %s does not exist.", self.db_subnet_group_name)
                return
            if code == "InvalidDBSubnetGroupStateFault":
                raise IHRDSDBSubnetGroupInUse(self.db_subnet_group_name, err) from err
            raise
