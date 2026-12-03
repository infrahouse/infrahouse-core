"""
Tests for ``ASG.complete_lifecycle_action()`` and ``ASG.record_lifecycle_action_heartbeat()``: the parameters each
sends to Auto Scaling, with and without ``lifecycle_action_token`` (issue #185).

The Auto Scaling client and ``ASGInstance`` are mocks: nothing here talks to AWS or to instance metadata.
"""

from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.asg import ASG

ASG_NAME = "my-asg"
HOOK = "registration"
INSTANCE_ID = "i-0a1b2c3d4e5f60718"
LOCAL_INSTANCE_ID = "i-0f0e0d0c0b0a09080"
# The token of the sample request in the CompleteLifecycleAction API reference.
TOKEN = "bcd2f1b8-9a78-44d3-8a7a-4dd07EXAMPLE"
# What Auto Scaling answered to a heartbeat and to CompleteLifecycleAction with the token of an action that was over,
# in the live check of issue #185 (2026-12-03, us-west-2).
REFUSAL = {
    "Error": {"Code": "ValidationError", "Message": f"No active Lifecycle Action found with token {TOKEN}"},
    "ResponseMetadata": {"HTTPStatusCode": 400},
}


@pytest.fixture
def client():
    """The ASG's Auto Scaling client."""
    autoscaling = mock.MagicMock()
    with mock.patch.object(ASG, "_autoscaling_client", new_callable=mock.PropertyMock, return_value=autoscaling):
        yield autoscaling


@pytest.fixture
def local_instance():
    """``ASGInstance`` as asg.py sees it: called with no arguments, it is the local instance."""
    with mock.patch("infrahouse_core.aws.asg.ASGInstance") as asg_instance:
        asg_instance.return_value.instance_id = LOCAL_INSTANCE_ID
        yield asg_instance


# ---------------------------------------------------------------------------
# Without a token: the parameters main sends
# ---------------------------------------------------------------------------


def test_complete_without_token_with_instance_id(client, local_instance):
    """No token: InstanceId from instance_id, as on main, and no LifecycleActionToken."""
    ASG(ASG_NAME).complete_lifecycle_action(hook_name=HOOK, result="ABANDON", instance_id=INSTANCE_ID)

    client.complete_lifecycle_action.assert_called_once_with(
        LifecycleHookName=HOOK,
        AutoScalingGroupName=ASG_NAME,
        LifecycleActionResult="ABANDON",
        InstanceId=INSTANCE_ID,
    )
    local_instance.assert_not_called()


def test_complete_without_token_local_instance(client, local_instance):
    """No token, no instance_id: InstanceId of the local instance, from ASGInstance(), as on main."""
    ASG(ASG_NAME).complete_lifecycle_action(hook_name=HOOK)

    client.complete_lifecycle_action.assert_called_once_with(
        LifecycleHookName=HOOK,
        AutoScalingGroupName=ASG_NAME,
        LifecycleActionResult="CONTINUE",
        InstanceId=LOCAL_INSTANCE_ID,
    )
    local_instance.assert_called_once_with()


def test_complete_defaults_and_positional_arguments(client, local_instance):
    """The defaults and the positional order of hook_name, result and instance_id are main's."""
    asg = ASG(ASG_NAME)
    asg.complete_lifecycle_action()
    asg.complete_lifecycle_action(HOOK, "ABANDON", INSTANCE_ID)

    assert client.complete_lifecycle_action.call_args_list == [
        mock.call(
            LifecycleHookName="terminating",
            AutoScalingGroupName=ASG_NAME,
            LifecycleActionResult="CONTINUE",
            InstanceId=LOCAL_INSTANCE_ID,
        ),
        mock.call(
            LifecycleHookName=HOOK,
            AutoScalingGroupName=ASG_NAME,
            LifecycleActionResult="ABANDON",
            InstanceId=INSTANCE_ID,
        ),
    ]


def test_heartbeat_without_token_with_instance_id(client, local_instance):
    """No token: InstanceId from instance_id, as on main, and no LifecycleActionToken."""
    ASG(ASG_NAME).record_lifecycle_action_heartbeat(hook_name=HOOK, instance_id=INSTANCE_ID)

    client.record_lifecycle_action_heartbeat.assert_called_once_with(
        LifecycleHookName=HOOK,
        AutoScalingGroupName=ASG_NAME,
        InstanceId=INSTANCE_ID,
    )
    local_instance.assert_not_called()


def test_heartbeat_without_token_local_instance(client, local_instance):
    """No token, no instance_id: InstanceId of the local instance, from ASGInstance(), as on main."""
    ASG(ASG_NAME).record_lifecycle_action_heartbeat(hook_name=HOOK)

    client.record_lifecycle_action_heartbeat.assert_called_once_with(
        LifecycleHookName=HOOK,
        AutoScalingGroupName=ASG_NAME,
        InstanceId=LOCAL_INSTANCE_ID,
    )
    local_instance.assert_called_once_with()


