"""Tests for CognitoUserPool: exists, its domains, deletion protection and an idempotent delete() (issue #179)."""

import pickle
from unittest import mock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from infrahouse_core.aws import CognitoUserPool as ExportedCognitoUserPool
from infrahouse_core.aws.cognito_user_pool import CognitoUserPool
from infrahouse_core.aws.exceptions import (
    IHAWSException,
    IHCognitoException,
    IHCognitoUserPoolDeletionProtected,
    IHCognitoUserPoolNotFound,
)

POOL_ID = "us-east-1_CWbduwxZL"
PREFIX_DOMAIN = "my-auth"
CUSTOM_DOMAIN = "auth.example.com"
THROTTLED = ClientError({"Error": {"Code": "TooManyRequestsException", "Message": "Rate exceeded"}}, "test_operation")


def _pool(**user_pool) -> dict:
    """A ``DescribeUserPool`` response for a pool with the given attributes."""
    return {"UserPool": {"Id": POOL_ID, "DeletionProtection": "INACTIVE", **user_pool}}


def _user_pool(client: mock.MagicMock) -> CognitoUserPool:
    pool = CognitoUserPool(POOL_ID)
    pool._client_instance = client
    return pool


def _client(*describe_responses) -> mock.MagicMock:
    """A client whose ``describe_user_pool`` returns (or raises) ``describe_responses`` in turn."""
    client = mock.MagicMock()
    client.describe_user_pool.side_effect = list(describe_responses)
    return client


# -- constructor -----------------------------------------------------------------------------


def test_exported_from_aws_package():
    """The class is importable from ``infrahouse_core.aws``."""
    assert ExportedCognitoUserPool is CognitoUserPool


def test_user_pool_id():
    assert CognitoUserPool(POOL_ID).user_pool_id == POOL_ID


@pytest.mark.parametrize(
    "user_pool_id, region, expected",
    [
        (POOL_ID, None, "us-east-1"),
        ("eu-west-2_AbCdEf123", None, "eu-west-2"),
        (POOL_ID, "us-west-2", "us-west-2"),
        ("no-region-here", None, None),
    ],
    ids=["from-id", "from-id-other-region", "explicit-region-wins", "id-without-region"],
)
def test_region(user_pool_id, region, expected):
    """Without ``region``, the client is made in the region the pool ID starts with."""
    with mock.patch("infrahouse_core.aws.base.get_client") as get_client:
        _ = CognitoUserPool(user_pool_id, region=region)._client
    get_client.assert_called_once_with("cognito-idp", region=expected, role_arn=None)


def test_region_with_session():
    """A session's client is made in the pool's region too."""
    session = mock.MagicMock()
    _ = CognitoUserPool(POOL_ID, session=session)._client
    session.client.assert_called_once_with("cognito-idp", region_name="us-east-1")


# -- exists ----------------------------------------------------------------------------------


def test_exists_true():
    client = _client(_pool())
    assert _user_pool(client).exists is True
    client.describe_user_pool.assert_called_once_with(UserPoolId=POOL_ID)


def test_exists_false_for_resource_not_found(aws_error):
    assert _user_pool(_client(aws_error("cognito-idp", "ResourceNotFoundException"))).exists is False


def test_exists_passes_other_errors_through():
    with pytest.raises(ClientError) as exc_info:
        _ = _user_pool(_client(THROTTLED)).exists
    assert exc_info.value is THROTTLED


# -- deletion_protection / domains -----------------------------------------------------------


@pytest.mark.parametrize("value, expected", [("ACTIVE", True), ("INACTIVE", False)])
def test_deletion_protection(value, expected):
    assert _user_pool(_client(_pool(DeletionProtection=value))).deletion_protection is expected


@pytest.mark.parametrize(
    "attributes, expected",
    [
        ({}, []),
        ({"Domain": PREFIX_DOMAIN}, [PREFIX_DOMAIN]),
        ({"CustomDomain": CUSTOM_DOMAIN}, [CUSTOM_DOMAIN]),
        ({"Domain": PREFIX_DOMAIN, "CustomDomain": CUSTOM_DOMAIN}, [PREFIX_DOMAIN, CUSTOM_DOMAIN]),
        ({"Domain": "", "CustomDomain": ""}, []),
    ],
    ids=["none", "prefix", "custom", "both", "empty-values"],
)
def test_domains(attributes, expected):
    assert _user_pool(_client(_pool(**attributes))).domains == expected


