"""
Tests for the protocol's two commands, run as the SSM agent runs them, on a simulated instance (see conftest.py).
"""

import base64
import fcntl
import os
import shlex
import shutil
import stat
import subprocess
import threading
import time

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from infrahouse_core.registration_token_delivery import protocol
from infrahouse_core.registration_token_delivery.protocol import DeliveryProtocol
from tests.registration_token_delivery.conftest import (
    IMDS_TOKEN,
    NEEDS_SHELL,
    bash_script,
)

pytestmark = NEEDS_SHELL

NEEDS_DASH = pytest.mark.skipif(
    shutil.which("dash") is None,
    reason="dash isn't installed. It is /bin/sh on Ubuntu, where the SSM agent runs the commands with sh; "
    "a /bin/sh that is bash runs bash-only syntax, so it can't stand in for dash.",
)

# The production paths: FakeInstance.run() points them at the simulated instance.
PROTOCOL = DeliveryProtocol()


# A ciphertext whose base64 has both "+" and "/".
CIPHERTEXT = bytes(range(256))
# What every command starts with: what the SSM agent's sh runs.
BASH_PREFIX = "exec /bin/bash -c "


def _commands_and_scripts(monkeypatch) -> list:
    """
    Both commands, each with the script its template makes: what the command must hand to bash, byte for byte.

    The key request's script has single quotes of its own (``printf 'key=%s...'``, ``tr -d '\\r\\n'``), and so does
    the delivery's (``printf '%s'``): the command's quoting has to carry them through.
    """
    commands = [PROTOCOL.key_request_command(), PROTOCOL.ciphertext_delivery_command(CIPHERTEXT)]
    with monkeypatch.context() as patch:
        patch.setattr(DeliveryProtocol, "_bash_command", staticmethod(lambda script: script))
        scripts = [PROTOCOL.key_request_command(), PROTOCOL.ciphertext_delivery_command(CIPHERTEXT)]
    assert "printf 'key=%s\\n" in scripts[0] and "tr -d '\\r\\n'" in scripts[0]
    assert f"printf '%s' {base64.b64encode(CIPHERTEXT).decode()} |" in scripts[1]
    return list(zip(commands, scripts))


def _fields(stdout: str) -> dict:
    return dict(line.split("=", 1) for line in stdout.splitlines())


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_key_request(instance):
    """The key request makes a 0600 RSA-2048 key and prints it with the document and the signature from IMDSv2."""
    result = instance.run(PROTOCOL.key_request_command())
    assert result.exit_code == 0, result.stderr

    fields = _fields(result.stdout)
    assert list(fields) == list(protocol.REPLY_FIELDS)

    private_key = serialization.load_pem_private_key(instance.key.read_bytes(), password=None)
    assert isinstance(private_key, rsa.RSAPrivateKey)
    assert private_key.key_size == protocol.INSTANCE_KEY_BITS
    assert _mode(instance.key) == 0o600
    assert _mode(instance.delivery_dir) == 0o700
    assert base64.b64decode(fields["key"]) == private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    assert base64.b64decode(fields["document"]) == (instance.root / "document").read_bytes()
    assert fields["rsa2048"] == (instance.root / "rsa2048").read_text().replace("\n", "")

    # IMDSv2: a session token first, then the dynamic data with it.
    log = instance.log.read_text()
    assert "-X PUT" in log
    assert f"X-aws-ec2-metadata-token: {IMDS_TOKEN}" in log


def test_key_request_mounts_ramfs(instance):
    """When the delivery directory isn't a mount point, the key request mounts a ramfs on it."""
    instance.mounted = False
    assert instance.run(PROTOCOL.key_request_command()).exit_code == 0
    assert f"-t ramfs -o mode=0700 ramfs {instance.delivery_dir}" in instance.log.read_text()


def test_key_request_keeps_existing_mount(instance):
    assert instance.run(PROTOCOL.key_request_command()).exit_code == 0
    assert "-t ramfs" not in instance.log.read_text()


def test_key_request_reuses_the_key(instance):
    """A repeated key request (a duplicate Lambda invocation) prints the same key."""
    first = _fields(instance.run(PROTOCOL.key_request_command()).stdout)["key"]
    second = _fields(instance.run(PROTOCOL.key_request_command()).stdout)["key"]
    assert first == second


