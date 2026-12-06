"""
Tests for the deadlines of EC2Instance._send_command() (``send_timeout``) and _wait_for_command()
(``execution_timeout``), issue #189, on a fake clock.

The SSM client is a MagicMock. A call that takes time advances the clock; so does every sleep. The tests with a real
botocore client and a slow endpoint are in test_execute_command_slow_endpoint.py.
"""

from typing import Tuple
from unittest.mock import MagicMock

import pytest

from infrahouse_core.aws.ec2_instance import EC2Instance

MODULE = "infrahouse_core.aws.ec2_instance"
INSTANCE_ID = "i-0123456789abcdef0"
COMMAND_ID = "11111111-2222-3333-4444-555555555555"


def _invocation(status: str, response_code: int = -1, stdout: str = "", stderr: str = "") -> dict:
    """A GetCommandInvocation response."""
    return {
        "CommandId": COMMAND_ID,
        "InstanceId": INSTANCE_ID,
        "Status": status,
        "ResponseCode": response_code,
        "StandardOutputContent": stdout,
        "StandardErrorContent": stderr,
    }


@pytest.fixture(name="setup")
def fixture_setup(fake_clock) -> Tuple[EC2Instance, object]:
    """An instance with a mock SSM client, a mock EC2 client that says ``pending``, and the fake clock."""
    clock = fake_clock(MODULE)
    instance = EC2Instance(instance_id=INSTANCE_ID, region="us-east-1")
    instance._ssm_client = MagicMock()
    instance._ec2_client = MagicMock()
    instance._ec2_client.describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "pending"}}]}]
    }
    return instance, clock


# -- _wait_for_command (execution_timeout) ------------------------------------


def test_wait_for_command_raises_at_the_deadline(setup):
    """A command that stays InProgress ends in TimeoutError at the deadline, naming the command and the instance."""
    instance, clock = setup
    start = clock.now
    instance._ssm_client.get_command_invocation.return_value = _invocation("InProgress")

    with pytest.raises(TimeoutError) as exc_info:
        instance._wait_for_command(COMMAND_ID, execution_timeout=60)

    assert clock.now == start + 60
    message = str(exc_info.value)
    assert COMMAND_ID in message
    assert INSTANCE_ID in message
    assert "60 seconds" in message
    assert "InProgress" in message


def test_wait_for_command_never_sleeps_past_the_deadline(setup):
    """The backoff goes 1, 2, 4, 8, 16, then 30 seconds, but the last sleep is cut to the 29 seconds left."""
    instance, clock = setup
    instance._ssm_client.get_command_invocation.return_value = _invocation("InProgress")

    with pytest.raises(TimeoutError):
        instance._wait_for_command(COMMAND_ID, execution_timeout=60)

    assert clock.sleeps == [1, 2, 4, 8, 16, 29]


def test_wait_for_command_counts_the_time_calls_take(setup):
    """Each call takes 0.5 seconds: the second sleep is cut to the 1 second left after it."""
    instance, clock = setup

    def _slow_call(**_):
        clock.advance(0.5)
        return _invocation("InProgress")

    instance._ssm_client.get_command_invocation.side_effect = _slow_call

    with pytest.raises(TimeoutError):
        instance._wait_for_command(COMMAND_ID, execution_timeout=3)

    # 0.5 (call) + 1 (sleep) + 0.5 (call) + 1.0 (sleep, cut from 2) + 0.5 (last call, at the deadline).
    assert clock.sleeps == [1, 1.0]
    assert instance._ssm_client.get_command_invocation.call_count == 3


@pytest.mark.parametrize("answer", ["InProgress", "InvocationDoesNotExist"])
def test_wait_for_command_call_uses_up_the_time(setup, aws_error, answer):
    """A call that returns after the deadline with no result ends in TimeoutError, without another sleep or call."""
    instance, clock = setup

    def _slow_call(**_):
        clock.advance(60)
        if answer == "InvocationDoesNotExist":
            raise aws_error("ssm", "InvocationDoesNotExist")
        return _invocation(answer)

    instance._ssm_client.get_command_invocation.side_effect = _slow_call

    with pytest.raises(TimeoutError, match=answer):
        instance._wait_for_command(COMMAND_ID, execution_timeout=60)

    assert not clock.sleeps
    assert instance._ssm_client.get_command_invocation.call_count == 1


