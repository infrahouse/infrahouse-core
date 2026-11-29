"""
Tests for RegistrationTokenReceiver, the instance's half: it decrypts the delivered token only from a ramfs, under the
lock, deletes the key and the ciphertext on every exit, and leaves the marker only after a successful registration.
"""

import fcntl
import logging
import os
import stat
import threading
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from infrahouse_core.registration_token_delivery import (
    IHAlreadyRegistered,
    IHTokenDeliveryFailed,
    IHTokenDeliveryTimeout,
    IHUnsafeDeliveryStorage,
    RegistrationTokenSender,
    protocol,
    receiver,
)
from infrahouse_core.registration_token_delivery.protocol import DeliveryProtocol
from infrahouse_core.registration_token_delivery.receiver import MountTable
from tests.identity import ACCOUNT_ID, REGION
from tests.registration_token_delivery.conftest import NEEDS_SHELL

TOKEN = "AABBCCDDEEFFGGHHIIJJKKLLMMNNO"

# The production paths: FakeInstance.run() points them at the simulated instance.
PROTOCOL = DeliveryProtocol()


def _deliver(instance, certificates, token=TOKEN):
    """What the Lambda does: the key request, the lifecycle state check, then the delivery."""
    sender = RegistrationTokenSender(instance, ACCOUNT_ID, REGION, certificates=certificates)
    sender.request_key()
    sender.ensure_pending_wait("Pending:Wait")
    sender.deliver(token)


def _assert_cleaned_up(instance):
    leftovers = [name for name in os.listdir(instance.delivery_dir) if name != protocol.MARKER_FILE]
    assert leftovers == []


@NEEDS_SHELL
def test_registration_token(instance, certificates, caplog):
    """Happy path: the token, then no key, no ciphertext, and a 0600 marker. Nothing logs the token."""
    caplog.set_level(logging.DEBUG)
    _deliver(instance, certificates)
    token_receiver = instance.receiver()
    with token_receiver.registration_token() as token:
        assert token == TOKEN
        assert not instance.marker.exists()
    _assert_cleaned_up(instance)
    assert instance.marker.exists()
    assert stat.S_IMODE(os.stat(instance.marker).st_mode) == 0o600
    assert token_receiver.is_registered
    assert TOKEN not in caplog.text


@NEEDS_SHELL
def test_failed_registration(instance, certificates):
    """config.sh failed: the key and the ciphertext are deleted, no marker, the error goes up."""
    _deliver(instance, certificates)
    with pytest.raises(RuntimeError, match="config.sh failed"):
        with instance.receiver().registration_token():
            raise RuntimeError("config.sh failed")
    _assert_cleaned_up(instance)
    assert not instance.marker.exists()


@NEEDS_SHELL
def test_late_delivery_after_marker(instance, certificates):
    """After registration, neither command leaves anything usable on the runner."""
    _deliver(instance, certificates)
    with instance.receiver().registration_token():
        pass

    assert instance.run(PROTOCOL.key_request_command()).exit_code == protocol.EXIT_REGISTERED
    assert instance.run(PROTOCOL.ciphertext_delivery_command(os.urandom(256))).exit_code == protocol.EXIT_REGISTERED
    _assert_cleaned_up(instance)


@NEEDS_SHELL
def test_not_ramfs(instance, certificates):
    """A delivery directory that isn't a ramfs: no decryption, both files deleted."""
    _deliver(instance, certificates)
    instance.fs_type = "tmpfs"
    with pytest.raises(IHUnsafeDeliveryStorage, match="tmpfs"):
        with instance.receiver().registration_token():
            pytest.fail("No token may be handed out from tmpfs.")
    _assert_cleaned_up(instance)
    assert not instance.marker.exists()


@NEEDS_SHELL
def test_no_delivery(instance):
    """The key request ran but no ciphertext came: the key is deleted too."""
    assert instance.run(PROTOCOL.key_request_command()).exit_code == 0
    with pytest.raises(IHTokenDeliveryTimeout):
        with instance.receiver(wait_seconds=0.05).registration_token():
            pytest.fail("No token was delivered.")
    _assert_cleaned_up(instance)
    assert not instance.marker.exists()


def test_no_delivery_at_all(instance):
    """Nothing ever ran on the instance: a timeout, and nothing to delete."""
    with pytest.raises(IHTokenDeliveryTimeout, match="0.05 seconds"):
        with instance.receiver(wait_seconds=0.05).registration_token():
            pytest.fail("No token was delivered.")


@NEEDS_SHELL
def test_waits_for_the_delivery(instance, certificates):
    """The receiver may start before the Lambda delivers."""
    thread = threading.Thread(target=lambda: (time.sleep(0.3), _deliver(instance, certificates)))
    thread.start()
    try:
        with instance.receiver(wait_seconds=30, poll_seconds=0.05).registration_token() as token:
            assert token == TOKEN
    finally:
        thread.join(timeout=30)


