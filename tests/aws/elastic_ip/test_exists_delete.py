"""Tests for ElasticIP.exists and ElasticIP.delete()."""

from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.elastic_ip import ElasticIP

ALLOC_ID = "eipalloc-0123456789abcdef0"

# EC2 doesn't model its error codes in botocore, so the codes below can't come from the ``aws_error`` fixture.
# They are the codes EC2 returned live (infrahouse/infrahouse-core#183): ``InvalidAllocationID.NotFound`` from
# ``DescribeAddresses`` / ``ReleaseAddress`` for a released allocation ID; ``InvalidAddressID.NotFound`` is the
# code EC2's API reference gives for an address it can't find.
NOT_FOUND_CODES = ["InvalidAllocationID.NotFound", "InvalidAddressID.NotFound"]


def _make_client_error(code, message="test"):
    return ClientError({"Error": {"Code": code, "Message": message}}, "test_operation")


def test_allocation_id():
    eip = ElasticIP(ALLOC_ID)
    assert eip.allocation_id == ALLOC_ID


def test_exists_true():
    eip = ElasticIP(ALLOC_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.describe_addresses.return_value = {"Addresses": [{"AllocationId": ALLOC_ID}]}
    with mock.patch.object(ElasticIP, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        assert eip.exists is True
    mock_client.describe_addresses.assert_called_once_with(AllocationIds=[ALLOC_ID])


@pytest.mark.parametrize("code", NOT_FOUND_CODES)
def test_exists_false_not_found(code):
    """A released address: DescribeAddresses fails with a not-found code, so the address doesn't exist."""
    eip = ElasticIP(ALLOC_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.describe_addresses.side_effect = _make_client_error(code)
    with mock.patch.object(ElasticIP, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        assert eip.exists is False


def test_exists_false_empty_list():
    """No address in the response: the address doesn't exist."""
    eip = ElasticIP(ALLOC_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.describe_addresses.return_value = {"Addresses": []}
    with mock.patch.object(ElasticIP, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        assert eip.exists is False


def test_exists_unexpected_error():
    eip = ElasticIP(ALLOC_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    original = _make_client_error("UnauthorizedOperation")
    mock_client.describe_addresses.side_effect = original
    with mock.patch.object(ElasticIP, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(ClientError) as exc_info:
            _ = eip.exists
    assert exc_info.value is original


def test_delete():
    eip = ElasticIP(ALLOC_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    with mock.patch.object(ElasticIP, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        eip.delete()
    mock_client.release_address.assert_called_once_with(AllocationId=ALLOC_ID)


@pytest.mark.parametrize("code", NOT_FOUND_CODES)
def test_delete_not_found(code):
    """Releasing an address already released does nothing."""
    eip = ElasticIP(ALLOC_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.release_address.side_effect = _make_client_error(code)
    with mock.patch.object(ElasticIP, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        eip.delete()  # Should not raise
    mock_client.release_address.assert_called_once_with(AllocationId=ALLOC_ID)


def test_delete_twice():
    """The second delete() of a released address does nothing (EC2's live answer to the second release)."""
    eip = ElasticIP(ALLOC_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.release_address.side_effect = [{}, _make_client_error("InvalidAllocationID.NotFound")]
    with mock.patch.object(ElasticIP, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        eip.delete()
        eip.delete()
    assert mock_client.release_address.call_count == 2


def test_delete_unexpected_error():
    eip = ElasticIP(ALLOC_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.release_address.side_effect = _make_client_error("AuthFailure")
    with mock.patch.object(ElasticIP, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(ClientError) as exc_info:
            eip.delete()
        assert exc_info.value.response["Error"]["Code"] == "AuthFailure"