@pytest.mark.parametrize("fs_type", ["tmpfs", "ext4"])
def test_key_request_refuses_non_ramfs(instance, fs_type):
    """On anything but a ramfs, which could be swapped or is on disk, no key is made."""
    instance.fs_type = fs_type
    result = instance.run(PROTOCOL.key_request_command())
    assert result.exit_code == protocol.EXIT_UNSAFE_STORAGE
    assert f"not {protocol.DELIVERY_FS_TYPE}" in result.stderr
    assert result.stdout == ""
    assert not instance.key.exists()


def test_key_request_refuses_after_marker(instance):
    """A registered runner makes no new key."""
    instance.delivery_dir.mkdir()
    instance.marker.touch()
    result = instance.run(PROTOCOL.key_request_command())
    assert result.exit_code == protocol.EXIT_REGISTERED
    assert result.stdout == ""
    assert not instance.key.exists()


def test_key_request_fails_without_imds(instance):
    """When IMDS doesn't answer, the command fails and prints nothing."""
    (instance.root / "rsa2048").unlink()
    result = instance.run(PROTOCOL.key_request_command())
    assert result.exit_code != 0
    assert result.stdout == ""


def test_ciphertext_delivery(instance):
    """The ciphertext lands whole, mode 0600, with no temporary file left."""
    assert instance.run(PROTOCOL.key_request_command()).exit_code == 0
    ciphertext = os.urandom(256)
    result = instance.run(PROTOCOL.ciphertext_delivery_command(ciphertext))
    assert result.exit_code == 0, result.stderr
    assert instance.ciphertext.read_bytes() == ciphertext
    assert _mode(instance.ciphertext) == 0o600
    assert not (instance.delivery_dir / f"{protocol.CIPHERTEXT_FILE}.tmp").exists()


def test_ciphertext_delivery_refuses_after_marker(instance):
    """A late delivery to a registered runner writes nothing."""
    assert instance.run(PROTOCOL.key_request_command()).exit_code == 0
    instance.marker.touch()
    result = instance.run(PROTOCOL.ciphertext_delivery_command(os.urandom(256)))
    assert result.exit_code == protocol.EXIT_REGISTERED
    assert not instance.ciphertext.exists()


def test_ciphertext_delivery_needs_a_key(instance):
    instance.delivery_dir.mkdir()
    result = instance.run(PROTOCOL.ciphertext_delivery_command(os.urandom(256)))
    assert result.exit_code == protocol.EXIT_NO_KEY
    assert not instance.ciphertext.exists()


def test_ciphertext_delivery_refuses_non_ramfs(instance):
    assert instance.run(PROTOCOL.key_request_command()).exit_code == 0
    instance.fs_type = "tmpfs"
    result = instance.run(PROTOCOL.ciphertext_delivery_command(os.urandom(256)))
    assert result.exit_code == protocol.EXIT_UNSAFE_STORAGE
    assert not instance.ciphertext.exists()


def test_ciphertext_delivery_command_holds_only_base64():
    ciphertext = os.urandom(256)
    command = PROTOCOL.ciphertext_delivery_command(ciphertext)
    encoded = base64.b64encode(ciphertext).decode()
    assert encoded in command
    assert DeliveryProtocol.is_base64(encoded)


def test_ciphertext_delivery_command_refuses_empty():
    with pytest.raises(ValueError):
        PROTOCOL.ciphertext_delivery_command(b"")


@NEEDS_DASH
def test_commands_run_in_dash(instance):
    """
    Both commands work when the SSM agent's ``sh`` is dash, as on Ubuntu.

    Regression test for #164: in 1.5.0 the key request failed on its first line, ``set: Illegal option -o pipefail``.
    """
    instance.shell = "dash"
    key_request = instance.run(PROTOCOL.key_request_command())
    assert key_request.exit_code == 0, key_request.stderr
    assert list(_fields(key_request.stdout)) == list(protocol.REPLY_FIELDS)

    ciphertext = os.urandom(256)
    delivery = instance.run(PROTOCOL.ciphertext_delivery_command(ciphertext))
    assert delivery.exit_code == 0, delivery.stderr
    assert instance.ciphertext.read_bytes() == ciphertext


