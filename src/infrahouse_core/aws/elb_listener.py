"""
ELB Listener resource wrapper.

Provides ``exists`` / ``delete()`` support for ELBv2 (Application,
Network, and Gateway load balancer) listeners.
"""

from __future__ import annotations

from logging import getLogger
from typing import Optional

import boto3
from botocore.exceptions import ClientError

from infrahouse_core.aws.base import AWSResource

LOG = getLogger(__name__)


class ELBListener(AWSResource):
    """Wrapper around an ELBv2 Listener.

    Deleting a listener also deletes its rules, the default rule included.

    :param listener_arn: ARN of the listener.
    :param region: AWS region.
    :param role_arn: IAM role ARN for cross-account access.
    :param session: Pre-configured ``boto3.Session``.
    """

    def __init__(
        self,
        listener_arn: str,
        region: Optional[str] = None,
        role_arn: Optional[str] = None,
        session: Optional[boto3.Session] = None,
    ):
        super().__init__(listener_arn, "elbv2", region=region, role_arn=role_arn, session=session)

    @property
    def exists(self) -> bool:
        """Return ``True`` if the listener exists.

        Returns ``False`` if the API raises ``ListenerNotFoundException``
        (error code ``ListenerNotFound``).
        """
        try:
            self._client.describe_listeners(ListenerArns=[self._resource_id])
            return True
        except ClientError as err:
            if err.response["Error"]["Code"] == "ListenerNotFound":
                return False
            raise

    @property
    def listener_arn(self) -> str:
        """Return the ARN of the listener.

        :rtype: str
        """
        return self._resource_id

    # -- Delete --------------------------------------------------------------

    def delete(self) -> None:
        """Delete the listener.

        Idempotent -- does nothing if the listener does not exist.
        Other errors, such as ``ResourceInUseException``, are re-raised.
        """
        try:
            self._client.delete_listener(ListenerArn=self._resource_id)
            LOG.info("Deleted listener %s", self._resource_id)
        except ClientError as err:
            if err.response["Error"]["Code"] == "ListenerNotFound":
                LOG.info("Listener %s does not exist.", self._resource_id)
            else:
                raise
