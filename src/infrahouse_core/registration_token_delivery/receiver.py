"""
The receiver's half of the registration token delivery: the instance.

:class:`RegistrationTokenReceiver` waits for the ciphertext the sender delivers, decrypts it in memory with the key
the instance made for the delivery, and hands the token to the caller, which registers the runner with it. Whatever
happens, the key and the ciphertext are deleted before it returns; after a successful registration it leaves the
marker, after which the sender's commands refuse to deliver again. The token is never written to disk or logged.

The caller runs as root (only root can read the key) and passes the token to ``config.sh`` in the environment
variable ``ACTIONS_RUNNER_INPUT_TOKEN``, which the runner reads and clears, never in argv, which every local user
can read::

    receiver = RegistrationTokenReceiver()
    with receiver.registration_token() as token:
        subprocess.run([config_sh, "--url", url, "--unattended"], env={..., "ACTIONS_RUNNER_INPUT_TOKEN": token},
                       user="github-runner", umask=0o022, check=True)

If the block raises, the key and the ciphertext are deleted and no marker is left.

The receiver reads the delivery directory's file system type from the mount table, :class:`MountTable`, because
``os.statvfs`` has no ``f_type``.
"""

import fcntl
import os
from contextlib import contextmanager
from logging import getLogger
from os import path as osp
from time import monotonic, sleep
from typing import Iterator, List, Optional, Tuple

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from infrahouse_core.registration_token_delivery.exceptions import (
    IHAlreadyRegistered,
    IHTokenDeliveryFailed,
    IHTokenDeliveryTimeout,
    IHUnsafeDeliveryStorage,
)
from infrahouse_core.registration_token_delivery.protocol import (
    CIPHERTEXT_FILE,
    DELIVERY_DIR,
    DELIVERY_FS_TYPE,
    KEY_FILE,
    LOCK_FILE,
    LOCK_WAIT_SECONDS,
    MARKER_FILE,
    MAX_KEY_BITS,
    DeliveryProtocol,
)

LOG = getLogger(__name__)

#: How long the receiver waits for a delivery by default, in seconds.
DEFAULT_WAIT_SECONDS = 300
#: How often the receiver checks for the ciphertext, in seconds.
DEFAULT_POLL_SECONDS = 5
#: The mount table the receiver reads the delivery directory's file system from.
MOUNTS_FILE = "/proc/self/mounts"


