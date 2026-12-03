"""Tests for VPCEndpoint.exists and VPCEndpoint.delete()."""

import pickle
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.exceptions import (
    IHAWSException,
    IHEC2Exception,
    IHVPCEndpointDeletionRefused,
)
from infrahouse_core.aws.vpc_endpoint import VPCEndpoint

VPCE_ID = "vpce-0123456789abcdef0"

# EC2 doesn't model its error codes in botocore, so the codes below can't come from the ``aws_error`` fixture.
# Live (infrahouse/infrahouse-core#183), for a missing endpoint ``DeleteVpcEndpoints`` listed
# ``InvalidVpcEndpoint.NotFound`` under ``Unsuccessful`` and ``DescribeVpcEndpoints`` raised
# ``InvalidVpcEndpointId.NotFound``. EC2's API reference gives both the same meaning, so both are tested everywhere.
NOT_FOUND_CODES = ["InvalidVpcEndpoint.NotFound", "InvalidVpcEndpointId.NotFound"]


def _make_client_error(code, message="test"):
    return ClientError({"Error": {"Code": code, "Message": message}}, "test_operation")


def _unsuccessful(code, message="test", resource_id=VPCE_ID):
    """A ``DeleteVpcEndpoints`` response that lists the endpoint under ``Unsuccessful``."""
    return {"Unsuccessful": [{"Error": {"Code": code, "Message": message}, "ResourceId": resource_id}]}


@pytest.fixture(name="client")
def _client():
    client = mock.MagicMock()
    with mock.patch.object(VPCEndpoint, "_client", new_callable=mock.PropertyMock, return_value=client):
        yield client


def test_vpc_endpoint_id():
    vpce = VPCEndpoint(VPCE_ID)
    assert vpce.vpc_endpoint_id == VPCE_ID


# --- exists ---


@pytest.mark.parametrize("state", ["available", "pendingAcceptance", "deleting", "Available"])
def test_exists_true(client, state):
    client.describe_vpc_endpoints.return_value = {"VpcEndpoints": [{"VpcEndpointId": VPCE_ID, "State": state}]}
    assert VPCEndpoint(VPCE_ID, region="us-east-1").exists is True
    client.describe_vpc_endpoints.assert_called_once_with(VpcEndpointIds=[VPCE_ID])


@pytest.mark.parametrize("code", NOT_FOUND_CODES)
def test_exists_false_not_found(client, code):
    client.describe_vpc_endpoints.side_effect = _make_client_error(code)
    assert VPCEndpoint(VPCE_ID, region="us-east-1").exists is False


# The API returns ``deleted``; botocore's model spells the enum ``Deleted``. Both mean the endpoint is gone.
@pytest.mark.parametrize("state", ["deleted", "Deleted"])
def test_exists_false_deleted(client, state):
    client.describe_vpc_endpoints.return_value = {"VpcEndpoints": [{"VpcEndpointId": VPCE_ID, "State": state}]}
    assert VPCEndpoint(VPCE_ID, region="us-east-1").exists is False


def test_exists_false_empty_list(client):
    client.describe_vpc_endpoints.return_value = {"VpcEndpoints": []}
    assert VPCEndpoint(VPCE_ID, region="us-east-1").exists is False


def test_exists_unexpected_error(client):
    original = _make_client_error("UnauthorizedOperation")
    client.describe_vpc_endpoints.side_effect = original
    with pytest.raises(ClientError) as exc_info:
        _ = VPCEndpoint(VPCE_ID, region="us-east-1").exists
    assert exc_info.value is original


# --- delete() ---


def test_delete(client):
    client.delete_vpc_endpoints.return_value = {"Unsuccessful": []}
    VPCEndpoint(VPCE_ID, region="us-east-1").delete()
    client.delete_vpc_endpoints.assert_called_once_with(VpcEndpointIds=[VPCE_ID])


def test_delete_no_unsuccessful_key(client):
    """A response without ``Unsuccessful`` means nothing failed."""
    client.delete_vpc_endpoints.return_value = {}
    VPCEndpoint(VPCE_ID, region="us-east-1").delete()
    client.delete_vpc_endpoints.assert_called_once_with(VpcEndpointIds=[VPCE_ID])


