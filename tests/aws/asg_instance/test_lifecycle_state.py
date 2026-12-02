"""Tests for ASGInstance.lifecycle_state of an instance that Auto Scaling doesn't list (issue #177).

``DescribeAutoScalingInstances`` returns an empty ``AutoScalingInstances`` list for an instance that isn't in an
Auto Scaling group: detached, never in one, or terminated long enough ago that Auto Scaling no longer lists it.
"""

import pickle
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.asg_instance import ASGInstance
from infrahouse_core.aws.exceptions import (
    IHASGInstanceNotFound,
    IHAutoScalingException,
)

INSTANCE_ID = "i-0123456789abcdef0"
UNLISTED = {"AutoScalingInstances": []}


def _listed(state: str) -> dict:
    return {
        "AutoScalingInstances": [
            {"InstanceId": INSTANCE_ID, "AutoScalingGroupName": "my-asg", "LifecycleState": state},
        ]
    }


def _instance(*responses):
    """An ASGInstance whose ``describe_auto_scaling_instances`` returns (or raises) ``responses`` in turn."""
    client = mock.MagicMock()
    client.describe_auto_scaling_instances.side_effect = list(responses)
    instance = ASGInstance(instance_id=INSTANCE_ID, region="us-east-1")
    instance._autoscaling_client_instance = client
    return instance, client


def test_lifecycle_state_of_a_listed_instance():
    """A listed instance reports its state."""
    instance, client = _instance(_listed("InService"))
    assert instance.lifecycle_state == "InService"
    client.describe_auto_scaling_instances.assert_called_once_with(InstanceIds=[INSTANCE_ID])


def test_lifecycle_state_raises_not_found():
    """An instance Auto Scaling doesn't list is named in the error, never an IndexError or an invented state."""
    instance, _ = _instance(UNLISTED)
    with pytest.raises(IHASGInstanceNotFound) as exc_info:
        _ = instance.lifecycle_state
    assert exc_info.value.instance_id == INSTANCE_ID
    message = str(exc_info.value)
    assert INSTANCE_ID in message
    assert "Auto Scaling doesn't list" in message
    assert "DescribeAutoScalingInstances" in message


def test_lifecycle_state_passes_other_errors_through():
    """An AWS error is not taken for a missing instance: it reaches the caller unchanged."""
    error = ClientError({"Error": {"Code": "Throttling", "Message": "Rate exceeded"}}, "DescribeAutoScalingInstances")
    instance, _ = _instance(error)
    with pytest.raises(ClientError) as exc_info:
        _ = instance.lifecycle_state
    assert exc_info.value is error


def test_not_found_is_not_cached():
    """The error isn't cached: the next read asks Auto Scaling again and sees an instance listed since."""
    instance, client = _instance(UNLISTED, _listed("Pending:Wait"))
    with pytest.raises(IHASGInstanceNotFound):
        _ = instance.lifecycle_state
    assert instance.lifecycle_state == "Pending:Wait"
    assert client.describe_auto_scaling_instances.call_count == 2


def test_not_found_error_hierarchy():
    """An Auto Scaling error, not a ClientError: Auto Scaling has no not-found error for callers to handle."""
    error = IHASGInstanceNotFound(INSTANCE_ID)
    assert isinstance(error, IHAutoScalingException)
    assert not isinstance(error, ClientError)


def test_not_found_error_pickles():
    """The error pickles as itself, with the instance ID."""
    error = IHASGInstanceNotFound(INSTANCE_ID)
    copy = pickle.loads(pickle.dumps(error))
    assert isinstance(copy, IHASGInstanceNotFound)
    assert copy.instance_id == INSTANCE_ID
    assert str(copy) == str(error)
