"""Top level exceptions.

The exception hierarchy repeats the structure of the infrahouse_core package.
Each module in the package has its own exceptions.py module.
The module exceptions are inherited from the upper module exceptions.

"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Dict, Optional, Sequence, Tuple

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


class _NotFoundClientError(ClientError):
    """A ``ClientError`` that says, for people, what AWS doesn't know.

    AWS says a resource is missing in two ways: an error (each service has its own code), or, for some APIs, a
    successful response with an empty list. Either way the subclass is the ``ClientError`` the service returns for a
    missing resource, so callers that already handle that error handle the empty list the same way.
    ``response["Error"]["Message"]`` is :attr:`message`. When AWS returned the error, this is chained to it,
    :attr:`original_error` holds it, and its code and operation name are kept. When AWS returned an empty list,
    :attr:`original_error` is ``None``, the code is :attr:`ERROR_CODE` and the operation is :attr:`OPERATION_NAME`.

    :param message: What is missing, for people.
    :param error: The error AWS returned, or ``None`` when it returned an empty list.
    """

    #: The code AWS returns when the resource is missing, from botocore's service model.
    ERROR_CODE = ""
    #: The operation that returned the empty list.
    OPERATION_NAME = ""

    def __init__(self, message: str, error: Optional[ClientError] = None):
        if error is None:
            response = {"Error": {"Code": self.ERROR_CODE, "Message": message}}
            operation_name = self.OPERATION_NAME
        else:
            response = dict(error.response)
            response["Error"] = {**error.response.get("Error", {}), "Message": message}
            operation_name = error.operation_name
        super().__init__(response, operation_name)
        self.message = message
        self.original_error = error


class IHEC2Exception(IHAWSException):
    """EC2 related InfraHouse exception"""


class IHEC2InstanceNotFound(IHEC2Exception, _NotFoundClientError):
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
        super().__init__(
            f"Instance {instance_id} is not known to EC2: it doesn't exist in this account and region, "
            "or it was terminated and EC2 no longer lists it.",
            error,
        )
        self.instance_id = instance_id

    def __reduce__(self) -> Tuple[Callable[..., IHEC2InstanceNotFound], tuple]:
        """Pickle as this class, not as the plain ``ClientError`` that ``ClientError.__reduce__`` gives."""
        return self.__class__, (self.instance_id, self.original_error)


class IHVPCEndpointDeletionRefused(IHEC2Exception, ClientError):
    """EC2 refused to delete a VPC endpoint.

    ``DeleteVpcEndpoints`` is a batch call: when it can't delete an endpoint, it doesn't fail, it succeeds and lists
    the endpoint under ``Unsuccessful`` with its own error code and message. For example, a Gateway Load Balancer
    endpoint whose routes still exist, or an endpoint another service manages. ``VPCEndpoint.delete()`` raises this
    for any such entry other than not-found (the endpoint is already gone).

    It is a ``ClientError`` carrying that entry's code: ``response["Error"]["Code"]`` is :attr:`error_code` and
    ``operation_name`` is ``DeleteVpcEndpoints``, so callers that catch ``ClientError`` or check the code keep
    working. ``response["Error"]["Message"]`` is :attr:`message`, which names the endpoint, the code and EC2's
    message. There is no AWS exception to chain to: EC2 returned the refusal in a successful response.

    :param vpc_endpoint_id: ID of the VPC endpoint.
    :param error_code: The code EC2 listed for the endpoint under ``Unsuccessful``.
    :param error_message: The message EC2 listed for the endpoint under ``Unsuccessful``.
    """

    OPERATION_NAME = "DeleteVpcEndpoints"

    def __init__(self, vpc_endpoint_id: str, error_code: str, error_message: str):
        message = f"EC2 refused to delete VPC endpoint {vpc_endpoint_id}: {error_code}: {error_message}"
        super().__init__({"Error": {"Code": error_code, "Message": message}}, self.OPERATION_NAME)
        self.message = message
        self.vpc_endpoint_id = vpc_endpoint_id
        self.error_code = error_code
        self.error_message = error_message

    def __reduce__(self) -> Tuple[Callable[..., IHVPCEndpointDeletionRefused], tuple]:
        """Pickle as this class, not as the plain ``ClientError`` that ``ClientError.__reduce__`` gives."""
        return self.__class__, (self.vpc_endpoint_id, self.error_code, self.error_message)


class IHAutoScalingException(IHAWSException):
    """Auto Scaling related InfraHouse exception"""


class IHASGNotFound(IHAutoScalingException):
    """Auto Scaling doesn't list the Auto Scaling group.

    ``DescribeAutoScalingGroups`` has no not-found error: for a group name it doesn't know, it returns an empty
    ``AutoScalingGroups`` list. So this is not a ``ClientError``.

    :param asg_name: Name of the Auto Scaling group.
    """

    OPERATION_NAME = "DescribeAutoScalingGroups"

    def __init__(self, asg_name: str):
        self.message = (
            f"Auto Scaling group {asg_name} doesn't exist: {self.OPERATION_NAME} lists no group by that name "
            "in this account and region."
        )
        super().__init__(self.message)
        self.asg_name = asg_name

    def __reduce__(self) -> Tuple[Callable[..., IHASGNotFound], tuple]:
        """Pickle with the group name, which the constructor takes, not the message."""
        return self.__class__, (self.asg_name,)


class IHASGInstanceNotFound(IHAutoScalingException):
    """Auto Scaling doesn't list the instance, so it has no lifecycle state.

    The instance isn't in an Auto Scaling group: it was detached, was never in one, or was terminated long enough
    ago that Auto Scaling no longer lists it. EC2 may still know it. ``DescribeAutoScalingInstances`` has no
    not-found error: it returns an empty ``AutoScalingInstances`` list. So this is not a ``ClientError``.

    :param instance_id: ID of the instance.
    """

    OPERATION_NAME = "DescribeAutoScalingInstances"

    def __init__(self, instance_id: str):
        self.message = (
            f"Auto Scaling doesn't list instance {instance_id}: {self.OPERATION_NAME} returned no instance. "
            "It isn't in an Auto Scaling group: it was detached, was never in one, "
            "or was terminated long enough ago that Auto Scaling no longer lists it."
        )
        super().__init__(self.message)
        self.instance_id = instance_id

    def __reduce__(self) -> Tuple[Callable[..., IHASGInstanceNotFound], tuple]:
        """Pickle with the instance ID, which the constructor takes, not the message."""
        return self.__class__, (self.instance_id,)


class IHELBException(IHAWSException):
    """Elastic Load Balancing (ELBv2) related InfraHouse exception"""


class IHELBListenerRuleNotFound(IHELBException, _NotFoundClientError):
    """ELBv2 doesn't know the listener rule.

    ``DescribeRules`` says so with ``RuleNotFoundException``, whose code is ``RuleNotFound``; should it return an
    empty ``Rules`` list instead, that raises this too. It is that ``ClientError``: ``response["Error"]["Code"]`` is
    ``RuleNotFound``, chained to ELBv2's error when there was one.

    :param rule_arn: ARN of the listener rule.
    :param error: The ``RuleNotFound`` error ELBv2 returned, or ``None`` when it returned no rule.
    """

    ERROR_CODE = "RuleNotFound"
    OPERATION_NAME = "DescribeRules"

    def __init__(self, rule_arn: str, error: Optional[ClientError] = None):
        super().__init__(f"Listener rule {rule_arn} doesn't exist.", error)
        self.rule_arn = rule_arn

    def __reduce__(self) -> Tuple[Callable[..., IHELBListenerRuleNotFound], tuple]:
        """Pickle as this class, not as the plain ``ClientError`` that ``ClientError.__reduce__`` gives."""
        return self.__class__, (self.rule_arn, self.original_error)


class IHECRException(IHAWSException):
    """ECR related InfraHouse exception"""


class IHECRRepositoryNotFound(IHECRException, _NotFoundClientError):
    """ECR doesn't know the repository.

    ``DescribeRepositories`` says so with ``RepositoryNotFoundException``; should it return an empty
    ``repositories`` list instead, that raises this too. It is that ``ClientError``: ``response["Error"]["Code"]``
    is ``RepositoryNotFoundException``, chained to ECR's error when there was one.

    :param repository_name: Name of the repository.
    :param error: The ``RepositoryNotFoundException`` error ECR returned, or ``None`` when it returned no repository.
    """

    ERROR_CODE = "RepositoryNotFoundException"
    OPERATION_NAME = "DescribeRepositories"

    def __init__(self, repository_name: str, error: Optional[ClientError] = None):
        super().__init__(f"ECR repository {repository_name} doesn't exist in this account and region.", error)
        self.repository_name = repository_name

    def __reduce__(self) -> Tuple[Callable[..., IHECRRepositoryNotFound], tuple]:
        """Pickle as this class, not as the plain ``ClientError`` that ``ClientError.__reduce__`` gives."""
        return self.__class__, (self.repository_name, self.original_error)


class IHECRImageNotFound(IHECRException):
    """The ECR repository has no image with the tag or digest.

    ``BatchGetImage`` has no not-found error: for a missing image it returns no image, with failure code
    ``ImageNotFound`` in ``failures``. So this is not a ``ClientError``. The message names the operation and the
    failure code.

    :param repository_name: Name of the repository.
    :param image_id: The image's ``imageIds`` element: ``{"imageTag": ...}`` or ``{"imageDigest": ...}``.
    :param failure_code: The ``failureCode`` ``BatchGetImage`` gave for the image, if it gave one.
    """

    OPERATION_NAME = "BatchGetImage"

    def __init__(self, repository_name: str, image_id: Dict[str, str], failure_code: Optional[str] = None):
        reference = ", ".join(f"{key} {value}" for key, value in image_id.items())
        self.message = f"ECR repository {repository_name} has no image with {reference}: " + (
            f"{self.OPERATION_NAME} returned no image: {failure_code}"
            if failure_code
            else f"{self.OPERATION_NAME} returned no image"
        )
        super().__init__(self.message)
        self.repository_name = repository_name
        self.image_id = dict(image_id)
        self.failure_code = failure_code

    def __reduce__(self) -> Tuple[Callable[..., IHECRImageNotFound], tuple]:
        """Pickle with the constructor's arguments, not the message."""
        return self.__class__, (self.repository_name, self.image_id, self.failure_code)