def test_heartbeat_defaults_and_positional_arguments(client, local_instance):
    """The defaults and the positional order of hook_name and instance_id are main's."""
    asg = ASG(ASG_NAME)
    asg.record_lifecycle_action_heartbeat()
    asg.record_lifecycle_action_heartbeat(HOOK, INSTANCE_ID)

    assert client.record_lifecycle_action_heartbeat.call_args_list == [
        mock.call(LifecycleHookName="terminating", AutoScalingGroupName=ASG_NAME, InstanceId=LOCAL_INSTANCE_ID),
        mock.call(LifecycleHookName=HOOK, AutoScalingGroupName=ASG_NAME, InstanceId=INSTANCE_ID),
    ]


# ---------------------------------------------------------------------------
# With a token
# ---------------------------------------------------------------------------


def test_complete_with_token_without_instance_id(client, local_instance):
    """Token, no instance_id: the token alone, and the local instance isn't looked up (a Lambda has none)."""
    ASG(ASG_NAME).complete_lifecycle_action(hook_name=HOOK, result="CONTINUE", lifecycle_action_token=TOKEN)

    client.complete_lifecycle_action.assert_called_once_with(
        LifecycleHookName=HOOK,
        AutoScalingGroupName=ASG_NAME,
        LifecycleActionResult="CONTINUE",
        LifecycleActionToken=TOKEN,
    )
    local_instance.assert_not_called()


def test_heartbeat_with_token_without_instance_id(client, local_instance):
    """Token, no instance_id: the token alone, and the local instance isn't looked up (a Lambda has none)."""
    ASG(ASG_NAME).record_lifecycle_action_heartbeat(hook_name=HOOK, lifecycle_action_token=TOKEN)

    client.record_lifecycle_action_heartbeat.assert_called_once_with(
        LifecycleHookName=HOOK,
        AutoScalingGroupName=ASG_NAME,
        LifecycleActionToken=TOKEN,
    )
    local_instance.assert_not_called()


def test_complete_with_token_and_instance_id(client, local_instance):
    """Token and instance_id: both are sent. The live check of issue #185 showed Auto Scaling accepts both, and
    still refuses a stale token with them."""
    ASG(ASG_NAME).complete_lifecycle_action(
        hook_name=HOOK, result="ABANDON", instance_id=INSTANCE_ID, lifecycle_action_token=TOKEN
    )

    client.complete_lifecycle_action.assert_called_once_with(
        LifecycleHookName=HOOK,
        AutoScalingGroupName=ASG_NAME,
        LifecycleActionResult="ABANDON",
        LifecycleActionToken=TOKEN,
        InstanceId=INSTANCE_ID,
    )
    local_instance.assert_not_called()


def test_heartbeat_with_token_and_instance_id(client, local_instance):
    """Token and instance_id: both are sent. The live check of issue #185 showed Auto Scaling accepts both, and
    still refuses a stale token with them."""
    ASG(ASG_NAME).record_lifecycle_action_heartbeat(
        hook_name=HOOK, instance_id=INSTANCE_ID, lifecycle_action_token=TOKEN
    )

    client.record_lifecycle_action_heartbeat.assert_called_once_with(
        LifecycleHookName=HOOK,
        AutoScalingGroupName=ASG_NAME,
        LifecycleActionToken=TOKEN,
        InstanceId=INSTANCE_ID,
    )
    local_instance.assert_not_called()


def test_complete_refused_token_raises_client_error(client, local_instance):
    """Auto Scaling's refusal of a token is raised as it is: the same ClientError, no named error."""
    refusal = ClientError(REFUSAL, "CompleteLifecycleAction")
    client.complete_lifecycle_action.side_effect = refusal

    with pytest.raises(ClientError) as exc_info:
        ASG(ASG_NAME).complete_lifecycle_action(
            hook_name=HOOK, result="ABANDON", instance_id=INSTANCE_ID, lifecycle_action_token=TOKEN
        )
    assert exc_info.value is refusal


def test_heartbeat_refused_token_raises_client_error(client, local_instance):
    """Auto Scaling's refusal of a token is raised as it is: the same ClientError, no named error."""
    refusal = ClientError(REFUSAL, "RecordLifecycleActionHeartbeat")
    client.record_lifecycle_action_heartbeat.side_effect = refusal

    with pytest.raises(ClientError) as exc_info:
        ASG(ASG_NAME).record_lifecycle_action_heartbeat(
            hook_name=HOOK, instance_id=INSTANCE_ID, lifecycle_action_token=TOKEN
        )
    assert exc_info.value is refusal


# ---------------------------------------------------------------------------
# Keyword only
# ---------------------------------------------------------------------------


def test_complete_token_is_keyword_only(client, local_instance):
    """lifecycle_action_token can't be passed positionally."""
    with pytest.raises(TypeError):
        ASG(ASG_NAME).complete_lifecycle_action(
            HOOK, "CONTINUE", INSTANCE_ID, TOKEN
        )  # pylint: disable=too-many-function-args
    client.complete_lifecycle_action.assert_not_called()


def test_heartbeat_token_is_keyword_only(client, local_instance):
    """lifecycle_action_token can't be passed positionally."""
    with pytest.raises(TypeError):
        ASG(ASG_NAME).record_lifecycle_action_heartbeat(
            HOOK, INSTANCE_ID, TOKEN
        )  # pylint: disable=too-many-function-args
    client.record_lifecycle_action_heartbeat.assert_not_called()
