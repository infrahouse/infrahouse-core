"""
Tests for RegistrationTokenSender, the Lambda's half: the key request's reply is verified before any token is minted,
and the token goes to the instance only as RSA-OAEP ciphertext, to the key the sender verified, after the lifecycle
state check.
"""

import base64
import logging
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from infrahouse_core.aws.asg_instance import ASGInstance
from infrahouse_core.aws.exceptions import IHASGInstanceNotFound
from infrahouse_core.aws.instance_identity import InstanceIdentityCertificates
from infrahouse_core.registration_token_delivery import (
    IHAlreadyRegistered,
    IHTokenDeliveryFailed,
    IHTokenDeliveryRejected,
    RegistrationTokenSender,
    protocol,
)
from infrahouse_core.registration_token_delivery.protocol import DeliveryProtocol
from tests.identity import ACCOUNT_ID, REGION, IdentitySigner, make_document
from tests.registration_token_delivery.conftest import NEEDS_SHELL, bash_script

TOKEN = "AABBCCDDEEFFGGHHIIJJKKLLMMNNO"


def _sender(instance, certificates, account_id=ACCOUNT_ID, region=REGION) -> RegistrationTokenSender:
    return RegistrationTokenSender(instance, account_id, region, certificates=certificates)


class CannedInstance:  # pylint: disable=too-few-public-methods
    """An instance whose commands return what the test says."""

    instance_id = "i-0123456789abcdef0"

    def __init__(self, *results):
        self.results = list(results)
        self.commands = []

    def execute_command(self, command, send_timeout=600, execution_timeout=60):
        self.commands.append(command)
        return self.results.pop(0)


def _reply(key_der: bytes, document: bytes, signature: bytes) -> str:
    return (
        f"key={base64.b64encode(key_der).decode()}\n"
        f"document={base64.b64encode(document).decode()}\n"
        f"rsa2048={base64.b64encode(signature).decode()}\n"
    )


def _public_der(key) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


def _verified_sender(signer, certificates, *results):
    """
    A sender whose key request (a canned, valid reply) and lifecycle state check passed, and whose next commands
    return ``results``. Returns the sender, its instance and the instance's private key.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    document = make_document()
    instance = CannedInstance((0, _reply(_public_der(key), document, signer.sign(document)), ""), *results)
    sender = _sender(instance, certificates)
    sender.request_key()
    sender.ensure_pending_wait("Pending:Wait")
    return sender, instance, key


@NEEDS_SHELL
def test_request_key(instance, certificates):
    """Happy path: the instance's key comes back after its identity verifies."""
    public_key = _sender(instance, certificates).request_key()
    private_key = serialization.load_pem_private_key(instance.key.read_bytes(), password=None)
    assert _public_der(private_key) == public_key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )


@NEEDS_SHELL
def test_deliver(instance, certificates, caplog):
    """The token reaches the instance as ciphertext that its key decrypts, and is in no command and no log."""
    caplog.set_level(logging.DEBUG)
    sender = _sender(instance, certificates)
    sender.request_key()
    sender.ensure_pending_wait("Pending:Wait")
    sender.deliver(TOKEN)

    private_key = serialization.load_pem_private_key(instance.key.read_bytes(), password=None)
    ciphertext = instance.ciphertext.read_bytes()
    assert private_key.decrypt(ciphertext, DeliveryProtocol.oaep_padding()).decode() == TOKEN

    assert len(instance.commands) == 2
    assert all(TOKEN not in command for command in instance.commands)
    assert TOKEN not in caplog.text
    assert base64.b64encode(ciphertext).decode() not in caplog.text


@NEEDS_SHELL
def test_forged_reply(instance, certificates):
    """A reply signed by anyone but the region's key (a job on another runner, say) gets no token."""
    forger = IdentitySigner.generate("Forger")
    document = make_document(instance_id=instance.instance_id)
    instance.set_identity(document, forger.sign(document))
    with pytest.raises(IHTokenDeliveryRejected, match="doesn't verify"):
        _sender(instance, certificates).request_key()
    assert len(instance.commands) == 1


@NEEDS_SHELL
def test_wrong_instance(instance, certificates):
    """A genuine identity of another instance, replayed in this instance's reply, gets no token."""
    instance.set_identity(make_document(instance_id="i-0fedcba9876543210"))
    with pytest.raises(IHTokenDeliveryRejected, match="instanceId"):
        _sender(instance, certificates).request_key()


@NEEDS_SHELL
def test_wrong_account(instance, certificates):
    with pytest.raises(IHTokenDeliveryRejected, match="accountId"):
        _sender(instance, certificates, account_id="210987654321").request_key()


