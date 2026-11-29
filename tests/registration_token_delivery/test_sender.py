"""
Tests for RegistrationTokenSender, the Lambda's half: the key request's reply is verified before any token is minted,
and the token goes to the instance only as RSA-OAEP ciphertext.
"""

import base64
import logging

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from infrahouse_core.registration_token_delivery import (
    IHAlreadyRegistered,
    IHTokenDeliveryFailed,
    IHTokenDeliveryRejected,
    RegistrationTokenSender,
    ensure_pending_wait,
    protocol,
)
from tests.identity import ACCOUNT_ID, REGION, IdentitySigner, make_document
from tests.registration_token_delivery.conftest import NEEDS_SHELL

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
    sender.deliver(sender.request_key(), TOKEN)

    private_key = serialization.load_pem_private_key(instance.key.read_bytes(), password=None)
    ciphertext = instance.ciphertext.read_bytes()
    assert private_key.decrypt(ciphertext, protocol.oaep_padding()).decode() == TOKEN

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
        _sender(instance, {"us-east-1": signer.pem}, region="us-east-1").request_key()


def test_unknown_region(certificates):
    """A region without a certificate fails closed before any command runs."""
    instance = CannedInstance()
    with pytest.raises(IHTokenDeliveryRejected, match="xx-south-9"):
        _sender(instance, certificates, region="xx-south-9").request_key()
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
    public_key = sender.request_key()
    instance.marker.touch()
    with pytest.raises(IHAlreadyRegistered):
        sender.deliver(public_key, TOKEN)
    assert not instance.ciphertext.exists()


def test_command_failure(certificates):
    instance = CannedInstance((1, "", "curl: (7) Failed to connect\n"))
    with pytest.raises(IHTokenDeliveryFailed, match="exit code 1: curl"):
        _sender(instance, certificates).request_key()


def test_delivery_failure(certificates):
    instance = CannedInstance((protocol.EXIT_NO_KEY, "", "There is no key\n"))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    with pytest.raises(IHTokenDeliveryFailed, match="exit code 5"):
        _sender(instance, certificates).deliver(key, TOKEN)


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


def test_deliver_refuses_empty_token(certificates):
    instance = CannedInstance()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    with pytest.raises(ValueError):
        _sender(instance, certificates).deliver(key, "")
    assert not instance.commands


@pytest.mark.parametrize("state", ["Pending:Wait", "Warmed:Pending:Wait"])
def test_pending_wait(state):
    ensure_pending_wait(state)


@pytest.mark.parametrize(
    "state", ["InService", "Pending", "Pending:Proceed", "Warmed:Hibernated", "Warmed:Pending", "Terminating:Wait"]
)
def test_not_pending_wait(state):
    """An instance past its launch hook (a job may have run on it) gets no token."""
    with pytest.raises(IHTokenDeliveryRejected, match=state):
        ensure_pending_wait(state)
