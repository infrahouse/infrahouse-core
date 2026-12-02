"""Tests for an EC2 instance that EC2 doesn't know (issue #103).

EC2 answers ``DescribeInstances`` for an unknown instance in two ways: an ``InvalidInstanceID.NotFound`` error,
or, for an instance terminated long enough ago to be purged, a response with no reservation in it.
"""

import pickle
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.asg_instance import ASGInstance
from infrahouse_core.aws.ec2_instance import EC2Instance
from infrahouse_core.aws.exceptions import IHEC2InstanceNotFound

INSTANCE_ID = "i-01fe426f25a7337f4"

PURGED = {"Reservations": []}
EMPTY_RESERVATION = {"Reservations": [{"Instances": []}]}


def _not_found_error() -> ClientError:
    return ClientError(
        {
            "Error": {
                "Code": "InvalidInstanceID.NotFound",
                "Message": f"The instance ID '{INSTANCE_ID}' does not exist",
            }
        },
        "DescribeInstances",
    )


def _described(state: str) -> dict:
    return {
        "Reservations": [
            {
                "Instances": [
                    {
                        "InstanceId": INSTANCE_ID,
                        "State": {"Name": state},
                        "Tags": [{"Key": "Name", "Value": "test"}],
                        "PrivateDnsName": "ip-10-0-0-1.ec2.internal",
                        "PrivateIpAddress": "10.0.0.1",
                        "PublicIpAddress": "203.0.113.1",
                    }
                ]
            }
        ]
    }


def _instance(*responses, cls=EC2Instance):
    """An instance whose ``describe_instances`` returns (or raises) ``responses`` in turn."""
    client = mock.MagicMock()
    client.describe_instances.side_effect = list(responses)
    instance = cls(instance_id=INSTANCE_ID, region="us-east-1")
    instance._ec2_client = client
    return instance, client


UNKNOWN = pytest.mark.parametrize(
    "response",
    [PURGED, EMPTY_RESERVATION, _not_found_error()],
    ids=["no-reservations", "reservation-without-instances", "not-found-error"],
)

DESCRIPTION_READERS = pytest.mark.parametrize(
    "attribute", ["state", "tags", "private_dns_name", "private_ip", "public_ip", "hostname"]
)


# -- exists -------------------------------------------------------------------


@UNKNOWN
def test_exists_is_false_for_unknown_instance(response):
    """An instance EC2 doesn't know doesn't exist, whichever way EC2 says so."""
    instance, _ = _instance(response)
    assert instance.exists is False


def test_exists_is_false_for_terminated_instance():
    """A terminated instance EC2 still lists doesn't exist either."""
    instance, _ = _instance(_described("terminated"))
    assert instance.exists is False


def test_exists_is_true_for_live_instance():
    """A running instance exists."""
    instance, _ = _instance(_described("running"))
    assert instance.exists is True


def test_exists_reraises_other_errors():
    """An error other than not-found is not taken for a missing instance."""
    error = ClientError({"Error": {"Code": "UnauthorizedOperation", "Message": "no"}}, "DescribeInstances")
    instance, _ = _instance(error)
    with pytest.raises(ClientError) as exc_info:
        _ = instance.exists
    assert exc_info.value is error
    assert not isinstance(exc_info.value, IHEC2InstanceNotFound)


# -- properties that read the description ---------------------------------------


@UNKNOWN
@DESCRIPTION_READERS
def test_description_readers_raise_not_found(response, attribute):
    """Every property that reads the description names the problem; none raises IndexError."""
    instance, _ = _instance(response)
    with pytest.raises(IHEC2InstanceNotFound) as exc_info:
        getattr(instance, attribute)
    assert INSTANCE_ID in str(exc_info.value)
    assert "not known to EC2" in str(exc_info.value)
    assert exc_info.value.instance_id == INSTANCE_ID


@UNKNOWN
def test_not_found_is_the_ec2_not_found_client_error(response):
    """Callers that handle EC2's not-found ClientError handle a purged instance the same way."""
    instance, _ = _instance(response)
    with pytest.raises(ClientError) as exc_info:
        _ = instance.state
    assert exc_info.value.response["Error"]["Code"] == "InvalidInstanceID.NotFound"
    assert exc_info.value.operation_name == "DescribeInstances"


