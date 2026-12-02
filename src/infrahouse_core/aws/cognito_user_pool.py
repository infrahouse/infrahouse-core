"""
Cognito user pool resource wrapper.

Provides ``exists`` / ``delete()`` support for Amazon Cognito user pools.
"""

from __future__ import annotations

from logging import getLogger
from typing import List, Optional

from boto3 import Session
from botocore.exceptions import BotoCoreError, ClientError

from infrahouse_core.aws.base import AWSResource
from infrahouse_core.aws.exceptions import (
    IHCognitoUserPoolDeletionProtected,
    IHCognitoUserPoolNotFound,
)

LOG = getLogger(__name__)

#: The ``DeletionProtection`` value of a user pool that can't be deleted.
_DELETION_PROTECTION_ACTIVE = "ACTIVE"


class CognitoUserPool(AWSResource):
    """Wrapper around an Amazon Cognito user pool.

    The user pool ID is the part after ``userpool/`` in the pool's ARN, e.g. ``us-east-1_CWbduwxZL``. It starts
    with the pool's region, which is the region used when ``region`` isn't given.

    :param user_pool_id: ID of the user pool.
    :param region: AWS region. Defaults to the region in ``user_pool_id``.
    :param role_arn: IAM role ARN for cross-account access.
    :param session: Pre-configured ``boto3.Session``.
    """

    def __init__(
        self,
        user_pool_id: str,
        region: Optional[str] = None,
        role_arn: Optional[str] = None,
        session: Optional[Session] = None,
    ):
        super().__init__(
            user_pool_id,
            "cognito-idp",
            region=region or self._region_of(user_pool_id),
            role_arn=role_arn,
            session=session,
        )

    # --- Public properties ---

    @property
    def deletion_protection(self) -> bool:
        """Return ``True`` if the pool's deletion protection is active.

        :raises IHCognitoUserPoolNotFound: If the pool doesn't exist. It is a ``ClientError`` with error code
            ``ResourceNotFoundException``.
        :raises ClientError: On other AWS API errors.
        """
        return self._describe_user_pool().get("DeletionProtection") == _DELETION_PROTECTION_ACTIVE

    @property
    def domains(self) -> List[str]:
        """Return the pool's domains: its prefix domain (``Domain``), then its custom domain (``CustomDomain``).

        Either may be missing; an empty list means the pool has no domain.

        :raises IHCognitoUserPoolNotFound: If the pool doesn't exist. It is a ``ClientError`` with error code
            ``ResourceNotFoundException``.
        :raises ClientError: On other AWS API errors.
        """
        return self._domains_of(self._describe_user_pool())

    @property
    def exists(self) -> bool:
        """Return ``True`` if the user pool exists.

        :raises ClientError: On AWS API errors other than ``ResourceNotFoundException``.
        """
        try:
            self._describe_user_pool()
            return True
        except IHCognitoUserPoolNotFound:
            return False

    @property
    def user_pool_id(self) -> str:
        """Return the user pool ID.

        :rtype: str
        """
        return self._resource_id

    # --- Public methods ---

    def delete(self) -> None:
        """Delete the user pool, after its domains.

        ``DeleteUserPool`` fails while the pool has a domain, so its prefix domain and its custom domain are
        deleted first. A pool whose deletion protection is active isn't touched: this raises instead, since
        deactivating the protection takes ``UpdateUserPool``, which resets every setting it isn't given.

        Idempotent: does nothing if the pool doesn't exist, and a domain or pool that goes away during the delete
        is taken as deleted.

        :raises IHCognitoUserPoolDeletionProtected: If the pool's deletion protection is active.
        :raises ClientError: On other AWS API errors.
        """
        try:
            pool = self._describe_user_pool()
        except IHCognitoUserPoolNotFound:
            LOG.info("Cognito user pool %s does not exist.", self.user_pool_id)
            return

        if pool.get("DeletionProtection") == _DELETION_PROTECTION_ACTIVE:
            raise IHCognitoUserPoolDeletionProtected(self.user_pool_id)

        for domain in self._domains_of(pool):
            self._delete_domain(domain)

        try:
            self._client.delete_user_pool(UserPoolId=self.user_pool_id)
            LOG.info("Deleted Cognito user pool %s", self.user_pool_id)
        except ClientError as err:
            code = err.response["Error"]["Code"]
            if code == "ResourceNotFoundException":
                LOG.info("Cognito user pool %s does not exist.", self.user_pool_id)
                return
            if code == "InvalidParameterException":
                # Deletion protection may have been activated since the pool was described.
                pool = self._describe_again(err)
                if pool is not None and pool.get("DeletionProtection") == _DELETION_PROTECTION_ACTIVE:
                    raise IHCognitoUserPoolDeletionProtected(self.user_pool_id) from err
            raise

    # --- Private methods ---

    def _delete_domain(self, domain: str) -> None:
        """Delete one of the pool's domains; a domain that is already gone counts as deleted.

        :param domain: The prefix domain or the custom domain.
        :raises ClientError: On AWS API errors, unless the domain is gone.
        """
        try:
            self._client.delete_user_pool_domain(Domain=domain, UserPoolId=self.user_pool_id)
            LOG.info("Deleted domain %s of Cognito user pool %s", domain, self.user_pool_id)
        except ClientError as err:
            code = err.response["Error"]["Code"]
            if code == "ResourceNotFoundException":
                LOG.info("Domain %s of Cognito user pool %s does not exist.", domain, self.user_pool_id)
                return
            if code == "InvalidParameterException":
                # Cognito may report a domain that is no longer there as an invalid parameter: the pool says.
                pool = self._describe_again(err)
                if pool is None or domain not in self._domains_of(pool):
                    LOG.info("Domain %s of Cognito user pool %s is already gone.", domain, self.user_pool_id)
                    return
            raise

    def _describe_again(self, error: ClientError) -> Optional[dict]:
        """Describe the pool again, to explain ``error``.

        :param error: The error to explain.
        :return: The pool's description, or ``None`` if the pool no longer exists.
        :raises ClientError: ``error`` itself, when the pool can't be described: the lookup's failure is logged,
            never raised in place of ``error``.
        """
        try:
            return self._describe_user_pool()
        except IHCognitoUserPoolNotFound:
            return None
        except (ClientError, BotoCoreError) as lookup_error:
            LOG.warning(
                "Can't describe Cognito user pool %s to explain %s: %s",
                self.user_pool_id,
                error.response["Error"].get("Code"),
                lookup_error,
            )
            raise error from None

    def _describe_user_pool(self) -> dict:
        """Return the pool's description, the ``UserPool`` of ``DescribeUserPool``.

        :raises IHCognitoUserPoolNotFound: If ``describe_user_pool`` raises ``ResourceNotFoundException``.
        :raises ClientError: On other AWS API errors.
        """
        try:
            return self._client.describe_user_pool(UserPoolId=self.user_pool_id)["UserPool"]
        except ClientError as err:
            if err.response["Error"]["Code"] == "ResourceNotFoundException":
                raise IHCognitoUserPoolNotFound(self.user_pool_id, err) from err
            raise

    @staticmethod
    def _domains_of(pool: dict) -> List[str]:
        """Return the domains in a pool's description: ``Domain``, then ``CustomDomain``, each if set.

        :param pool: The pool's description.
        """
        return [pool[key] for key in ("Domain", "CustomDomain") if pool.get(key)]

    @staticmethod
    def _region_of(user_pool_id: str) -> Optional[str]:
        """Return the region a user pool ID starts with (``us-east-1`` for ``us-east-1_CWbduwxZL``), if any.

        :param user_pool_id: ID of the user pool.
        """
        region, separator, _ = user_pool_id.partition("_")
        return region if separator and region else None