@pytest.mark.parametrize("code", NOT_FOUND_CODES)
def test_delete_unsuccessful_not_found_is_a_no_op(client, code):
    """An endpoint already gone: DeleteVpcEndpoints lists it as not found, which is a no-op (EC2's live answer)."""
    client.delete_vpc_endpoints.return_value = _unsuccessful(code, f"user does not own a resource {VPCE_ID}")
    VPCEndpoint(VPCE_ID, region="us-east-1").delete()  # Should not raise
    client.delete_vpc_endpoints.assert_called_once_with(VpcEndpointIds=[VPCE_ID])


def test_delete_twice(client):
    """The second delete() of a deleted endpoint does nothing."""
    client.delete_vpc_endpoints.side_effect = [{"Unsuccessful": []}, _unsuccessful("InvalidVpcEndpoint.NotFound")]
    endpoint = VPCEndpoint(VPCE_ID, region="us-east-1")
    endpoint.delete()
    endpoint.delete()
    assert client.delete_vpc_endpoints.call_count == 2


def test_delete_unsuccessful_refusal_raises_named_error(client):
    """Any other entry under ``Unsuccessful`` is a refusal: raised, naming the endpoint, the code and the message."""
    aws_message = "Gateway Load Balancer endpoint has routes in route tables"
    client.delete_vpc_endpoints.return_value = _unsuccessful("InvalidParameter", aws_message)
    with pytest.raises(IHVPCEndpointDeletionRefused) as exc_info:
        VPCEndpoint(VPCE_ID, region="us-east-1").delete()
    error = exc_info.value
    assert isinstance(error, ClientError)
    assert isinstance(error, IHEC2Exception)
    assert isinstance(error, IHAWSException)
    assert error.vpc_endpoint_id == VPCE_ID
    assert error.error_code == "InvalidParameter"
    assert error.error_message == aws_message
    assert error.response["Error"]["Code"] == "InvalidParameter"
    assert error.response["Error"]["Message"] == error.message
    assert error.operation_name == "DeleteVpcEndpoints"
    for part in (VPCE_ID, "InvalidParameter", aws_message):
        assert part in error.message
        assert part in str(error)


def test_delete_refusal_is_caught_as_a_client_error(client):
    """Callers that handle ClientError by its code keep working."""
    client.delete_vpc_endpoints.return_value = _unsuccessful("OperationNotPermitted")
    with pytest.raises(ClientError) as exc_info:
        VPCEndpoint(VPCE_ID, region="us-east-1").delete()
    assert exc_info.value.response["Error"]["Code"] == "OperationNotPermitted"


def test_delete_refusal_wins_over_not_found(client):
    """When the list holds a refusal and a not-found entry, the refusal is raised: nothing is reported deleted."""
    client.delete_vpc_endpoints.return_value = {
        "Unsuccessful": [
            {"Error": {"Code": "InvalidVpcEndpoint.NotFound", "Message": "gone"}, "ResourceId": VPCE_ID},
            {"Error": {"Code": "OperationNotPermitted", "Message": "managed"}, "ResourceId": VPCE_ID},
        ]
    }
    with pytest.raises(IHVPCEndpointDeletionRefused) as exc_info:
        VPCEndpoint(VPCE_ID, region="us-east-1").delete()
    assert exc_info.value.error_code == "OperationNotPermitted"


@pytest.mark.parametrize("code", NOT_FOUND_CODES)
def test_delete_raised_not_found_is_a_no_op(client, code):
    """Should EC2 raise a not-found error instead of listing it, delete() is a no-op too."""
    client.delete_vpc_endpoints.side_effect = _make_client_error(code)
    VPCEndpoint(VPCE_ID, region="us-east-1").delete()  # Should not raise


def test_delete_unexpected_error(client):
    original = _make_client_error("UnauthorizedOperation")
    client.delete_vpc_endpoints.side_effect = original
    with pytest.raises(ClientError) as exc_info:
        VPCEndpoint(VPCE_ID, region="us-east-1").delete()
    assert exc_info.value is original


def test_deletion_refused_pickles():
    restored = pickle.loads(pickle.dumps(IHVPCEndpointDeletionRefused(VPCE_ID, "OperationNotPermitted", "managed")))
    assert isinstance(restored, IHVPCEndpointDeletionRefused)
    assert restored.vpc_endpoint_id == VPCE_ID
    assert restored.error_code == "OperationNotPermitted"
    assert restored.error_message == "managed"
    assert restored.response["Error"]["Code"] == "OperationNotPermitted"
    assert VPCE_ID in restored.response["Error"]["Message"]