class IHCognitoException(IHAWSException):
    """Cognito user pools (``cognito-idp``) related InfraHouse exception"""


class IHCognitoUserPoolNotFound(IHCognitoException, _NotFoundClientError):
    """Cognito doesn't know the user pool.

    ``DescribeUserPool`` says so with ``ResourceNotFoundException``. This is that ``ClientError``, chained to it:
    ``response["Error"]["Code"]`` is ``ResourceNotFoundException`` and the operation name is kept, so callers that
    already handle that error keep working.

    :param user_pool_id: ID of the user pool, e.g. ``us-east-1_CWbduwxZL``.
    :param error: The ``ResourceNotFoundException`` error Cognito returned.
    """

    def __init__(self, user_pool_id: str, error: ClientError):
        super().__init__(f"Cognito user pool {user_pool_id} doesn't exist in this account and region.", error)
        self.user_pool_id = user_pool_id

    def __reduce__(self) -> Tuple[Callable[..., IHCognitoUserPoolNotFound], tuple]:
        """Pickle as this class, not as the plain ``ClientError`` that ``ClientError.__reduce__`` gives."""
        return self.__class__, (self.user_pool_id, self.original_error)


class IHCognitoUserPoolDeletionProtected(IHCognitoException):
    """The Cognito user pool can't be deleted: its deletion protection is active.

    ``DeleteUserPool`` fails with ``InvalidParameterException`` for such a pool. Deactivating the protection takes
    ``UpdateUserPool``, which resets every setting the request doesn't pass, so that is the caller's decision.

    :param user_pool_id: ID of the user pool.
    """

    def __init__(self, user_pool_id: str):
        self.message = (
            f"Cognito user pool {user_pool_id} has deletion protection active, so it can't be deleted. "
            "Deactivate it with UpdateUserPool (DeletionProtection=INACTIVE, passing every setting to keep: "
            "UpdateUserPool resets the ones it isn't given), then delete the pool."
        )
        super().__init__(self.message)
        self.user_pool_id = user_pool_id

    def __reduce__(self) -> Tuple[Callable[..., IHCognitoUserPoolDeletionProtected], tuple]:
        """Pickle with the user pool ID, which the constructor takes, not the message."""
        return self.__class__, (self.user_pool_id,)