@pytest.mark.parametrize("prop", ["deletion_protection", "domains"])
def test_properties_raise_not_found(aws_error, prop):
    """A missing pool raises the named error: Cognito's own ClientError, chained to it, naming the pool."""
    original = aws_error("cognito-idp", "ResourceNotFoundException")
    with pytest.raises(IHCognitoUserPoolNotFound) as exc_info:
        getattr(_user_pool(_client(original)), prop)
    error = exc_info.value
    assert isinstance(error, ClientError)
    assert isinstance(error, IHCognitoException)
    assert error.__cause__ is original
    assert error.original_error is original
    assert error.user_pool_id == POOL_ID
    assert error.response["Error"]["Code"] == "ResourceNotFoundException"
    assert error.operation_name == original.operation_name
    assert POOL_ID in str(error)


def test_not_found_pickles(aws_error):
    original = aws_error("cognito-idp", "ResourceNotFoundException")
    restored = pickle.loads(pickle.dumps(IHCognitoUserPoolNotFound(POOL_ID, original)))
    assert isinstance(restored, IHCognitoUserPoolNotFound)
    assert restored.user_pool_id == POOL_ID
    assert restored.response["Error"]["Code"] == "ResourceNotFoundException"


# -- delete(): happy paths -------------------------------------------------------------------


def test_delete_pool_without_domain():
    client = _client(_pool())
    _user_pool(client).delete()
    client.delete_user_pool_domain.assert_not_called()
    client.delete_user_pool.assert_called_once_with(UserPoolId=POOL_ID)


def test_delete_deletes_domains_before_the_pool():
    """The prefix domain and the custom domain go first: DeleteUserPool fails while a domain exists."""
    client = _client(_pool(Domain=PREFIX_DOMAIN, CustomDomain=CUSTOM_DOMAIN))
    _user_pool(client).delete()
    assert [call for call in client.mock_calls if call[0].startswith("delete_")] == [
        mock.call.delete_user_pool_domain(Domain=PREFIX_DOMAIN, UserPoolId=POOL_ID),
        mock.call.delete_user_pool_domain(Domain=CUSTOM_DOMAIN, UserPoolId=POOL_ID),
        mock.call.delete_user_pool(UserPoolId=POOL_ID),
    ]


# -- delete(): idempotent --------------------------------------------------------------------


def test_delete_missing_pool_is_a_no_op(aws_error):
    client = _client(aws_error("cognito-idp", "ResourceNotFoundException"))
    _user_pool(client).delete()
    client.delete_user_pool_domain.assert_not_called()
    client.delete_user_pool.assert_not_called()


def test_delete_pool_gone_before_delete_user_pool(aws_error):
    """The pool goes away between the describe and the delete: done."""
    client = _client(_pool())
    client.delete_user_pool.side_effect = aws_error("cognito-idp", "ResourceNotFoundException")
    _user_pool(client).delete()


def test_delete_domain_gone_with_resource_not_found(aws_error):
    """A domain already gone (ResourceNotFoundException) doesn't stop the delete."""
    client = _client(_pool(Domain=PREFIX_DOMAIN))
    client.delete_user_pool_domain.side_effect = aws_error("cognito-idp", "ResourceNotFoundException")
    _user_pool(client).delete()
    client.delete_user_pool.assert_called_once_with(UserPoolId=POOL_ID)


def test_delete_domain_gone_with_invalid_parameter(aws_error):
    """An InvalidParameterException for a domain the pool no longer has: the domain is gone, the delete goes on."""
    client = _client(_pool(Domain=PREFIX_DOMAIN), _pool())
    client.delete_user_pool_domain.side_effect = aws_error("cognito-idp", "InvalidParameterException")
    _user_pool(client).delete()
    client.delete_user_pool.assert_called_once_with(UserPoolId=POOL_ID)


def test_delete_domain_invalid_parameter_and_pool_gone(aws_error):
    """The pool itself went away: its domain is gone, and so is the pool."""
    client = _client(_pool(Domain=PREFIX_DOMAIN), aws_error("cognito-idp", "ResourceNotFoundException"))
    client.delete_user_pool_domain.side_effect = aws_error("cognito-idp", "InvalidParameterException")
    client.delete_user_pool.side_effect = aws_error("cognito-idp", "ResourceNotFoundException")
    _user_pool(client).delete()


# -- delete(): unhappy paths -----------------------------------------------------------------