@NEEDS_DASH
def test_exit_codes_in_dash(instance):
    """The commands' own exit codes reach the SSM agent when its ``sh`` is dash."""
    instance.shell = "dash"
    instance.delivery_dir.mkdir()
    result = instance.run(PROTOCOL.ciphertext_delivery_command(os.urandom(256)))
    assert result.exit_code == protocol.EXIT_NO_KEY, result.stderr

    instance.marker.touch()
    result = instance.run(PROTOCOL.key_request_command())
    assert result.exit_code == protocol.EXIT_REGISTERED, result.stderr

    instance.fs_type = "tmpfs"
    result = instance.run(PROTOCOL.key_request_command())
    assert result.exit_code == protocol.EXIT_UNSAFE_STORAGE, result.stderr


def test_commands_wait_for_the_lock(instance):
    """A command doesn't touch the delivery while someone else (the receiver) holds the lock."""
    instance.delivery_dir.mkdir()
    results = []
    thread = threading.Thread(target=lambda: results.append(instance.run(PROTOCOL.key_request_command())))
    with open(instance.lock_file, "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        thread.start()
        time.sleep(0.5)
        assert thread.is_alive()
        assert not instance.key.exists()
    # Closing the file releases the lock.
    thread.join(timeout=30)
    assert results[0].exit_code == 0
    assert instance.key.exists()


def test_commands_hand_the_script_to_bash(monkeypatch):
    """Each command is a single command for the SSM agent's sh, which hands bash the whole script, unchanged."""
    for command, script in _commands_and_scripts(monkeypatch):
        assert command.startswith(BASH_PREFIX + "'")
        assert bash_script(command) == script


@pytest.mark.parametrize("shell", ["sh", pytest.param("dash", marks=NEEDS_DASH)])
def test_bash_gets_the_whole_script(tmp_path, monkeypatch, shell):
    """
    Run by the agent's sh, each command gives bash two arguments: ``-c`` and the script, byte for byte.

    A stand-in for /bin/bash records its arguments: the command runs as it is, but for that one path.
    """
    fake_bash = tmp_path / "bash"
    fake_bash.write_text('#!/bin/sh\nprintf \'%s\\n\' "$#" "$1" > "$ARGS"\nprintf \'%s\' "$2" > "$SCRIPT"\n')
    fake_bash.chmod(0o755)
    assert shlex.quote(str(fake_bash)) == str(fake_bash)
    env = {"PATH": os.environ["PATH"], "ARGS": str(tmp_path / "args"), "SCRIPT": str(tmp_path / "script")}
    for command, script in _commands_and_scripts(monkeypatch):
        assert command.startswith(BASH_PREFIX)
        script_sh = tmp_path / "_script.sh"
        script_sh.write_text(f"exec {fake_bash} -c " + command[len(BASH_PREFIX) :], encoding="utf-8")
        subprocess.run([shell, str(script_sh)], env=env, check=True, timeout=30)
        assert (tmp_path / "args").read_text() == "2\n-c\n"
        assert (tmp_path / "script").read_bytes() == script.encode()


def test_commands_use_their_paths():
    """The scripts hold the protocol's paths, shell-quoted: the defaults, or the ones it was made with."""
    for command in (PROTOCOL.key_request_command(), PROTOCOL.ciphertext_delivery_command(b"x")):
        assert f"delivery_dir={protocol.DELIVERY_DIR}\n" in bash_script(command)
        assert f"exec 9>{protocol.LOCK_FILE}\n" in bash_script(command)
    assert protocol.IMDS_URL in bash_script(PROTOCOL.key_request_command())

    other = DeliveryProtocol(delivery_dir="/tmp/with space", lock_file="/tmp/l.lock", imds_url="http://imds.test/x")
    for command in (other.key_request_command(), other.ciphertext_delivery_command(b"x")):
        assert "delivery_dir='/tmp/with space'\n" in bash_script(command)
        assert "exec 9>/tmp/l.lock\n" in bash_script(command)
        assert protocol.DELIVERY_DIR not in command
    assert "http://imds.test/x/api/token" in bash_script(other.key_request_command())
