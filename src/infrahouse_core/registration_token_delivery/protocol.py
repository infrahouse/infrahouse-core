"""
The registration token delivery protocol: where the files are, and the two commands the sender runs on the instance.

Both commands are ``AWS-RunShellScript`` commands, which the SSM agent runs as root. They are shell rather than
Python because the first one runs as soon as the SSM agent is online, which can be before cloud-init has installed any
InfraHouse package on the instance.

The agent writes a command to ``_script.sh`` and runs it with ``sh``, which is dash on Ubuntu, but the protocol's
scripts are bash (``set -o pipefail``, ``[[ ]]``). So each command is a single ``sh`` command that hands its script
to bash: ``exec /bin/bash -c '<script>'``. It works whatever ``sh`` is and however the agent runs the file, and ``exec``
makes the script's exit code the command's. The commands need only bash at ``/bin/bash``, coreutils, util-linux,
OpenSSL and curl.

:class:`DeliveryProtocol` builds the two commands. Both commands, and
:class:`~infrahouse_core.registration_token_delivery.receiver.RegistrationTokenReceiver`, take the lock
:data:`LOCK_FILE` and refuse to go on when :data:`DELIVERY_DIR` isn't a ramfs or has the marker :data:`MARKER_FILE`.
So after the receiver has registered and left the marker, a late or repeated delivery can't leave a key and a
ciphertext on the instance.
"""

import re
import shlex
from base64 import b64encode
from string import Template

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

#: The directory the delivery uses. The key request mounts a ramfs here, which is never swapped to disk.
DELIVERY_DIR = "/run/gha-registration"
#: The lock both commands and the receiver take. It is outside the ramfs, so it can be taken before the mount.
LOCK_FILE = "/run/gha-registration.lock"
#: The instance's private key for this delivery, in :data:`DELIVERY_DIR`.
KEY_FILE = "key.pem"
#: The registration token, encrypted to the key, in :data:`DELIVERY_DIR`.
CIPHERTEXT_FILE = "token.enc"
#: The marker the receiver leaves after a successful registration, in :data:`DELIVERY_DIR`.
MARKER_FILE = "registered"
#: The file system :data:`DELIVERY_DIR` must be.
DELIVERY_FS_TYPE = "ramfs"
#: The size of the key the instance makes.
INSTANCE_KEY_BITS = 2048
#: The smallest and the largest RSA key the sender encrypts a token to.
MIN_KEY_BITS = 2048
MAX_KEY_BITS = 4096
#: Instance metadata service base URL.
IMDS_URL = "http://169.254.169.254/latest"

#: Exit code of either command when the instance has the marker.
EXIT_REGISTERED = 3
#: Exit code of either command when :data:`DELIVERY_DIR` isn't a ramfs.
EXIT_UNSAFE_STORAGE = 4
#: Exit code of the ciphertext delivery when the instance has no key.
EXIT_NO_KEY = 5

#: How long a command waits for the lock, in seconds.
LOCK_WAIT_SECONDS = 60

#: The names of the key request's output lines, in order: ``<name>=<base64>``.
REPLY_FIELDS = ("key", "document", "rsa2048")

_BASE64 = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")

# Common to both commands: strict mode, a umask that makes every file 0600, the lock, the ramfs check and the marker.
_PREAMBLE = """set -euo pipefail
umask 077
delivery_dir=$delivery_dir
key="$${delivery_dir}/$key_file"
ciphertext="$${delivery_dir}/$ciphertext_file"
marker="$${delivery_dir}/$marker_file"
exec 9>$lock_file
flock -w $lock_wait 9
"""

_CHECKS = """fs_type=$$(stat -f -c %T "$${delivery_dir}")
if [[ "$${fs_type}" != $fs_type ]]; then
  echo "$${delivery_dir} is $${fs_type}, not $fs_type." >&2
  exit $exit_unsafe
fi
if [[ -e "$${marker}" ]]; then
  echo "The runner is registered already." >&2
  exit $exit_registered
fi
"""

_KEY_REQUEST = Template(
    _PREAMBLE
    + """mkdir -p -m 0700 "$${delivery_dir}"
if ! mountpoint -q "$${delivery_dir}"; then
  mount -t ramfs -o mode=0700 ramfs "$${delivery_dir}"
fi
"""
    + _CHECKS
    + """if [[ ! -s "$${key}" ]]; then
  openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:$key_bits -out "$${key}.tmp"
  mv -f "$${key}.tmp" "$${key}"
fi
public_key=$$(openssl pkey -in "$${key}" -pubout -outform DER | base64 -w0)
imds_token=$$(curl -sSf --max-time 5 -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 60" $imds/api/token)
document=$$(curl -sSf --max-time 5 -H "X-aws-ec2-metadata-token: $${imds_token}" \\
  $imds/dynamic/instance-identity/document | base64 -w0)
signature=$$(curl -sSf --max-time 5 -H "X-aws-ec2-metadata-token: $${imds_token}" \\
  $imds/dynamic/instance-identity/rsa2048 | tr -d '\\r\\n')
printf 'key=%s\\ndocument=%s\\nrsa2048=%s\\n' "$${public_key}" "$${document}" "$${signature}"
"""
)

