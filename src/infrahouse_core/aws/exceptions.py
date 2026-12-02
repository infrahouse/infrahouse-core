"""Top level exceptions.

The exception hierarchy repeats the structure of the infrahouse_core package.
Each module in the package has its own exceptions.py module.
The module exceptions are inherited from the upper module exceptions.

"""

from infrahouse_core.exceptions import IHCoreException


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


class IHInstanceIdentityException(IHAWSException):
    """Instance identity document related InfraHouse exception"""


class IHInstanceIdentityInvalid(IHInstanceIdentityException):
    """The instance identity document or its signature failed verification"""


class IHUnknownRegion(IHInstanceIdentityException):
    """There is no AWS certificate for the region to verify an instance identity document with"""


class IHIdentityCertificateExpired(IHInstanceIdentityException):
    """The region's instance identity certificate isn't valid now: it expired, or isn't valid yet"""