@NEEDS_SHELL
def test_wrong_region(instance, signer):
    """An instance whose document names another region than the sender's gets no token."""
    with pytest.raises(IHTokenDeliveryRejected, match="region"):
        _sender(instance, InstanceIdentityCertificates({"us-east-1": signer.pem}), region="us-east-1").request_key()


def test_unknown_region(certificates):
    """A region without a certificate fails closed before any command runs."""
    instance = CannedInstance()
    with pytest.raises(IHTokenDeliveryRejected, match="xx-south-9"):
        _sender(instance, certificates, region="xx-south-9").request_key()
    assert not instance.commands


def test_expired_certificate():
    """The region's certificate expired: rejected, before any command runs."""
    expired = IdentitySigner.generate(not_before=datetime.now(timezone.utc) - timedelta(days=60), days=30)
    instance = CannedInstance()
    with pytest.raises(IHTokenDeliveryRejected, match="not now"):
        _sender(instance, InstanceIdentityCertificates({REGION: expired.pem})).request_key()
    assert not instance.commands


@NEEDS_SHELL
def test_marker(instance, certificates):
    """A registered runner: the key request refuses, and the sender says so with its own exception."""
    instance.delivery_dir.mkdir()
    instance.marker.touch()
    with pytest.raises(IHAlreadyRegistered):
        _sender(instance, certificates).request_key()


@NEEDS_SHELL
def test_late_delivery_after_marker(instance, certificates):
    """The runner registered between the key request and the delivery: the delivery refuses."""
    sender = _sender(instance, certificates)
    sender.request_key()
    sender.ensure_pending_wait("Pending:Wait")
    instance.marker.touch()
    with pytest.raises(IHAlreadyRegistered):
        sender.deliver(TOKEN)
    assert not instance.ciphertext.exists()


def test_command_failure(certificates):
    instance = CannedInstance((1, "", "curl: (7) Failed to connect\n"))
    with pytest.raises(IHTokenDeliveryFailed, match="exit code 1: curl"):
        _sender(instance, certificates).request_key()


def test_delivery_failure(signer, certificates):
    sender, _, _ = _verified_sender(signer, certificates, (protocol.EXIT_NO_KEY, "", "There is no key\n"))
    with pytest.raises(IHTokenDeliveryFailed, match="exit code 5"):
        sender.deliver(TOKEN)


@pytest.mark.parametrize(
    "make_key",
    [
        pytest.param(lambda: rsa.generate_private_key(public_exponent=65537, key_size=1024), id="rsa-1024"),
        pytest.param(lambda: rsa.generate_private_key(public_exponent=65537, key_size=4608), id="rsa-4608"),
        pytest.param(lambda: ec.generate_private_key(ec.SECP256R1()), id="ec"),
    ],
)
def test_unacceptable_key(signer, certificates, make_key):
    """With a valid identity, a key that is too small, too large or not RSA still gets no token."""
    key = make_key()
    document = make_document()
    instance = CannedInstance((0, _reply(_public_der(key), document, signer.sign(document)), ""))
    with pytest.raises(IHTokenDeliveryRejected, match="key"):
        _sender(instance, certificates).request_key()


@pytest.mark.parametrize(
    "mangle, message",
    [
        (lambda reply: reply.replace("key=", "kee="), "unknown field"),
        (lambda reply: reply + reply.splitlines()[0] + "\n", "twice"),
        (lambda reply: "\n".join(reply.splitlines()[1:]), "no key"),
        (lambda reply: reply.replace("document=", "document=!"), "isn't base64"),
        (lambda reply: reply.replace("document=", "document=A"), "isn't base64"),
        (lambda reply: reply + "garbage\n", "without a field name"),
        (lambda reply: "", "no key, document, rsa2048"),
    ],
)
def test_malformed_reply(signer, certificates, mangle, message):
    document = make_document()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    instance = CannedInstance((0, mangle(_reply(_public_der(key), document, signer.sign(document))), ""))
    with pytest.raises(IHTokenDeliveryRejected, match=message):
        _sender(instance, certificates).request_key()


def test_deliver_refuses_empty_token(signer, certificates):
    sender, instance, _ = _verified_sender(signer, certificates)
    with pytest.raises(ValueError):
        sender.deliver("")
    assert len(instance.commands) == 1


@pytest.mark.parametrize("state", ["Pending:Wait", "Warmed:Pending:Wait"])
def test_pending_wait(certificates, state):
    _sender(CannedInstance(), certificates).ensure_pending_wait(state)


