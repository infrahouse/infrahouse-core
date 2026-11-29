"""
The whole delivery, as the registration Lambda and the instance run it: EC2Instance sends both commands through a
fake SSM client that runs them on the simulated instance, and the receiver registers with the token.

Checks that the token never shows up where someone other than the instance's root could read it: in SSM command
parameters or outputs, in a log line at any level, or in a file.
"""

import logging
from itertools import count
from typing import Dict

import pytest

from infrahouse_core.aws.ec2_instance import EC2Instance
from infrahouse_core.registration_token_delivery import (
    IHAlreadyRegistered,
    RegistrationTokenSender,
    ensure_pending_wait,
)
from tests.identity import ACCOUNT_ID, REGION
from tests.registration_token_delivery.conftest import NEEDS_SHELL

pytestmark = NEEDS_SHELL

TOKEN = "AABBCCDDEEFFGGHHIIJJKKLLMMNNO"


class FakeSSM:
    """send_command() runs the script on the simulated instance; get_command_invocation() returns the result."""

    def __init__(self, instance):
        self._instance = instance
        self._ids = count(1)
        self.sent = []
        self.invocations: Dict[str, dict] = {}

    def send_command(self, InstanceIds, DocumentName, Parameters):  # pylint: disable=invalid-name
        assert InstanceIds == [self._instance.instance_id]
        assert DocumentName == "AWS-RunShellScript"
        self.sent.append(Parameters)
        result = self._instance.run(Parameters["commands"][0])
        command_id = f"cmd-{next(self._ids)}"
        self.invocations[command_id] = {
            "Status": "Success" if result.exit_code == 0 else "Failed",
            "ResponseCode": result.exit_code,
            "StandardOutputContent": result.stdout,
            "StandardErrorContent": result.stderr,
        }
        return {"Command": {"CommandId": command_id}}

    def get_command_invocation(self, CommandId, InstanceId):  # pylint: disable=invalid-name
        assert InstanceId == self._instance.instance_id
        return self.invocations[CommandId]


class FakeSession:  # pylint: disable=too-few-public-methods
    def __init__(self, ssm):
        self._ssm = ssm

    def client(self, name, region_name=None):
        assert name == "ssm" and region_name == REGION
        return self._ssm


@pytest.fixture
def ssm(instance) -> FakeSSM:
    return FakeSSM(instance)


@pytest.fixture
def ec2_instance(instance, ssm) -> EC2Instance:
    return EC2Instance(instance_id=instance.instance_id, region=REGION, session=FakeSession(ssm))


def test_delivery_and_registration(instance, ssm, ec2_instance, certificates, caplog):
    caplog.set_level(logging.DEBUG)

    # The registration Lambda.
    sender = RegistrationTokenSender(ec2_instance, ACCOUNT_ID, REGION, certificates=certificates)
    public_key = sender.request_key(send_timeout=30)
    ensure_pending_wait("Pending:Wait")
    sender.deliver(public_key, TOKEN)

    # Puppet, through ih-github runner register.
    registered_with = []
    with instance.receiver().registration_token() as token:
        registered_with.append(token)
    assert registered_with == [TOKEN]

    # A duplicate Lambda invocation afterwards.
    with pytest.raises(IHAlreadyRegistered):
        sender.request_key(send_timeout=30)

    # The token was in no SSM parameter or output, no log line and no file.
    assert len(ssm.sent) == 3
    for parameters in ssm.sent:
        assert TOKEN not in str(parameters)
    for invocation in ssm.invocations.values():
        assert TOKEN not in str(invocation)
    assert TOKEN not in caplog.text
    for path in instance.root.rglob("*"):
        if path.is_file():
            assert TOKEN.encode() not in path.read_bytes(), path
    assert sorted(path.name for path in instance.delivery_dir.iterdir()) == ["registered"]