class RegistrationTokenReceiver:
    """
    Receive the registration token delivered over SSM, on the instance.

    :param wait_seconds: How long to wait for the ciphertext.
    :type wait_seconds: float
    :param poll_seconds: How often to check for it.
    :type poll_seconds: float
    :param delivery_dir: The delivery directory. Only tests change it.
    :type delivery_dir: str
    :param lock_file: The lock file. Only tests change it.
    :type lock_file: str
    :param mounts_file: The mount table. Only tests change it.
    :type mounts_file: str
    """

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        wait_seconds: float = DEFAULT_WAIT_SECONDS,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        delivery_dir: str = DELIVERY_DIR,
        lock_file: str = LOCK_FILE,
        mounts_file: str = MOUNTS_FILE,
    ):
        if wait_seconds < 0 or poll_seconds <= 0:
            raise ValueError("wait_seconds must be zero or more, and poll_seconds more than zero.")
        self._wait_seconds = wait_seconds
        self._poll_seconds = poll_seconds
        self._delivery_dir = delivery_dir
        self._lock_file = lock_file
        self._mount_table = MountTable(mounts_file)

    @property
    def is_registered(self) -> bool:
        """
        :return: True when the marker exists: the runner registered with a delivered token.
        :rtype: bool
        """
        return osp.exists(self._marker)

    @contextmanager
    def registration_token(self) -> Iterator[str]:
        """
        Wait for the delivery and yield the decrypted token, under the delivery lock.

        Past the first two checks (root, not registered yet), every exit deletes the key and the ciphertext: success,
        a timeout, a directory that isn't a ramfs, a failed decryption, or the block raising. The marker is created
        only when the block completes without an exception.

        :return: A context manager that yields the token.
        :rtype: Iterator[str]
        :raise IHTokenDeliveryFailed: when not running as root, the lock can't be taken, or the ciphertext doesn't
            decrypt to a token.
        :raise IHAlreadyRegistered: when the marker exists already.
        :raise IHTokenDeliveryTimeout: when no ciphertext arrives in ``wait_seconds``.
        :raise IHUnsafeDeliveryStorage: when the delivery directory isn't a ramfs.
        """
        if os.geteuid() != 0:
            raise IHTokenDeliveryFailed("Receiving the registration token needs root: only root can read the key.")
        if self.is_registered:
            raise IHAlreadyRegistered(f"{self._marker} exists: the runner is registered already.")

        try:
            # Without the lock: the sender's commands need it to deliver.
            self._wait_for_ciphertext()
        except IHTokenDeliveryTimeout:
            with self._lock():
                self._delete_delivery()
            raise

        with self._lock():
            try:
                self._ensure_ramfs()
                token = self._decrypt()
                yield token
                self._mark_registered()
            finally:
                self._delete_delivery()

    @property
    def _ciphertext(self) -> str:
        return osp.join(self._delivery_dir, CIPHERTEXT_FILE)

    @property
    def _key(self) -> str:
        return osp.join(self._delivery_dir, KEY_FILE)

    @property
    def _marker(self) -> str:
        return osp.join(self._delivery_dir, MARKER_FILE)

    def _decrypt(self) -> str:
        """
        Decrypt the ciphertext with the instance's key.

        :return: The token.
        :rtype: str
        :raise IHTokenDeliveryFailed: when the key or the ciphertext can't be read, or the ciphertext doesn't decrypt
            to a token. The message never holds the ciphertext or the plaintext.
        """
        try:
            with open(self._key, "rb") as key_file:
                private_key = load_pem_private_key(key_file.read(), password=None)
            with open(self._ciphertext, "rb") as ciphertext_file:
                ciphertext = ciphertext_file.read(MAX_KEY_BITS // 8 + 1)
        except (OSError, ValueError, TypeError) as err:
            raise IHTokenDeliveryFailed(f"Can't read the delivery: {type(err).__name__}.") from None
        if not isinstance(private_key, rsa.RSAPrivateKey):
            raise IHTokenDeliveryFailed("The delivery key isn't an RSA key.")

        try:
            plaintext = private_key.decrypt(ciphertext, DeliveryProtocol.oaep_padding())
            token = plaintext.decode("ascii")
        except (ValueError, UnicodeDecodeError):
            # Not chained, so that no traceback carries the plaintext.
            raise IHTokenDeliveryFailed("The delivered ciphertext doesn't decrypt to a registration token.") from None
        if not token or not token.isprintable() or any(character.isspace() for character in token):
            raise IHTokenDeliveryFailed("The delivered ciphertext doesn't decrypt to a registration token.")
        return token

    def _delete_delivery(self) -> None:
        """
        Delete the key and the ciphertext, and their temporary files, if they exist.
        """
        for name in (KEY_FILE, CIPHERTEXT_FILE):
            for candidate in (name, f"{name}.tmp"):
                try:
                    os.unlink(osp.join(self._delivery_dir, candidate))
                except FileNotFoundError:
                    pass

    def _ensure_ramfs(self) -> None:
        """
        Check that the delivery directory is on a ramfs.

        :raise IHUnsafeDeliveryStorage: when it isn't.
        """
        fs_type = self._mount_table.filesystem_type(self._delivery_dir)
        if fs_type != DELIVERY_FS_TYPE:
            raise IHUnsafeDeliveryStorage(
                f"{self._delivery_dir} is {fs_type}, not {DELIVERY_FS_TYPE}: refusing to use the key there."
            )

    @contextmanager
    def _lock(self) -> Iterator[None]:
        """
        Hold the delivery lock, which the sender's commands take too (``flock``).

        :raise IHTokenDeliveryFailed: when the lock isn't free within the protocol's lock wait.
        """
        descriptor = os.open(self._lock_file, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            deadline = monotonic() + LOCK_WAIT_SECONDS
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if monotonic() >= deadline:
                        raise IHTokenDeliveryFailed(
                            f"{self._lock_file} is still locked after {LOCK_WAIT_SECONDS} seconds."
                        ) from None
                    sleep(0.1)
            yield
        finally:
            os.close(descriptor)

    def _mark_registered(self) -> None:
        """
        Create the marker.
        """
        descriptor = os.open(self._marker, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(descriptor)
        LOG.info("Registered with the delivered token; created %s.", self._marker)

    def _wait_for_ciphertext(self) -> None:
        """
        Wait until the ciphertext exists and isn't empty.

        :raise IHTokenDeliveryTimeout: when it doesn't within ``wait_seconds``.
        """
        deadline = monotonic() + self._wait_seconds
        while True:
            try:
                if os.stat(self._ciphertext).st_size > 0:
                    return
            except FileNotFoundError:
                pass
            if monotonic() >= deadline:
                raise IHTokenDeliveryTimeout(
                    f"No registration token was delivered to {self._ciphertext} in {self._wait_seconds} seconds."
                )
            LOG.info("Waiting for the registration token in %s.", self._ciphertext)
            sleep(self._poll_seconds)


class MountTable:  # pylint: disable=too-few-public-methods
    """
    The mount table, in ``/proc/mounts`` format: which file system a path is on.

    :param mounts_file: The mount table. Only tests change it.
    :type mounts_file: str
    """

    def __init__(self, mounts_file: str = MOUNTS_FILE):
        self._mounts_file = mounts_file

    def filesystem_type(self, path: str) -> Optional[str]:
        """
        Return the type of the file system a path is on.

        The path's mount is the mount table's longest mount point that contains it; of several mounts on the same
        mount point, the last one, which is on top. The table is read on every call.

        :param path: The path.
        :type path: str
        :return: The file system type, or None when no mount contains the path.
        :rtype: str
        """
        real_path = osp.realpath(path)
        best_length = -1
        best_type: Optional[str] = None
        for mount_point, fs_type in self._read_mounts():
            contains = real_path == mount_point or real_path.startswith(mount_point.rstrip("/") + "/")
            if contains and len(mount_point) >= best_length:
                best_length, best_type = len(mount_point), fs_type
        return best_type

    def _read_mounts(self) -> List[Tuple[str, str]]:
        """
        Read the mount points and file system types from the mount table.

        :return: ``(mount point, file system type)`` in the table's order.
        :rtype: list
        """
        mounts = []
        with open(self._mounts_file, encoding="utf-8") as table:
            for line in table:
                fields = line.split()
                if len(fields) >= 3:
                    mounts.append((self._unescape(fields[1]), fields[2]))
        return mounts

    @staticmethod
    def _unescape(field: str) -> str:
        """
        Undo the mount table's octal escapes (``\\040`` for a space, for example).

        :param field: The field.
        :type field: str
        :return: The unescaped field.
        :rtype: str
        """
        result = []
        index = 0
        while index < len(field):
            escape = field[index + 1 : index + 4]
            if field[index] == "\\" and len(escape) == 3 and all(character in "01234567" for character in escape):
                result.append(chr(int(escape, 8)))
                index += 4
            else:
                result.append(field[index])
                index += 1
        return "".join(result)
