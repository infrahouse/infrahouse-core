"""
Security Group resource wrapper.

Provides ``exists`` / ``delete()`` support, and lists what holds a group: the network interfaces in it
and the other groups whose rules reference it.

AWS refuses to delete a group that is still in use, with ``DependencyViolation``. ``delete()`` then
raises :class:`~infrahouse_core.aws.exceptions.IHSecurityGroupInUse`, which names the network interfaces
and the referencing groups. The caller is responsible for removing them, with one exception:
``delete(remove_orphaned_lambda_enis=True)`` removes the network interfaces that deleted Lambda
functions left behind, and tries again.
"""

from __future__ import annotations

from dataclasses import dataclass
from logging import getLogger
from typing import List, Optional, Sequence

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from infrahouse_core.aws.base import AWSResource
from infrahouse_core.aws.exceptions import IHSecurityGroupInUse

LOG = getLogger(__name__)

# How a Lambda function's network interface describes itself: "AWS Lambda VPC ENI-<function name>".
_LAMBDA_DESCRIPTION_PREFIX = "AWS Lambda VPC ENI"

# The filters of describe_security_groups that find the groups with an inbound or an outbound rule
# naming a group.
_REFERENCING_RULE_FILTERS = ("ip-permission.group-id", "egress.ip-permission.group-id")


@dataclass(frozen=True)
class NetworkInterface:
    """A network interface in a security group, as far as deleting the group cares.

    :param network_interface_id: ID of the network interface (e.g. ``eni-0123456789abcdef0``).
    :param status: ``available``, ``in-use``, ``attaching``, ``detaching`` or ``associated``.
    :param interface_type: The interface type, e.g. ``interface``, ``lambda`` or ``efs``.
    :param description: The interface's description; empty if it has none.
    :param attachment_id: ID of the interface's attachment, or ``None`` if it has none.
    :param instance_id: ID of the instance the interface is attached to, or ``None``. An in-use Lambda
        interface has an attachment, but no instance.
    """

    network_interface_id: str
    status: str
    interface_type: str
    description: str
    attachment_id: Optional[str] = None
    instance_id: Optional[str] = None

    # --- Public properties ---

    @property
    def is_orphaned_lambda_interface(self) -> bool:
        """``True`` for an interface a Lambda function left behind: ``available``, with no attachment,
        and described as a Lambda interface.

        Nothing uses such an interface any more, and nothing will. An ``in-use`` Lambda interface is not
        one: it belongs to a live function, or to one AWS hasn't released the interface of yet.
        """
        return (
            self.status == "available"
            and self.attachment_id is None
            and self.description.startswith(_LAMBDA_DESCRIPTION_PREFIX)
        )

    # --- Public methods ---

    def describe(self) -> str:
        """Return the interface for a message: ``eni-... (status[, type][, instance i-...][, description])``.

        The type is left out when it's the default, ``interface``.
        """
        details = [self.status]
        if self.interface_type and self.interface_type != "interface":
            details.append(self.interface_type)
        if self.instance_id:
            details.append(f"instance {self.instance_id}")
        if self.description:
            details.append(self.description)
        return f"{self.network_interface_id} ({', '.join(details)})"

    @classmethod
    def from_api(cls, interface: dict) -> NetworkInterface:
        """Build one from an item of ``describe_network_interfaces``'s ``NetworkInterfaces``."""
        attachment = interface.get("Attachment") or {}
        return cls(
            network_interface_id=interface["NetworkInterfaceId"],
            status=interface.get("Status", ""),
            interface_type=interface.get("InterfaceType", ""),
            description=interface.get("Description", ""),
            attachment_id=attachment.get("AttachmentId"),
            instance_id=attachment.get("InstanceId"),
        )


