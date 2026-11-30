"""
Fixtures for the registration token delivery tests.

The protocol's commands run for real, as the SSM agent runs an ``AWS-RunShellScript`` command: written to
``_script.sh``, which ``sh`` runs (dash on Ubuntu). They run against a delivery directory in the test's tmp_path.
Stubs on PATH stand in for what needs root or an EC2 instance: ``mountpoint``, ``mount`` and ``stat -f`` (the ramfs)
and ``curl`` (IMDSv2, serving a document signed by a test signer). The receiver reads a fake mount table. Nothing here
calls AWS.
"""

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from infrahouse_core.aws.instance_identity import InstanceIdentityCertificates
from infrahouse_core.registration_token_delivery import protocol
from infrahouse_core.registration_token_delivery.receiver import (
    RegistrationTokenReceiver,
)
from tests.identity import REGION, IdentitySigner, imds_base64, make_document

NEEDS_SHELL = pytest.mark.skipif(
    sys.platform != "linux" or not all(shutil.which(tool) for tool in ("bash", "flock", "openssl", "base64")),
    reason="The protocol's commands run on Linux instances: bash, util-linux's flock, coreutils, OpenSSL.",
)

TEST_IMDS_URL = "http://imds.test/latest"
IMDS_TOKEN = "imds-session-token"

_STUBS = {
    "mountpoint": '#!/bin/bash\nexit "${FAKE_MOUNTPOINT_RC:-0}"\n',
    "mount": '#!/bin/bash\necho "$*" >> "${FAKE_LOG}"\n',
    "stat": '#!/bin/bash\nif [[ "$1" == "-f" ]]; then echo "${FAKE_FSTYPE:-ramfs}"; else exec REAL_STAT "$@"; fi\n',
    # IMDSv2: a session token from PUT /api/token, then the dynamic data only with that token.
    "curl": """#!/bin/bash
echo "curl $*" >> "${FAKE_LOG}"
url="${@: -1}"
case "$url" in
  */api/token) [[ " $* " == *" -X PUT "* ]] || exit 22; printf '%s' IMDS_TOKEN ;;
  */dynamic/instance-identity/document)
    [[ "$*" == *"X-aws-ec2-metadata-token: IMDS_TOKEN"* ]] || exit 22; cat "${FAKE_DOCUMENT}" ;;
  */dynamic/instance-identity/rsa2048)
    [[ "$*" == *"X-aws-ec2-metadata-token: IMDS_TOKEN"* ]] || exit 22; cat "${FAKE_RSA2048}" ;;
  *) exit 22 ;;
esac
""",
}


def bash_script(command: str) -> str:
    """
    The script a protocol command hands to bash.

    :param command: ``exec /bin/bash -c`` and the script, quoted.
    :return: The script, unquoted.
    """
    argv = shlex.split(command)
    assert argv[:3] == ["exec", "/bin/bash", "-c"] and len(argv) == 4, command
    return argv[3]


@dataclass
class CommandResult:
    """What a command returned."""

    exit_code: int
    stdout: str
    stderr: str


