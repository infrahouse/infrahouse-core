"""Tests for an Auto Scaling group that Auto Scaling doesn't list (issue #177).

``DescribeAutoScalingGroups`` returns an empty ``AutoScalingGroups`` list for a group name it doesn't know; it has no
not-found error.
"""

import pickle
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.asg import ASG
from infrahouse_core.aws.exceptions import (
    IHASGNotFound,
    IHAutoScalingException,
    IHAWSException,
)

ASG_NAME = "my-asg"
GONE = {"AutoScalingGroups": []}
FOUND = {
    "AutoScalingGroups": [
        {
            "AutoScalingGroupName": ASG_NAME,
            "Instances": [{"InstanceId": "i-0123456789abcdef0"}],
            "Tags": [{"Key": "Name", "Value": ASG_NAME, "PropagateAtLaunch": True}],
        }
    ]
}

GROUP_READERS = pytest.mark.parametrize("attribute", ["instances", "tags", "launch_tags"])


def _asg(*responses):
    """An ASG whose ``describe_auto_scaling_groups`` returns (or raises) ``responses`` in turn."""
    client = mock.MagicMock()
    client.describe_auto_scaling_groups.side_effect = list(responses)
    asg = ASG(ASG_NAME, region="us-east-1")
    asg._autoscaling_client_instance = client
    return asg, client


@GROUP_READERS
def test_group_readers_raise_not_found(attribute):
    """A group Auto Scaling doesn't list is named in the error; nothing raises IndexError."""
    asg, _ = _asg(GONE)
    with pytest.raises(IHASGNotFound) as exc_info:
        getattr(asg, attribute)
    assert exc_info.value.asg_name == ASG_NAME
    assert ASG_NAME in str(exc_info.value)
    assert "DescribeAutoScalingGroups" in str(exc_info.value)


@GROUP_READERS
def test_group_readers_read_a_listed_group(attribute):
    """A listed group is read as before."""
    asg, _ = _asg(FOUND)
    value = getattr(asg, attribute)
    if attribute == "instances":
        assert [instance.instance_id for instance in value] == ["i-0123456789abcdef0"]
    else:
        assert value == {"Name": ASG_NAME}


@GROUP_READERS
def test_group_readers_pass_other_errors_through(attribute):
    """An AWS error is not taken for a missing group: it reaches the caller unchanged."""
    error = ClientError({"Error": {"Code": "Throttling", "Message": "Rate exceeded"}}, "DescribeAutoScalingGroups")
    asg, _ = _asg(error)
    with pytest.raises(ClientError) as exc_info:
        getattr(asg, attribute)
    assert exc_info.value is error


def test_exists_is_false_for_a_group_auto_scaling_doesnt_list():
    """exists keeps checking the list itself."""
    asg, _ = _asg(GONE)
    assert asg.exists is False


def test_not_found_error_hierarchy():
    """An Auto Scaling error, not a ClientError: Auto Scaling has no not-found error for callers to handle."""
    error = IHASGNotFound(ASG_NAME)
    assert isinstance(error, IHAutoScalingException)
    assert isinstance(error, IHAWSException)
    assert not isinstance(error, ClientError)


def test_not_found_error_pickles():
    """The error pickles as itself, with the group name."""
    error = IHASGNotFound(ASG_NAME)
    copy = pickle.loads(pickle.dumps(error))
    assert isinstance(copy, IHASGNotFound)
    assert copy.asg_name == ASG_NAME
    assert str(copy) == str(error)