def test_not_found_without_reservation_has_no_original_error():
    """When EC2 returned no reservation, there's no AWS error to chain to."""
    instance, _ = _instance(PURGED)
    with pytest.raises(IHEC2InstanceNotFound) as exc_info:
        _ = instance.state
    assert exc_info.value.original_error is None
    assert exc_info.value.__cause__ is None


def test_not_found_error_is_chained_to_aws_error():
    """When EC2 returned InvalidInstanceID.NotFound, the named error is chained to it."""
    aws_error = _not_found_error()
    instance, _ = _instance(aws_error)
    with pytest.raises(IHEC2InstanceNotFound) as exc_info:
        _ = instance.state
    assert exc_info.value.original_error is aws_error
    assert exc_info.value.__cause__ is aws_error


def test_terminated_instance_still_reports_its_state():
    """A terminated instance EC2 still lists is described as usual."""
    instance, _ = _instance(_described("terminated"))
    assert instance.state == "terminated"
    assert instance.private_ip == "10.0.0.1"


def test_live_instance_is_described():
    """A running instance is described as usual."""
    instance, _ = _instance(_described("running"))
    assert instance.state == "running"
    assert instance.tags == {"Name": "test"}
    assert instance.hostname == "ip-10-0-0-1"
    assert instance.public_ip == "203.0.113.1"


# -- caching ----------------------------------------------------------------------


def test_not_found_is_not_cached():
    """A not-found answer isn't cached: the next read asks EC2 again and sees the instance once it's listed."""
    instance, client = _instance(PURGED, _described("running"))
    assert instance.exists is False
    assert instance.exists is True
    assert client.describe_instances.call_count == 2


def test_not_found_error_is_not_cached():
    """The same holds when EC2 answered with InvalidInstanceID.NotFound."""
    instance, client = _instance(_not_found_error(), _described("pending"))
    with pytest.raises(IHEC2InstanceNotFound):
        _ = instance.state
    assert instance.state == "pending"
    assert client.describe_instances.call_count == 2


def test_description_is_cached_within_ttl():
    """A description EC2 returned is still cached for the TTL."""
    instance, client = _instance(_described("running"))
    assert instance.state == "running"
    assert instance.private_ip == "10.0.0.1"
    client.describe_instances.assert_called_once_with(InstanceIds=[INSTANCE_ID])


# -- delete -----------------------------------------------------------------------


def test_delete_purged_instance_is_a_no_op():
    """delete() on a purged instance doesn't raise, per the AWSResource contract."""
    instance, client = _instance(PURGED)
    client.terminate_instances.side_effect = ClientError(
        {"Error": {"Code": "InvalidInstanceID.NotFound", "Message": "gone"}}, "TerminateInstances"
    )
    instance.delete()
    client.terminate_instances.assert_called_once_with(InstanceIds=[INSTANCE_ID])
    client.describe_instances.assert_not_called()


# -- the exception ----------------------------------------------------------------


@pytest.mark.parametrize("original_error", [None, _not_found_error()], ids=["no-reservations", "not-found-error"])
def test_not_found_error_pickles(original_error):
    """The error pickles as itself, not as a plain ClientError."""
    error = IHEC2InstanceNotFound(INSTANCE_ID, original_error)
    copy = pickle.loads(pickle.dumps(error))
    assert isinstance(copy, IHEC2InstanceNotFound)
    assert copy.instance_id == INSTANCE_ID
    assert copy.response == error.response
    assert copy.operation_name == error.operation_name
    assert str(copy) == str(error)
    assert (copy.original_error is None) == (original_error is None)


# -- ASGInstance inherits the behaviour ---------------------------------------------


def test_asg_instance_purged():
    """An ASG instance that EC2 purged doesn't exist, and its tags name the problem."""
    instance, _ = _instance(PURGED, PURGED, cls=ASGInstance)
    assert instance.exists is False
    with pytest.raises(IHEC2InstanceNotFound):
        _ = instance.asg_name
