"""Tests for RDSDBSubnetGroup: exists, an idempotent delete() and the in-use error (issue #180)."""

import pickle
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws import RDSDBSubnetGroup as ExportedRDSDBSubnetGroup
from infrahouse_core.aws.exceptions import (
    IHAWSException,
    IHRDSDBSubnetGroupInUse,
    IHRDSException,
)
from infrahouse_core.aws.rds_db_subnet_group import RDSDBSubnetGroup

GROUP_NAME = "pytest-postgres-9e2b3f3b44ea7a1c9ae0887939"
THROTTLED = ClientError({"Error": {"Code": "Throttling", "Message": "Rate exceeded"}}, "test_operation")


def _subnet_group(client: mock.MagicMock) -> RDSDBSubnetGroup:
    group = RDSDBSubnetGroup(GROUP_NAME, region="us-east-1")
    group._client_instance = client
    return group


# -- constructor -----------------------------------------------------------------------------


def test_exported_from_aws_package():
    """The class is importable from ``infrahouse_core.aws``."""
    assert ExportedRDSDBSubnetGroup is RDSDBSubnetGroup


def test_db_subnet_group_name():
    assert RDSDBSubnetGroup(GROUP_NAME).db_subnet_group_name == GROUP_NAME


def test_client_is_rds():
    with mock.patch("infrahouse_core.aws.base.get_client") as get_client:
        _ = RDSDBSubnetGroup(GROUP_NAME, region="us-west-2", role_arn="arn:aws:iam::000000000000:role/test")._client
    get_client.assert_called_once_with("rds", region="us-west-2", role_arn="arn:aws:iam::000000000000:role/test")


def test_client_from_session():
    session = mock.MagicMock()
    _ = RDSDBSubnetGroup(GROUP_NAME, region="us-west-2", session=session)._client
    session.client.assert_called_once_with("rds", region_name="us-west-2")


# -- exists ----------------------------------------------------------------------------------


def test_exists_true():
    client = mock.MagicMock()
    client.describe_db_subnet_groups.return_value = {"DBSubnetGroups": [{"DBSubnetGroupName": GROUP_NAME}]}
    assert _subnet_group(client).exists is True
    client.describe_db_subnet_groups.assert_called_once_with(DBSubnetGroupName=GROUP_NAME)


def test_exists_false_for_not_found(aws_error):
    client = mock.MagicMock()
    client.describe_db_subnet_groups.side_effect = aws_error("rds", "DBSubnetGroupNotFoundFault")
    assert _subnet_group(client).exists is False


def test_exists_false_for_empty_list():
    """Should RDS return no group instead of the not-found error, the group doesn't exist either."""
    client = mock.MagicMock()
    client.describe_db_subnet_groups.return_value = {"DBSubnetGroups": []}
    assert _subnet_group(client).exists is False


def test_exists_passes_other_errors_through():
    client = mock.MagicMock()
    client.describe_db_subnet_groups.side_effect = THROTTLED
    with pytest.raises(ClientError) as exc_info:
        _ = _subnet_group(client).exists
    assert exc_info.value is THROTTLED


# -- delete() --------------------------------------------------------------------------------


def test_delete():
    client = mock.MagicMock()
    _subnet_group(client).delete()
    client.delete_db_subnet_group.assert_called_once_with(DBSubnetGroupName=GROUP_NAME)


def test_delete_missing_group_is_a_no_op(aws_error):
    """Idempotent: a group that doesn't exist counts as deleted."""
    client = mock.MagicMock()
    client.delete_db_subnet_group.side_effect = aws_error("rds", "DBSubnetGroupNotFoundFault")
    _subnet_group(client).delete()
    client.delete_db_subnet_group.assert_called_once_with(DBSubnetGroupName=GROUP_NAME)


def test_delete_twice(aws_error):
    """The second delete() of a deleted group does nothing."""
    client = mock.MagicMock()
    client.delete_db_subnet_group.side_effect = [{}, aws_error("rds", "DBSubnetGroupNotFoundFault")]
    group = _subnet_group(client)
    group.delete()
    group.delete()
    assert client.delete_db_subnet_group.call_count == 2


def test_delete_in_use_raises_named_error(aws_error):
    """A group a DB instance or cluster still uses: RDS's error, raised as the named one, so the caller can retry."""
    original = aws_error("rds", "InvalidDBSubnetGroupStateFault")
    client = mock.MagicMock()
    client.delete_db_subnet_group.side_effect = original
    with pytest.raises(IHRDSDBSubnetGroupInUse) as exc_info:
        _subnet_group(client).delete()
    error = exc_info.value
    assert isinstance(error, ClientError)
    assert isinstance(error, IHRDSException)
    assert isinstance(error, IHAWSException)
    assert error.__cause__ is original
    assert error.original_error is original
    assert error.db_subnet_group_name == GROUP_NAME
    assert error.response["Error"]["Code"] == original.response["Error"]["Code"] == "InvalidDBSubnetGroupStateFault"
    assert error.operation_name == original.operation_name
    assert error.response["Error"]["Message"] == error.message
    assert GROUP_NAME in str(error)
    assert "in use" in str(error)


def test_delete_in_use_is_caught_as_the_client_error(aws_error):
    """Callers that handle RDS's ClientError by its code keep working."""
    client = mock.MagicMock()
    client.delete_db_subnet_group.side_effect = aws_error("rds", "InvalidDBSubnetGroupStateFault")
    with pytest.raises(ClientError) as exc_info:
        _subnet_group(client).delete()
    assert exc_info.value.response["Error"]["Code"] == "InvalidDBSubnetGroupStateFault"


def test_delete_other_error_passes_through(aws_error):
    original = aws_error("rds", "InvalidDBSubnetStateFault")
    client = mock.MagicMock()
    client.delete_db_subnet_group.side_effect = original
    with pytest.raises(ClientError) as exc_info:
        _subnet_group(client).delete()
    assert exc_info.value is original


def test_in_use_pickles(aws_error):
    original = aws_error("rds", "InvalidDBSubnetGroupStateFault")
    restored = pickle.loads(pickle.dumps(IHRDSDBSubnetGroupInUse(GROUP_NAME, original)))
    assert isinstance(restored, IHRDSDBSubnetGroupInUse)
    assert restored.db_subnet_group_name == GROUP_NAME
    assert restored.response["Error"]["Code"] == "InvalidDBSubnetGroupStateFault"
    assert GROUP_NAME in restored.response["Error"]["Message"]
