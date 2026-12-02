"""Top level exceptions.

The exception hierarchy repeats the structure of the infrahouse_core package.
Each module in the package has its own exceptions.py module.
The module exceptions are inherited from the upper module exceptions.

"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Optional, Sequence, Tuple

from botocore.exceptions import ClientError

from infrahouse_core.exceptions import IHCoreException

if TYPE_CHECKING:  # pragma: no cover
    from infrahouse_core.aws.security_group import NetworkInterface


class IHAWSException(IHCoreException):
    """AWS related InfraHouse exception"""


class IHBootstrapException(IHAWSException):
    """Instance bootstrap related InfraHouse exception"""


class IHBootstrapFailed(IHBootstrapException):
    """The instance finished bootstrapping unsuccessfully"""


class IHBootstrapTimeout(IHBootstrapException):
    """The instance didn't finish bootstrapping in the allotted time"""


class IHBootstrapUnknown(IHBootstrapException):
    """The instance bootstrap state can not be determined"""


class IHEC2Exception(IHAWSException):
    """EC2 related InfraHouse exception"""


class IHEC2InstanceNotFound(IHEC2Exception, ClientError):
    """EC2 doesn't know the instance.

    EC2 says so in two ways. For an ID it has no record of, ``DescribeInstances`` fails with
    ``InvalidInstanceID.NotFound``. A terminated instance stays listed for a while, then EC2 purges it, and from
    then on ``DescribeInstances`` succeeds with no reservation in the response. Both raise this.

    It is the ``ClientError`` EC2 returns for an unknown ID: ``response["Error"]["Code"]`` is
    ``InvalidInstanceID.NotFound``, so callers that already handle that error handle a purged instance the same way.
    When EC2 returned the error, this is chained to it, :attr:`original_error` holds it, and its operation name is
    kept. When EC2 returned no reservation, :attr:`original_error` is ``None`` and the operation is
    ``DescribeInstances``. Either way ``response["Error"]["Message"]`` is :attr:`message`.

    :param instance_id: ID of the instance.
    :param error: The ``InvalidInstanceID.NotFound`` error EC2 returned, or ``None`` when it returned no reservation.
    """

    ERROR_CODE = "InvalidInstanceID.NotFound"
    OPERATION_NAME = "DescribeInstances"

    def __init__(self, instance_id: str, error: Optional[ClientError] = None):
        message = (
            f"Instance {instance_id} is not known to EC2: it doesn't exist in this account and region, "
            "or it was terminated and EC2 no longer lists it."
        )
        if error is None:
            response = {"Error": {"Code": self.ERROR_CODE, "Message": message}}
            operation_name = self.OPERATION_NAME
        else:
            response = dict(error.response)
            response["Error"] = {**error.response.get("Error", {}), "Message": message}
            operation_name = error.operation_name
        super().__init__(response, operation_name)
        self.message = message
        self.instance_id = instance_id
        self.original_error = error

    def __reduce__(self) -> Tuple[Callable[..., IHEC2InstanceNotFound], tuple]:
        """Pickle as this class, not as the plain ``ClientError`` that ``ClientError.__reduce__`` gives."""
        return self.__class__, (self.instance_id, self.original_error)


class IHDynamoDBException(IHAWSException):
    """DynamoDB related InfraHouse exception"""


class IHItemNotFound(IHDynamoDBException):
    """Requested DynamoDB item doesn't exist"""


class IHSecretsManagerException(IHAWSException):
    """Secrets Manager related InfraHouse exception"""


class IHSecretNotFound(IHSecretsManagerException):
    """Requested secret doesn't exist"""


class IHEFSException(IHAWSException):
    """EFS related InfraHouse exception"""


class IHEFSMountTargetsTimeout(IHEFSException):
    """An EFS file system's mount targets didn't go away in the allotted time"""


class IHSecurityGroupException(IHAWSException):
    """Security group related InfraHouse exception"""


class IHSecurityGroupInUse(IHSecurityGroupException, ClientError):
    """A security group can't be deleted because something still uses it.

    Raised instead of the ``DependencyViolation`` ``ClientError`` that ``delete_security_group`` returned,
    and chained to it. It still is that ``ClientError``: ``response["Error"]["Code"]`` is
    ``DependencyViolation`` and ``operation_name`` is the original one, so callers that catch
    ``ClientError`` keep working. ``response["Error"]["Message"]`` is :attr:`message`, which names what
    holds the group, in place of AWS's "resource ... has a dependent object".

    :param message: What holds the group, for people.
    :param error: The ``DependencyViolation`` error ``delete_security_group`` raised.
    :param group_id: ID of the security group.
    :param network_interfaces: The network interfaces in the group when the delete failed.
    :param referencing_group_ids: IDs of the other security groups whose rules reference the group.
    :param removed_network_interface_ids: IDs of the orphaned Lambda network interfaces the failed
        ``delete()`` removed before its last try. EC2 can take a moment to release the group after they
        go, so when this isn't empty, deleting the group again shortly may succeed.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        message: str,
        error: ClientError,
        *,
        group_id: str,
        network_interfaces: Sequence[NetworkInterface] = (),
        referencing_group_ids: Sequence[str] = (),
        removed_network_interface_ids: Sequence[str] = (),
    ):
        response = dict(error.response)
        response["Error"] = {**error.response.get("Error", {}), "Message": message}
        super().__init__(response, error.operation_name)
        self.message = message
        self.original_error = error
        self.group_id = group_id
        self.network_interfaces = tuple(network_interfaces)
        self.referencing_group_ids = tuple(referencing_group_ids)
        self.removed_network_interface_ids = tuple(removed_network_interface_ids)

    def __reduce__(self) -> Tuple[Callable[..., IHSecurityGroupInUse], tuple]:
        """Pickle as this class, not as the plain ``ClientError`` that ``ClientError.__reduce__`` gives."""
        return (
            self._unpickle,
            (
                self.message,
                self.original_error,
                self.group_id,
                self.network_interfaces,
                self.referencing_group_ids,
                self.removed_network_interface_ids,
            ),
        )

    @classmethod
    def _unpickle(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        cls,
        message: str,
        error: ClientError,
        group_id: str,
        network_interfaces: Sequence[NetworkInterface],
        referencing_group_ids: Sequence[str],
        removed_network_interface_ids: Sequence[str],
    ) -> IHSecurityGroupInUse:
        """Rebuild a pickled instance: the constructor takes the group's details as keyword arguments."""
        return cls(
            message,
            error,
            group_id=group_id,
            network_interfaces=network_interfaces,
            referencing_group_ids=referencing_group_ids,
            removed_network_interface_ids=removed_network_interface_ids,
        )


class IHInstanceIdentityException(IHAWSException):
    """Instance identity document related InfraHouse exception"""


class IHInstanceIdentityInvalid(IHInstanceIdentityException):
    """The instance identity document or its signature failed verification"""


class IHUnknownRegion(IHInstanceIdentityException):
    """There is no AWS certificate for the region to verify an instance identity document with"""


class IHIdentityCertificateExpired(IHInstanceIdentityException):
    """The region's instance identity certificate isn't valid now: it expired, or isn't valid yet"""