def test_delete_domain_invalid_parameter_while_the_pool_still_has_it(aws_error):
    """An InvalidParameterException for a domain the pool still has is a real failure: raised, pool kept."""
    original = aws_error("cognito-idp", "InvalidParameterException")
    client = _client(_pool(Domain=PREFIX_DOMAIN), _pool(Domain=PREFIX_DOMAIN))
    client.delete_user_pool_domain.side_effect = original
    with pytest.raises(ClientError) as exc_info:
        _user_pool(client).delete()
    assert exc_info.value is original
    client.delete_user_pool.assert_not_called()


def test_delete_domain_invalid_parameter_and_lookup_fails(aws_error):
    """When the pool can't be described to explain the error, the original error is raised, not the lookup's."""
    original = aws_error("cognito-idp", "InvalidParameterException")
    client = _client(_pool(Domain=PREFIX_DOMAIN), EndpointConnectionError(endpoint_url="https://cognito-idp"))
    client.delete_user_pool_domain.side_effect = original
    with pytest.raises(ClientError) as exc_info:
        _user_pool(client).delete()
    assert exc_info.value is original
    client.delete_user_pool.assert_not_called()


def test_delete_domain_other_error(aws_error):
    original = aws_error("cognito-idp", "ConcurrentModificationException")
    client = _client(_pool(CustomDomain=CUSTOM_DOMAIN))
    client.delete_user_pool_domain.side_effect = original
    with pytest.raises(ClientError) as exc_info:
        _user_pool(client).delete()
    assert exc_info.value is original
    client.delete_user_pool.assert_not_called()


def test_delete_pool_other_error(aws_error):
    original = aws_error("cognito-idp", "UserImportInProgressException")
    client = _client(_pool())
    client.delete_user_pool.side_effect = original
    with pytest.raises(ClientError) as exc_info:
        _user_pool(client).delete()
    assert exc_info.value is original


def test_delete_describe_error_passes_through():
    client = _client(THROTTLED)
    with pytest.raises(ClientError) as exc_info:
        _user_pool(client).delete()
    assert exc_info.value is THROTTLED
    client.delete_user_pool.assert_not_called()


# -- delete(): deletion protection -----------------------------------------------------------


def test_delete_protected_pool_raises_and_touches_nothing():
    """Deletion protection ACTIVE: a named error naming the pool; no domain deleted, no UpdateUserPool."""
    client = _client(_pool(DeletionProtection="ACTIVE", Domain=PREFIX_DOMAIN))
    with pytest.raises(IHCognitoUserPoolDeletionProtected) as exc_info:
        _user_pool(client).delete()
    error = exc_info.value
    assert isinstance(error, IHAWSException)
    assert not isinstance(error, ClientError)
    assert error.user_pool_id == POOL_ID
    assert POOL_ID in str(error)
    assert "deletion protection" in str(error)
    client.delete_user_pool_domain.assert_not_called()
    client.delete_user_pool.assert_not_called()
    client.update_user_pool.assert_not_called()


def test_delete_protection_activated_after_describe(aws_error):
    """DeleteUserPool's InvalidParameterException, and the pool is now protected: the named error, chained."""
    original = aws_error("cognito-idp", "InvalidParameterException")
    client = _client(_pool(), _pool(DeletionProtection="ACTIVE"))
    client.delete_user_pool.side_effect = original
    with pytest.raises(IHCognitoUserPoolDeletionProtected) as exc_info:
        _user_pool(client).delete()
    assert exc_info.value.__cause__ is original
    client.update_user_pool.assert_not_called()


def test_delete_invalid_parameter_not_protection(aws_error):
    """DeleteUserPool's InvalidParameterException for another reason is raised as it is."""
    original = aws_error("cognito-idp", "InvalidParameterException")
    client = _client(_pool(), _pool())
    client.delete_user_pool.side_effect = original
    with pytest.raises(ClientError) as exc_info:
        _user_pool(client).delete()
    assert exc_info.value is original


def test_delete_invalid_parameter_and_lookup_fails():
    """When the pool can't be described to explain DeleteUserPool's error, that error is raised."""
    original = ClientError({"Error": {"Code": "InvalidParameterException", "Message": "test"}}, "DeleteUserPool")
    client = _client(_pool(), THROTTLED)
    client.delete_user_pool.side_effect = original
    with pytest.raises(ClientError) as exc_info:
        _user_pool(client).delete()
    assert exc_info.value is original


def test_deletion_protected_pickles():
    restored = pickle.loads(pickle.dumps(IHCognitoUserPoolDeletionProtected(POOL_ID)))
    assert isinstance(restored, IHCognitoUserPoolDeletionProtected)
    assert restored.user_pool_id == POOL_ID
    assert str(restored) == str(IHCognitoUserPoolDeletionProtected(POOL_ID))