@NEEDS_SHELL
def test_corrupt_ciphertext(instance, certificates, caplog):
    """A ciphertext that doesn't decrypt: an error that holds no data, and both files deleted."""
    caplog.set_level(logging.DEBUG)
    _deliver(instance, certificates)
    corrupt = bytearray(instance.ciphertext.read_bytes())
    corrupt[10] ^= 0xFF
    instance.ciphertext.write_bytes(bytes(corrupt))

    with pytest.raises(IHTokenDeliveryFailed, match="doesn't decrypt") as error:
        with instance.receiver().registration_token():
            pytest.fail("A corrupt ciphertext has no token.")
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__
    _assert_cleaned_up(instance)
    assert not instance.marker.exists()


@NEEDS_SHELL
def test_ciphertext_for_another_key(instance, certificates):
    """A ciphertext made for another instance's key doesn't decrypt here."""
    _deliver(instance, certificates)
    instance.key.unlink()
    assert instance.run(PROTOCOL.key_request_command()).exit_code == 0  # a new key; the old ciphertext stays
    with pytest.raises(IHTokenDeliveryFailed, match="doesn't decrypt"):
        with instance.receiver().registration_token():
            pytest.fail("The ciphertext is for another key.")
    _assert_cleaned_up(instance)


@NEEDS_SHELL
@pytest.mark.parametrize("plaintext", ["has space", "line\nbreak", "\x07bell"])
def test_not_a_token(instance, certificates, plaintext):
    """A plaintext that can't be a registration token is refused, and not passed to config.sh."""
    _deliver(instance, certificates, token=plaintext)
    with pytest.raises(IHTokenDeliveryFailed, match="doesn't decrypt to a registration token"):
        with instance.receiver().registration_token():
            pytest.fail("Not a token.")
    _assert_cleaned_up(instance)


def test_already_registered(instance):
    """The marker is there: refuse at once, without waiting for a delivery that won't come."""
    instance.delivery_dir.mkdir()
    instance.marker.touch()
    with pytest.raises(IHAlreadyRegistered):
        with instance.receiver(wait_seconds=60).registration_token():
            pytest.fail("Registered already.")


def test_needs_root(instance, monkeypatch):
    monkeypatch.setattr("infrahouse_core.registration_token_delivery.receiver.os.geteuid", lambda: 1000)
    with pytest.raises(IHTokenDeliveryFailed, match="root"):
        with instance.receiver().registration_token():
            pytest.fail("Not root.")


@NEEDS_SHELL
def test_lock_held(instance, certificates, monkeypatch):
    """The receiver doesn't read the delivery while a command holds the lock."""
    _deliver(instance, certificates)
    monkeypatch.setattr(receiver, "LOCK_WAIT_SECONDS", 0.2)
    with open(instance.lock_file, "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(IHTokenDeliveryFailed, match="still locked"):
            with instance.receiver().registration_token():
                pytest.fail("The lock is held.")
    assert instance.ciphertext.exists()


def test_invalid_arguments():
    with pytest.raises(ValueError):
        receiver.RegistrationTokenReceiver(wait_seconds=-1)
    with pytest.raises(ValueError):
        receiver.RegistrationTokenReceiver(poll_seconds=0)


@pytest.mark.parametrize(
    "path, expected",
    [
        ("/run/gha-registration", "ramfs"),
        ("/run/gha-registration/key.pem", "ramfs"),
        ("/run/gha-registration-other", "tmpfs"),
        ("/run", "tmpfs"),
        ("/srv/with space/x", "ext4"),
        ("/var/lib", "xfs"),
    ],
)
def test_filesystem_type(tmp_path, path, expected):
    """The longest containing mount point wins, and of two mounts on one point, the later one."""
    mounts = tmp_path / "mounts"
    mounts.write_text(
        "/dev/root / xfs rw 0 0\n"
        "tmpfs /run tmpfs rw 0 0\n"
        "tmpfs /run/gha-registration tmpfs rw 0 0\n"
        "ramfs /run/gha-registration ramfs rw,mode=700 0 0\n"
        "/dev/sdb /srv/with\\040space ext4 rw 0 0\n"
    )
    assert MountTable(str(mounts)).filesystem_type(path) == expected


def test_filesystem_type_unknown(tmp_path):
    mounts = tmp_path / "mounts"
    mounts.write_text("tmpfs /run tmpfs rw 0 0\n")
    assert MountTable(str(mounts)).filesystem_type("/var/lib") is None


@NEEDS_SHELL
def test_key_unreadable(instance, certificates):
    """A key that isn't a PEM private key: refused, and an error that says only what failed."""
    _deliver(instance, certificates)
    instance.key.write_text("not a key")
    with pytest.raises(IHTokenDeliveryFailed, match="Can't read the delivery: ValueError"):
        with instance.receiver().registration_token():
            pytest.fail("No key.")
    _assert_cleaned_up(instance)


@NEEDS_SHELL
def test_key_not_rsa(instance, certificates):
    _deliver(instance, certificates)
    key = ec.generate_private_key(ec.SECP256R1())
    instance.key.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    with pytest.raises(IHTokenDeliveryFailed, match="isn't an RSA key"):
        with instance.receiver().registration_token():
            pytest.fail("Not RSA.")
    _assert_cleaned_up(instance)