def test_wait_for_command_invocation_does_not_exist_until_the_deadline(setup, aws_error):
    """The InvocationDoesNotExist path checks the deadline too: its 0.1-second retries stop at it."""
    instance, clock = setup
    start = clock.now
    instance._ssm_client.get_command_invocation.side_effect = aws_error("ssm", "InvocationDoesNotExist")

    with pytest.raises(TimeoutError, match="InvocationDoesNotExist"):
        instance._wait_for_command(COMMAND_ID, execution_timeout=1)

    assert clock.now == pytest.approx(start + 1)
    assert clock.now <= start + 1
    assert max(clock.sleeps) == pytest.approx(0.1)


@pytest.mark.parametrize(
    "status, response_code, stdout, stderr",
    [("Success", 0, "done\n", ""), ("Failed", 2, "", "no such file\n")],
)
def test_wait_for_command_returns_a_result_read_after_the_deadline(
    setup, status, response_code, stdout, stderr
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """A finished command read after the deadline is returned, not turned into a timeout."""
    instance, clock = setup

    def _slow_call(**_):
        clock.advance(61)
        return _invocation(status, response_code, stdout, stderr)

    instance._ssm_client.get_command_invocation.side_effect = _slow_call

    assert instance._wait_for_command(COMMAND_ID, execution_timeout=60) == (response_code, stdout, stderr)


# -- _send_command (send_timeout) ---------------------------------------------


def test_send_command_raises_at_the_deadline(setup, aws_error):
    """An instance that stays not ready ends in TimeoutError at the deadline, chained to SSM's error."""
    instance, clock = setup
    start = clock.now
    instance._ssm_client.send_command.side_effect = aws_error("ssm", "InvalidInstanceId")

    with pytest.raises(TimeoutError) as exc_info:
        instance._send_command("echo hello", send_timeout=600)

    assert clock.now == start + 600
    message = str(exc_info.value)
    assert INSTANCE_ID in message
    assert "600 seconds" in message
    assert "InvalidInstanceId" in message
    assert exc_info.value.__cause__.response["Error"]["Code"] == "InvalidInstanceId"


def test_send_command_never_sleeps_past_the_deadline(setup, aws_error):
    """The backoff goes 3, 6, 12, 24, then 30 seconds, but the last sleep is cut to the 15 seconds left."""
    instance, clock = setup
    instance._ssm_client.send_command.side_effect = aws_error("ssm", "InvalidInstanceId")

    with pytest.raises(TimeoutError):
        instance._send_command("echo hello", send_timeout=600)

    assert clock.sleeps == [3, 6, 12, 24] + [30] * 18 + [15]


def test_send_command_call_uses_up_the_time(setup, aws_error):
    """A SendCommand that answers InvalidInstanceId after the deadline ends in TimeoutError, without a sleep."""
    instance, clock = setup

    def _slow_call(**_):
        clock.advance(600)
        raise aws_error("ssm", "InvalidInstanceId")

    instance._ssm_client.send_command.side_effect = _slow_call

    with pytest.raises(TimeoutError, match="InvalidInstanceId"):
        instance._send_command("echo hello", send_timeout=600)

    assert not clock.sleeps
    assert instance._ssm_client.send_command.call_count == 1


def test_send_command_returns_a_command_id_read_after_the_deadline(setup):
    """A SendCommand that returns a command ID after the deadline wins: the command was sent."""
    instance, clock = setup

    def _slow_call(**_):
        clock.advance(601)
        return {"Command": {"CommandId": COMMAND_ID}}

    instance._ssm_client.send_command.side_effect = _slow_call

    assert instance._send_command("echo hello", send_timeout=600) == COMMAND_ID


def test_send_command_reports_a_terminated_instance_at_the_deadline(setup, aws_error):
    """
    The instance's state is read before the deadline check, so a terminated instance is reported as such,
    not as a timeout, even when the time is up.
    """
    instance, clock = setup
    instance._ec2_client.describe_instances.return_value = {
        "Reservations": [{"Instances": [{"State": {"Name": "terminated"}}]}]
    }

    def _slow_call(**_):
        clock.advance(600)
        raise aws_error("ssm", "InvalidInstanceId")

    instance._ssm_client.send_command.side_effect = _slow_call

    with pytest.raises(RuntimeError, match="terminated"):
        instance._send_command("echo hello", send_timeout=600)