@dataclass
class FakeInstance:  # pylint: disable=too-many-instance-attributes
    """
    A new runner instance, simulated in a directory: its delivery directory, its IMDS and the commands' stubs.

    ``run()`` runs a protocol command as the SSM agent would, after pointing its paths at the simulated instance: it
    writes the command to ``_script.sh`` and runs that with ``shell``.
    """

    root: Path
    signer: IdentitySigner
    instance_id: str = "i-0123456789abcdef0"
    fs_type: str = "ramfs"
    mounted: bool = True
    commands: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    #: What runs ``_script.sh``. The SSM agent runs it with ``sh``, from PATH: dash on Ubuntu.
    shell: str = "sh"

    def __post_init__(self):
        # run() puts the simulated paths where the production ones were, which may be inside a quoted script.
        assert shlex.quote(str(self.root)) == str(self.root), f"{self.root} needs shell quoting"
        self.delivery_dir = self.root / "run" / "gha-registration"
        self.lock_file = self.root / "run" / "gha-registration.lock"
        self.delivery_dir.parent.mkdir(parents=True)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, text in _STUBS.items():
            stub = self.bin / name
            stub.write_text(text.replace("REAL_STAT", shutil.which("stat")).replace("IMDS_TOKEN", IMDS_TOKEN))
            stub.chmod(0o755)
        self.log = self.root / "stub.log"
        self.log.touch()
        self.mounts_file = self.root / "mounts"
        self.set_identity(make_document(instance_id=self.instance_id))

    @property
    def key(self) -> Path:
        return self.delivery_dir / protocol.KEY_FILE

    @property
    def ciphertext(self) -> Path:
        return self.delivery_dir / protocol.CIPHERTEXT_FILE

    @property
    def marker(self) -> Path:
        return self.delivery_dir / protocol.MARKER_FILE

    def set_identity(self, document: bytes, signature: Optional[bytes] = None) -> None:
        """What IMDS serves: the document and its rsa2048 signature (signed by the test signer by default)."""
        (self.root / "document").write_bytes(document)
        (self.root / "rsa2048").write_text(imds_base64(signature or self.signer.sign(document)))

    def receiver(self, wait_seconds: float = 0, poll_seconds: float = 0.01) -> RegistrationTokenReceiver:
        """The receiver on this instance, with the mount table saying what ``fs_type`` is."""
        self.mounts_file.write_text(
            "sysfs /sys sysfs rw 0 0\n"
            f"tmpfs {self.root} tmpfs rw 0 0\n"
            f"ramfs {self.delivery_dir} {self.fs_type} rw,mode=700 0 0\n"
        )
        return RegistrationTokenReceiver(
            wait_seconds=wait_seconds,
            poll_seconds=poll_seconds,
            delivery_dir=str(self.delivery_dir),
            lock_file=str(self.lock_file),
            mounts_file=str(self.mounts_file),
        )

    def run(self, command: str) -> CommandResult:
        """
        Run a protocol command (with the production paths) on this simulated instance, as the SSM agent runs an
        ``AWS-RunShellScript`` command: written to ``_script.sh``, which ``shell`` runs.
        """
        self.commands.append(command)
        # The lock file's path starts with the delivery directory's, and so does the replacement: one pass each.
        # The paths may be inside a quoted script: the simulated ones need no quoting, so they fit there too.
        localized = (
            command.replace(protocol.LOCK_FILE, "@LOCK_FILE@")
            .replace(protocol.DELIVERY_DIR, "@DELIVERY_DIR@")
            .replace("@LOCK_FILE@", str(self.lock_file))
            .replace("@DELIVERY_DIR@", str(self.delivery_dir))
            .replace(protocol.IMDS_URL, TEST_IMDS_URL)
        )
        # Every production path in the command now points at the simulated instance, and there was one to point.
        assert localized.count(protocol.DELIVERY_DIR) == localized.count(f"{self.root}{protocol.DELIVERY_DIR}") > 0
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "FAKE_LOG": str(self.log),
            "FAKE_FSTYPE": self.fs_type,
            "FAKE_MOUNTPOINT_RC": "0" if self.mounted else "1",
            "FAKE_DOCUMENT": str(self.root / "document"),
            "FAKE_RSA2048": str(self.root / "rsa2048"),
            **self.env,
        }
        # The agent's per-command directory: <orchestration>/<command id>/awsrunShellScript/0.awsrunShellScript.
        script = Path(tempfile.mkdtemp(prefix="ssm-", dir=self.root)) / "_script.sh"
        script.write_text(localized, encoding="utf-8")
        completed = subprocess.run(
            [self.shell, str(script)],
            env=env,
            cwd=script.parent,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return CommandResult(completed.returncode, completed.stdout, completed.stderr)

    def execute_command(
        self, command: str, send_timeout: int = 600, execution_timeout: int = 60
    ) -> Tuple[int, str, str]:
        """EC2Instance.execute_command()'s interface."""
        assert send_timeout > 0 and execution_timeout > 0
        result = self.run(command)
        return result.exit_code, result.stdout, result.stderr


@pytest.fixture(scope="session")
def signer() -> IdentitySigner:
    """Stands in for AWS's key for the test region."""
    return IdentitySigner.generate(f"Test AWS {REGION}")


@pytest.fixture(scope="session")
def certificates(signer) -> InstanceIdentityCertificates:
    return InstanceIdentityCertificates({REGION: signer.pem})


@pytest.fixture
def instance(tmp_path, signer, monkeypatch) -> FakeInstance:
    """A simulated new instance. The receiver believes it runs as root."""
    monkeypatch.setattr("infrahouse_core.registration_token_delivery.receiver.os.geteuid", lambda: 0)
    return FakeInstance(root=tmp_path, signer=signer)