@pytest.mark.parametrize(
    "state", ["InService", "Pending", "Pending:Proceed", "Warmed:Hibernated", "Warmed:Pending", "Terminating:Wait"]
)
def test_not_pending_wait(certificates, state):
    """An instance past its launch hook (a job may have run on it) gets no token."""
    with pytest.raises(IHTokenDeliveryRejected, match=state):
        _sender(CannedInstance(), certificates).ensure_pending_wait(state)


def test_instance_auto_scaling_doesnt_list_gets_no_token(signer, certificates):
    """
    An instance Auto Scaling doesn't list (detached, or gone) gets no token (issue #177): its lifecycle state can't be
    read, the error says why, and with no state check passed, deliver() sends nothing.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    document = make_document()
    instance = CannedInstance((0, _reply(_public_der(key), document, signer.sign(document)), ""))
    sender = _sender(instance, certificates)
    sender.request_key()

    asg_instance = ASGInstance(instance_id=instance.instance_id, region=REGION)
    asg_instance._autoscaling_client_instance = mock.MagicMock()
    asg_instance._autoscaling_client_instance.describe_auto_scaling_instances.return_value = {
        "AutoScalingInstances": []
    }
    with pytest.raises(IHASGInstanceNotFound, match="Auto Scaling doesn't list"):
        sender.ensure_pending_wait(asg_instance.lifecycle_state)
    with pytest.raises(IHTokenDeliveryRejected, match="lifecycle state wasn't checked"):
        sender.deliver(TOKEN)
    assert len(instance.commands) == 1


def test_deliver_encrypts_to_the_verified_key(signer, certificates):
    """The ciphertext the delivery command carries decrypts with the key of the verified reply."""
    sender, instance, key = _verified_sender(signer, certificates, (0, "", ""))
    sender.deliver(TOKEN)
    assert len(instance.commands) == 2
    encoded = bash_script(instance.commands[1]).split("printf '%s' ", 1)[1].split(" ", 1)[0]
    assert key.decrypt(base64.b64decode(encoded), DeliveryProtocol.oaep_padding()).decode() == TOKEN


def test_deliver_needs_a_key_request(certificates):
    """No request_key(): no key to encrypt to, nothing sent."""
    instance = CannedInstance()
    sender = _sender(instance, certificates)
    sender.ensure_pending_wait("Pending:Wait")
    with pytest.raises(IHTokenDeliveryRejected, match="no key verified"):
        sender.deliver(TOKEN)
    assert not instance.commands


def test_deliver_needs_the_state_check(signer, certificates):
    """A verified key, but no lifecycle state check after the key request: nothing sent."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    document = make_document()
    instance = CannedInstance((0, _reply(_public_der(key), document, signer.sign(document)), ""))
    sender = _sender(instance, certificates)
    sender.ensure_pending_wait("Pending:Wait")  # before the key request: doesn't count
    sender.request_key()
    with pytest.raises(IHTokenDeliveryRejected, match="lifecycle state wasn't checked"):
        sender.deliver(TOKEN)
    assert len(instance.commands) == 1


def test_failed_state_check_forgets_the_key(signer, certificates):
    """An instance past its launch hook: the verified key is forgotten, so a later check can't revive it."""
    sender, instance, _ = _verified_sender(signer, certificates)
    with pytest.raises(IHTokenDeliveryRejected):
        sender.ensure_pending_wait("InService")
    sender.ensure_pending_wait("Pending:Wait")
    with pytest.raises(IHTokenDeliveryRejected, match="no key verified"):
        sender.deliver(TOKEN)
    assert len(instance.commands) == 1


def test_failed_key_request_forgets_the_key(signer, certificates):
    """A key request that fails after a good one leaves no key: the earlier key isn't used."""
    sender, instance, _ = _verified_sender(signer, certificates, (0, "garbage\n", ""))
    with pytest.raises(IHTokenDeliveryRejected):
        sender.request_key()
    sender.ensure_pending_wait("Pending:Wait")
    with pytest.raises(IHTokenDeliveryRejected, match="no key verified"):
        sender.deliver(TOKEN)
    assert len(instance.commands) == 2


def test_key_is_used_once(signer, certificates):
    """After a delivery, the key is forgotten: a second delivery needs a new key request and state check."""
    sender, instance, _ = _verified_sender(signer, certificates, (0, "", ""))
    sender.deliver(TOKEN)
    with pytest.raises(IHTokenDeliveryRejected, match="no key verified"):
        sender.deliver(TOKEN)
    assert len(instance.commands) == 2
