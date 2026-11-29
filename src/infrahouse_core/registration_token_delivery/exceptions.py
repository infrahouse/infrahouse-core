"""Registration token delivery exceptions.

The exception hierarchy repeats the structure of the infrahouse_core package.
Each module in the package has its own exceptions.py module.
The module exceptions are inherited from the upper module exceptions.

"""

from infrahouse_core.exceptions import IHCoreException


class IHTokenDeliveryException(IHCoreException):
    """Registration token delivery related InfraHouse exception"""


class IHTokenDeliveryRejected(IHTokenDeliveryException):
    """The instance's reply or state failed a check: it must get no token"""


class IHAlreadyRegistered(IHTokenDeliveryException):
    """The instance has the registration marker: it registered already and takes no delivery"""


class IHTokenDeliveryFailed(IHTokenDeliveryException):
    """A delivery step failed: a command, the decryption, or the lock"""


class IHTokenDeliveryTimeout(IHTokenDeliveryException):
    """No registration token was delivered to the instance in time"""


class IHUnsafeDeliveryStorage(IHTokenDeliveryException):
    """The delivery directory isn't a ramfs, so the key could have been swapped to disk"""
