"""
ELB Listener Rule resource wrapper.

Provides ``exists`` / ``delete()`` support for ELBv2 listener rules.
"""

from __future__ import annotations

from logging import getLogger
from typing import Optional

import boto3
from botocore.exceptions import ClientError

from infrahouse_core.aws.base import AWSResource
from infrahouse_core.aws.exceptions import IHELBListenerRuleNotFound

LOG = getLogger(__name__)


class ELBListenerRule(AWSResource):
    """Wrapper around an ELBv2 Listener Rule.

    Every listener has one default rule. AWS doesn't delete a default rule on
    its own (``OperationNotPermittedException``); it goes when its listener is
    deleted. ``delete()`` on a default rule is therefore a logged no-op, and
    ``exists`` keeps reporting ``True`` for it until the listener is deleted.
    Use :attr:`is_default` to tell a default rule apart.

    :param rule_arn: ARN of the listener rule.
    :param region: AWS region.
    :param role_arn: IAM role ARN for cross-account access.
    :param session: Pre-configured ``boto3.Session``.
    """

    def __init__(
        self,
        rule_arn: str,
        region: Optional[str] = None,
        role_arn: Optional[str] = None,
        session: Optional[boto3.Session] = None,
    ):
        super().__init__(rule_arn, "elbv2", region=region, role_arn=role_arn, session=session)

    @property
    def exists(self) -> bool:
        """Return ``True`` if the rule exists, a default rule included.

        Returns ``False`` if the API raises ``RuleNotFoundException``
        (error code ``RuleNotFound``) or returns no rule.
        """
        return self._describe_rule() is not None

    @property
    def is_default(self) -> bool:
        """Return ``True`` if this is its listener's default rule.

        :raises IHELBListenerRuleNotFound: if the rule does not exist: the API raises ``RuleNotFound``
            or returns no rule. It is a ``ClientError`` with error code ``RuleNotFound``.
        :raises botocore.exceptions.ClientError: if the API call fails otherwise.
        """
        return self._get_rule()["IsDefault"]

    @property
    def rule_arn(self) -> str:
        """Return the ARN of the listener rule.

        :rtype: str
        """
        return self._resource_id

    # -- Delete --------------------------------------------------------------

    def delete(self) -> None:
        """Delete the listener rule.

        Idempotent -- does nothing if the rule does not exist.

        A default rule can't be deleted on its own: AWS raises
        ``OperationNotPermittedException`` (error code ``OperationNotPermitted``).
        The rule goes with its listener, so for a default rule this logs that and
        does nothing. ``OperationNotPermitted`` for a rule that is not the default
        rule is re-raised, as are other errors.
        """
        try:
            self._client.delete_rule(RuleArn=self._resource_id)
            LOG.info("Deleted listener rule %s", self._resource_id)
        except ClientError as err:
            code = err.response["Error"]["Code"]
            if code == "RuleNotFound":
                LOG.info("Listener rule %s does not exist.", self._resource_id)
                return
            if code != "OperationNotPermitted":
                raise

            # Only a default rule is expected to refuse deletion; confirm it is one.
            rule = self._describe_rule()
            if rule is None:
                LOG.info("Listener rule %s does not exist.", self._resource_id)
            elif rule["IsDefault"]:
                LOG.info(
                    "Listener rule %s is the default rule of its listener. "
                    "It can't be deleted on its own; it is deleted with the listener.",
                    self._resource_id,
                )
            else:
                raise

    # -- Private methods -----------------------------------------------------

    def _describe_rule(self) -> Optional[dict]:
        """Return the rule's description, or ``None`` if the rule does not exist.

        :raises botocore.exceptions.ClientError: on errors other than ``RuleNotFound``.
        """
        try:
            return self._get_rule()
        except ClientError as err:
            if err.response["Error"]["Code"] == "RuleNotFound":
                return None
            raise

    def _get_rule(self) -> dict:
        """Return the rule's description.

        :raises IHELBListenerRuleNotFound: if ``describe_rules`` raises ``RuleNotFound`` or returns no rule.
        :raises botocore.exceptions.ClientError: on other errors.
        """
        try:
            response = self._client.describe_rules(RuleArns=[self._resource_id])
        except ClientError as err:
            if err.response["Error"]["Code"] == "RuleNotFound":
                raise IHELBListenerRuleNotFound(self._resource_id, err) from err
            raise
        rules = response.get("Rules", [])
        if not rules:
            raise IHELBListenerRuleNotFound(self._resource_id)
        return rules[0]
