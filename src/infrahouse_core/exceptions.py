"""Top level exceptions.

The exception hierarchy repeats the structure of the infrahouse_core package.
Each module in the package has its own exceptions.py module.
The module exceptions are inherited from the upper module exceptions.

"""

from requests import HTTPError


class IHCoreException(Exception):
    """Generic InfraHouse Core exception"""


class IHGitHubException(IHCoreException):
    """Base class for GitHub-specific InfraHouse exceptions."""


class IHGitHubRunnerBusy(IHGitHubException, HTTPError):
    """
    GitHub refused a DELETE with 422 and a fresh lookup reported the runner busy.

    This is also a :class:`requests.HTTPError` with the DELETE response,
    chained to the original error. Callers can retry under their own deadline.
    """


class IHGitHubRunnerNotFound(IHGitHubException, HTTPError):
    """
    GitHub returned 404 for a runner ID.

    This is also a :class:`requests.HTTPError` with GitHub's original
    :attr:`response`, chained to the error from ``raise_for_status()``.
    """


class IHGitHubTokenScopeError(IHGitHubException):
    """
    GitHub granted an installation token for other repositories or with other permissions than requested.

    The token was revoked, or the message says it was not. The message never holds the token.
    """
