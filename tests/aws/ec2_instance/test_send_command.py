import logging
import sys
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.ec2_instance import EC2Instance
from infrahouse_core.aws.exceptions import IHEC2InstanceNotFound
from infrahouse_core.logging import setup_logging

LOG = logging.getLogger()
setup_logging(LOG, debug=True)

# Skip these tests on Windows - timeout module uses SIGALRM which doesn't exist on Windows
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="timeout module uses SIGALRM (POSIX-only)")


@pytest.fixture
def ec2_instance(monkeypatch):
    # Patch the sleep function in the module so tests run without delay.
    monkeypatch.setattr("infrahouse_core.aws.ec2_instance.sleep", lambda seconds: None)
    # Create an instance with dummy instance_id and region.
    instance = EC2Instance(instance_id="i-1234567890abcdef", region="us-east-1")
    # Override the ssm_client with a MagicMock to intercept calls.
    instance._ssm_client = MagicMock()
    # Mock ec2_client so state checks don't hit real AWS (default: pending).
    mock_ec2 = MagicMock()
    mock_ec2.describe_instances.return_value = {"Reservations": [{"Instances": [{"State": {"Name": "pending"}}]}]}
    instance._ec2_client = mock_ec2
    return instance


def test_send_command_immediate_success(ec2_instance):
    # Simulate an immediate successful response from send_command.
    valid_response = {"Command": {"CommandId": "cmd-123456"}}
    ec2_instance._ssm_client.send_command.return_value = valid_response

    command_id = ec2_instance._send_command("echo hello")

    assert command_id == "cmd-123456"
    ec2_instance._ssm_client.send_command.assert_called_once_with(
        InstanceIds=["i-1234567890abcdef"], DocumentName="AWS-RunShellScript", Parameters={"commands": ["echo hello"]}
    )


def test_send_command_retry_then_success(ec2_instance):
    # Prepare a ClientError to simulate "InvalidInstanceId" on the first attempt.
    error_response = {"Error": {"Code": "InvalidInstanceId", "Message": "Instance not ready"}}
    client_error = ClientError(error_response, "send_command")
    valid_response = {"Command": {"CommandId": "cmd-654321"}}

    # Set side_effect: first call raises an error, second call returns a valid response.
    ec2_instance._ssm_client.send_command.side_effect = [client_error, valid_response]

    command_id = ec2_instance._send_command("echo retry")

    assert command_id == "cmd-654321"
    assert ec2_instance._ssm_client.send_command.call_count == 2


def test_send_command_raises_on_terminated_instance(ec2_instance, monkeypatch):
    """_send_command raises RuntimeError immediately when instance is terminated (issue #111)."""
    error_response = {"Error": {"Code": "InvalidInstanceId", "Message": "Instance not ready"}}
    client_error = ClientError(error_response, "send_command")
    ec2_instance._ssm_client.send_command.side_effect = client_error

    # Mock the ec2_client so that describe_instances reports a terminated state.
    mock_ec2 = MagicMock()
    mock_ec2.describe_instances.return_value = {
        "Reservations": [
            {
                "Instances": [
                    {
                        "State": {"Name": "terminated"},
                    }
                ]
            }
        ]
    }
    ec2_instance._ec2_client = mock_ec2

    with pytest.raises(RuntimeError, match="terminated"):
        ec2_instance._send_command("echo hello")

    # Should only attempt send_command once before checking state and raising.
    assert ec2_instance._ssm_client.send_command.call_count == 1


def test_send_command_raises_on_shutting_down_instance(ec2_instance, monkeypatch):
    """_send_command raises RuntimeError immediately when instance is shutting-down (issue #111)."""
    error_response = {"Error": {"Code": "InvalidInstanceId", "Message": "Instance not ready"}}
    client_error = ClientError(error_response, "send_command")
    ec2_instance._ssm_client.send_command.side_effect = client_error

    mock_ec2 = MagicMock()
    mock_ec2.describe_instances.return_value = {
        "Reservations": [
            {
                "Instances": [
                    {
                        "State": {"Name": "shutting-down"},
                    }
                ]
            }
        ]
    }
    ec2_instance._ec2_client = mock_ec2

    with pytest.raises(RuntimeError, match="shutting-down"):
        ec2_instance._send_command("echo hello")

    assert ec2_instance._ssm_client.send_command.call_count == 1


def test_send_command_raises_not_found_on_purged_instance(ec2_instance):
    """_send_command names the problem when EC2 no longer lists the instance (issue #103), not IndexError."""
    error_response = {"Error": {"Code": "InvalidInstanceId", "Message": "Instance not ready"}}
    ec2_instance._ssm_client.send_command.side_effect = ClientError(error_response, "send_command")
    ec2_instance._ec2_client.describe_instances.return_value = {"Reservations": []}

    with pytest.raises(IHEC2InstanceNotFound, match="not known to EC2"):
        ec2_instance._send_command("echo hello")

    assert ec2_instance._ssm_client.send_command.call_count == 1