class IHRDSException(IHAWSException):
    """RDS related InfraHouse exception"""


class IHRDSDBSubnetGroupInUse(IHRDSException, ClientError):
    """An RDS DB subnet group can't be deleted because a DB instance or cluster still uses it.

    Raised instead of the ``InvalidDBSubnetGroupStateFault`` ``ClientError`` that ``DeleteDBSubnetGroup`` returned,
    and chained to it. It still is that ``ClientError``: ``response["Error"]["Code"]`` is
    ``InvalidDBSubnetGroupStateFault`` and ``operation_name`` is the original one, so callers that catch
    ``ClientError`` or check the code keep working. ``response["Error"]["Message"]`` is :attr:`message`, which names
    the group. RDS releases the group once the instances and clusters in it are deleted, so deleting it again then
    may succeed.

    :param db_subnet_group_name: Name of the DB subnet group.
    :param error: The ``InvalidDBSubnetGroupStateFault`` error ``DeleteDBSubnetGroup`` returned.
    """

    def __init__(self, db_subnet_group_name: str, error: ClientError):
        message = (
            f"DB subnet group {db_subnet_group_name} is in use: a DB instance or cluster still uses it, "
            "so RDS can't delete it. Delete it again once the instances and clusters in it are deleted."
        )
        response = dict(error.response)
        response["Error"] = {**error.response.get("Error", {}), "Message": message}
        super().__init__(response, error.operation_name)
        self.message = message
        self.original_error = error
        self.db_subnet_group_name = db_subnet_group_name

    def __reduce__(self) -> Tuple[Callable[..., IHRDSDBSubnetGroupInUse], tuple]:
        """Pickle as this class, not as the plain ``ClientError`` that ``ClientError.__reduce__`` gives."""
        return self.__class__, (self.db_subnet_group_name, self.original_error)


class IHDynamoDBException(IHAWSException):
    """DynamoDB related InfraHouse exception"""


class IHItemNotFound(IHDynamoDBException):
    """Requested DynamoDB item doesn't exist"""


class IHS3Exception(IHAWSException):
    """S3 related InfraHouse exception"""


class IHS3LockLost(IHS3Exception):
    """The holder of an S3 lock lost it while it believed it had it.

    S3 refused a renewal, because the lock is another holder's now or is gone, or no write of the lock succeeded for
    a lease, so that another holder may have taken it over. When errors kept the lock from being renewed, the last of
    them is the cause (``__cause__``).
    """


class IHS3LockTimeout(IHS3Exception):
    """An S3 lock was another holder's for the whole timeout.

    Only a lock that somebody holds raises it. A missing permission, a missing bucket or an unreachable S3 raise
    botocore's own error instead.
    """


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