_CIPHERTEXT_DELIVERY = Template(_PREAMBLE + _CHECKS + """if [[ ! -s "$${key}" ]]; then
  echo "There is no key to decrypt a token with." >&2
  exit $exit_no_key
fi
printf '%s' $ciphertext_b64 | base64 -d > "$${ciphertext}.tmp"
mv -f "$${ciphertext}.tmp" "$${ciphertext}"
""")


class DeliveryProtocol:
    """
    The two commands the sender runs on the instance, for one delivery directory, lock file and IMDS.

    The defaults are the instance's: :data:`DELIVERY_DIR`, :data:`LOCK_FILE` and :data:`IMDS_URL`. Only tests change
    them.

    :param delivery_dir: The delivery directory.
    :type delivery_dir: str
    :param lock_file: The lock file.
    :type lock_file: str
    :param imds_url: The instance metadata service's base URL.
    :type imds_url: str
    """

    def __init__(self, delivery_dir: str = DELIVERY_DIR, lock_file: str = LOCK_FILE, imds_url: str = IMDS_URL):
        self._delivery_dir = delivery_dir
        self._lock_file = lock_file
        self._imds_url = imds_url

    def ciphertext_delivery_command(self, ciphertext: bytes) -> str:
        """
        The second command: write the encrypted token to :data:`CIPHERTEXT_FILE`.

        Under the lock it refuses to go on if the delivery directory isn't a ramfs (exit :data:`EXIT_UNSAFE_STORAGE`),
        has the marker (exit :data:`EXIT_REGISTERED`) or has no key (exit :data:`EXIT_NO_KEY`). It writes a temporary
        file and renames it, so the receiver never reads half a ciphertext.

        The script holds the ciphertext, base64-encoded, and nothing else secret: only the instance's private key
        decrypts it. The command hands the script to bash (see the module's docstring).

        :param ciphertext: The token, encrypted to the instance's key.
        :type ciphertext: bytes
        :return: The command: ``exec /bin/bash -c`` and the script, quoted.
        :rtype: str
        :raise ValueError: when the ciphertext is empty.
        """
        if not ciphertext:
            raise ValueError("The ciphertext is empty.")
        ciphertext_b64 = b64encode(ciphertext).decode("ascii")
        # Only base64 goes into the script, and base64 needs no quoting. Checked anyway: the script runs as root.
        if not self.is_base64(ciphertext_b64):
            raise ValueError("The encoded ciphertext isn't plain base64.")
        return self._bash_command(
            _CIPHERTEXT_DELIVERY.substitute(
                self._template_values(),
                ciphertext_b64=ciphertext_b64,
                exit_no_key=EXIT_NO_KEY,
            )
        )

    @staticmethod
    def is_base64(value: str) -> bool:
        """
        Tell whether a string is plain, unwrapped base64.

        :param value: The string.
        :type value: str
        :return: True when it has only the base64 alphabet and padding.
        :rtype: bool
        """
        return bool(_BASE64.match(value))

    def key_request_command(self) -> str:
        """
        The first command: make the instance's key and print it with the signed instance identity document.

        Under the lock it mounts a ramfs at the delivery directory unless one is mounted there, and refuses to go on
        if the delivery directory isn't a ramfs (exit :data:`EXIT_UNSAFE_STORAGE`) or has the marker (exit
        :data:`EXIT_REGISTERED`). It makes :data:`KEY_FILE` (RSA, :data:`INSTANCE_KEY_BITS` bits, mode 0600) unless it
        exists, and prints three lines, each ``<name>=<base64>``: ``key``, the DER of the public key; ``document``, the
        identity document; ``rsa2048``, the DER of its PKCS#7 signature. The last two come from IMDSv2. The command
        hands the script to bash (see the module's docstring).

        :return: The command: ``exec /bin/bash -c`` and the script, quoted.
        :rtype: str
        """
        return self._bash_command(
            _KEY_REQUEST.substitute(
                self._template_values(),
                key_bits=INSTANCE_KEY_BITS,
                imds=shlex.quote(self._imds_url),
            )
        )

    @staticmethod
    def oaep_padding() -> padding.OAEP:
        """
        The padding both sides use: RSA-OAEP with SHA-256, MGF1 with SHA-256, and no label.

        :return: The padding.
        :rtype: cryptography.hazmat.primitives.asymmetric.padding.OAEP
        """
        return padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)

    @staticmethod
    def _bash_command(script: str) -> str:
        """
        The command that runs a script in bash, for the SSM agent's ``sh``, which is dash on Ubuntu.

        :param script: The bash script.
        :type script: str
        :return: ``exec /bin/bash -c`` and the script, quoted: a single ``sh`` command, whose exit code is the
            script's.
        :rtype: str
        """
        return "exec /bin/bash -c " + shlex.quote(script)

    def _template_values(self) -> dict:
        """
        The values both command templates share.

        :return: Template values, with the paths shell-quoted.
        :rtype: dict
        """
        return {
            "delivery_dir": shlex.quote(self._delivery_dir),
            "lock_file": shlex.quote(self._lock_file),
            "key_file": KEY_FILE,
            "ciphertext_file": CIPHERTEXT_FILE,
            "marker_file": MARKER_FILE,
            "lock_wait": LOCK_WAIT_SECONDS,
            "fs_type": DELIVERY_FS_TYPE,
            "exit_unsafe": EXIT_UNSAFE_STORAGE,
            "exit_registered": EXIT_REGISTERED,
        }