class SecurityGroup(AWSResource):
    """Wrapper around an EC2 Security Group.

    :param group_id: ID of the Security Group (e.g. ``sg-0123456789abcdef0``).
    :param region: AWS region.
    :param role_arn: IAM role ARN for cross-account access.
    :param session: Pre-configured ``boto3.Session``.
    """

    def __init__(
        self,
        group_id: str,
        region: Optional[str] = None,
        role_arn: Optional[str] = None,
        session: Optional[boto3.Session] = None,
    ):
        super().__init__(group_id, "ec2", region=region, role_arn=role_arn, session=session)

    # --- Public properties ---

    @property
    def exists(self) -> bool:
        """Return ``True`` if the Security Group exists.

        Returns ``False`` if the API raises ``InvalidGroup.NotFound``.
        """
        try:
            self._client.describe_security_groups(
                GroupIds=[self._resource_id],
            )
            return True
        except ClientError as err:
            if err.response["Error"]["Code"] == "InvalidGroup.NotFound":
                return False
            raise

    @property
    def group_id(self) -> str:
        """Return the ID of the Security Group.

        :rtype: str
        """
        return self._resource_id

    @property
    def network_interfaces(self) -> List[NetworkInterface]:
        """Return the network interfaces in the group, in any state.

        Empty if the group doesn't exist.

        :rtype: list(NetworkInterface)
        """
        paginator = self._client.get_paginator("describe_network_interfaces")
        return [
            NetworkInterface.from_api(interface)
            for page in paginator.paginate(Filters=[{"Name": "group-id", "Values": [self._resource_id]}])
            for interface in page.get("NetworkInterfaces", [])
        ]

    @property
    def referencing_group_ids(self) -> List[str]:
        """Return the IDs of the other security groups with an inbound or an outbound rule naming this
        group, sorted.

        Only groups this account can describe in this region are found: a rule in another account's group,
        over VPC peering or in a shared VPC, can reference the group too. A rule of the group that names
        the group itself isn't counted; it doesn't keep the group from being deleted.

        :rtype: list(str)
        """
        paginator = self._client.get_paginator("describe_security_groups")
        group_ids = {
            group["GroupId"]
            for rule_filter in _REFERENCING_RULE_FILTERS
            for page in paginator.paginate(Filters=[{"Name": rule_filter, "Values": [self._resource_id]}])
            for group in page.get("SecurityGroups", [])
        }
        group_ids.discard(self._resource_id)
        return sorted(group_ids)

    # --- Public methods ---

    def delete(self, *, remove_orphaned_lambda_enis: bool = False) -> None:
        """Delete the Security Group.

        Idempotent -- does nothing if the Security Group does not exist.

        If the group is in use, ``delete()`` raises :class:`~infrahouse_core.aws.exceptions.IHSecurityGroupInUse`,
        which names the network interfaces in the group and the groups whose rules reference it.

        With ``remove_orphaned_lambda_enis``, a failed delete is followed by deleting the group's network
        interfaces that deleted Lambda functions left behind (see
        :attr:`NetworkInterface.is_orphaned_lambda_interface`), and, if any went, by one more try. An
        interface that can't be deleted is logged and left; the error then lists it. ``in-use`` interfaces
        are never touched: they belong to a live instance, or to a Lambda function AWS hasn't released
        them for yet, and are the caller's to wait for.

        EC2 is eventually consistent: right after the interfaces go, the retry can still fail. The error
        then names the interfaces this call removed, in its message and in
        ``removed_network_interface_ids``, and a later ``delete()`` can succeed. ``delete()`` doesn't wait
        or retry more than once; that is the caller's choice.

        :param remove_orphaned_lambda_enis: Delete the Lambda leftovers that keep the group in use.
        :raises IHSecurityGroupInUse: If the group is still in use. It is the ``DependencyViolation``
            ``ClientError``, with a message that names what holds the group.
        :raises ClientError: For other AWS API errors. With ``remove_orphaned_lambda_enis``, also if the
            network interfaces to clean up can't be listed.
        """
        try:
            self._delete_group()
        except ClientError as err:
            if err.response["Error"]["Code"] != "DependencyViolation":
                raise
            removed = self._remove_orphaned_lambda_interfaces() if remove_orphaned_lambda_enis else []
            if not removed:
                raise self._in_use_error(err) from err
            LOG.info("Trying again to delete Security Group %s.", self._resource_id)
            try:
                self._delete_group()
            except ClientError as retry_err:
                if retry_err.response["Error"]["Code"] == "DependencyViolation":
                    raise self._in_use_error(retry_err, removed_interface_ids=removed) from retry_err
                raise

    # --- Private methods ---

    @staticmethod
    def _count(number: int, noun: str) -> str:
        """``1 network interface``, ``2 network interfaces``."""
        return f"{number} {noun}{'' if number == 1 else 's'}"

    def _delete_group(self) -> None:
        """Delete the group; a group that doesn't exist is no error.

        :raises ClientError: ``DependencyViolation`` if the group is in use, or another error.
        """
        try:
            self._client.delete_security_group(GroupId=self._resource_id)
            LOG.info("Deleted Security Group %s", self._resource_id)
        except ClientError as err:
            if err.response["Error"]["Code"] == "InvalidGroup.NotFound":
                LOG.info("Security Group %s does not exist.", self._resource_id)
            else:
                raise

    def _in_use_error(self, error: ClientError, removed_interface_ids: Sequence[str] = ()) -> IHSecurityGroupInUse:
        """Build the error for a group still in use, naming what holds it.

        The lookups only explain ``error``: if one fails, with an AWS error or a botocore one such as a
        connection error, the message says so and the in-use error is still the one raised, not the
        lookup's error.

        :param error: The ``DependencyViolation`` error.
        :param removed_interface_ids: Orphaned Lambda interfaces this call removed before ``error``.
        """
        interfaces: List[NetworkInterface] = []
        group_ids: List[str] = []
        group_id = self._resource_id
        try:
            interfaces = self.network_interfaces
        except (BotoCoreError, ClientError) as err:
            LOG.warning("Couldn't list the network interfaces of Security Group %s: %s", group_id, err)
            parts = [
                f"Security group {group_id} has a dependent object.",
                f"Couldn't list its network interfaces: {self._reason(err)}.",
            ]
            interfaces_listed = False
        else:
            interfaces_listed = True
            if interfaces:
                listed = ", ".join(interface.describe() for interface in interfaces)
                parts = [
                    f"Security group {group_id} is in use by "
                    f"{self._count(len(interfaces), 'network interface')}: {listed}."
                ]
            else:
                parts = [f"Security group {group_id} has a dependent object, but no network interface is in it."]
        try:
            group_ids = self.referencing_group_ids
        except (BotoCoreError, ClientError) as err:
            LOG.warning("Couldn't list the security groups that reference %s: %s", group_id, err)
            parts.append(f"Couldn't list the security groups that reference it: {self._reason(err)}.")
        else:
            if group_ids:
                parts.append(
                    f"Rules in {self._count(len(group_ids), 'security group')} reference it: {', '.join(group_ids)}."
                )
            elif interfaces_listed and not interfaces and not removed_interface_ids:
                parts.append(
                    "No security group in this account and region has a rule that references it; a rule in "
                    "another account's security group (over VPC peering or in a shared VPC) still can."
                )
        if removed_interface_ids:
            parts.append(
                f"This call just removed {self._count(len(removed_interface_ids), 'orphaned Lambda network interface')}"
                f" from it: {', '.join(removed_interface_ids)}. AWS can take a moment to release the group after"
                " that; deleting it again shortly may succeed."
            )
        return IHSecurityGroupInUse(
            " ".join(parts),
            error,
            group_id=group_id,
            network_interfaces=interfaces,
            referencing_group_ids=group_ids,
            removed_network_interface_ids=removed_interface_ids,
        )

    @staticmethod
    def _reason(err: Exception) -> str:
        """Why a lookup failed, for a message: the AWS error code, or botocore's message."""
        if isinstance(err, ClientError):
            return err.response["Error"].get("Code", "Unknown")
        return str(err)

    def _remove_orphaned_lambda_interfaces(self) -> List[str]:
        """Delete the group's network interfaces that deleted Lambda functions left behind.

        An interface that is already gone counts as removed. One that can't be deleted for another
        reason is logged and left.

        :return: IDs of the interfaces removed; if there are any, deleting the group again can help.
        :raises ClientError: If the group's network interfaces can't be listed.
        """
        removed: List[str] = []
        for interface in self.network_interfaces:
            if not interface.is_orphaned_lambda_interface:
                continue
            interface_id = interface.network_interface_id
            try:
                self._client.delete_network_interface(NetworkInterfaceId=interface_id)
                LOG.info(
                    "Deleted orphaned Lambda network interface %s (%s) of Security Group %s",
                    interface_id,
                    interface.description,
                    self._resource_id,
                )
                removed.append(interface_id)
            except ClientError as err:
                if err.response["Error"]["Code"] == "InvalidNetworkInterfaceID.NotFound":
                    LOG.info("Network interface %s does not exist.", interface_id)
                    removed.append(interface_id)
                else:
                    LOG.warning(
                        "Couldn't delete orphaned Lambda network interface %s of Security Group %s: %s",
                        interface_id,
                        self._resource_id,
                        err,
                    )
        return removed
