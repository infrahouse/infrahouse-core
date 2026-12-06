"""Top level exceptions.

The exception hierarchy repeats the structure of the infrahouse_core package.
Each module in the package has its own exceptions.py module.
The module exceptions are inherited from the upper module exceptions.

"""


class IHCoreException(Exception):
    """Generic InfraHouse Core exception"""


class IHGitHubTokenScopeError(IHCoreException):
    """
    GitHub granted an installation token for other repositories or with other permissions than requested.

    The token was revoked, or the message says it was not. The message never holds the token.
    """
