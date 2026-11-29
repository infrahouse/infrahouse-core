"""
The sender's half of the registration token delivery: the pool's registration Lambda.

:class:`RegistrationTokenSender` runs the protocol's two commands on a new instance through SSM. The first returns the
instance's public key with its signed identity document; the sender accepts the key only if AWS's signature verifies
and the document names the expected instance, account and region. The second writes the token, encrypted to that
key with RSA-OAEP. Neither the token nor the ciphertext is ever logged.

Between the two, the caller must check that the instance is still waiting in a launch lifecycle hook
(:func:`ensure_pending_wait`) and that GitHub doesn't list its runner yet, and only then mint the token. A job runs
on a runner only after it is ``InService``, so an instance that is still ``*Pending:Wait`` has run nothing
untrusted, and only it can read its identity document and signature.

Typical use, in the registration Lambda::

    sender = RegistrationTokenSender(EC2Instance(instance_id, session=session), account_id, region)
    public_key = sender.request_key(send_timeout=240)
    ensure_pending_wait(asg_instance.lifecycle_state)
    # ... check that GitHub doesn't list the runner, then mint the token ...
    sender.deliver(public_key, token)
"""

import base64
import binascii
from logging import getLogger
from typing import Dict, Mapping, Optional, Tuple

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import load_der_public_key

from infrahouse_core.aws.ec2_instance import EC2Instance
from infrahouse_core.aws.exceptions import IHInstanceIdentityException
from infrahouse_core.aws.instance_identity import (
    get_identity_certificate,
    verify_instance_identity,
)
from infrahouse_core.registration_token_delivery.exceptions import (
    IHAlreadyRegistered,
    IHTokenDeliveryFailed,
    IHTokenDeliveryRejected,
)
from infrahouse_core.registration_token_delivery.protocol import (
    EXIT_REGISTERED,
    MAX_KEY_BITS,
    MIN_KEY_BITS,
    REPLY_FIELDS,
    ciphertext_delivery_command,
    is_base64,
    key_request_command,
    oaep_padding,
)

LOG = getLogger(__name__)

#: The lifecycle states in which an instance may get a registration token: waiting in a launch lifecycle hook,
#: into the pool or into the warm pool.
PENDING_WAIT_STATES = ("Pending:Wait", "Warmed:Pending:Wait")


def ensure_pending_wait(lifecycle_state: str) -> None:
    """
    Check that an instance is waiting in a launch lifecycle hook, and so has run no job yet.

    :param lifecycle_state: The instance's Auto Scaling lifecycle state.
    :type lifecycle_state: str
    :raise IHTokenDeliveryRejected: when the state isn't one of :data:`PENDING_WAIT_STATES`.
    """
    if lifecycle_state not in PENDING_WAIT_STATES:
        raise IHTokenDeliveryRejected(
            f"The instance is {lifecycle_state}, not in {' or '.join(PENDING_WAIT_STATES)}: it gets no token."
        )


class RegistrationTokenSender:
    """
    Deliver a registration token to one instance over SSM.

    :param instance: The instance. Its ``execute_command()`` runs the commands.
    :type instance: EC2Instance
    :param account_id: The AWS account the instance must be in.
    :type account_id: str
    :param region: The region the instance must be in, normally the sender's own.
    :type region: str
    :param certificates: PEM certificates by region, instead of the bundle that ships with infrahouse-core.
    :type certificates: Mapping[str, str]
    """

    def __init__(
        self,
        instance: EC2Instance,
        account_id: str,
        region: str,
        certificates: Optional[Mapping[str, str]] = None,
    ):
        self._instance = instance
        self._account_id = account_id
        self._region = region
        self._certificates = certificates

    def deliver(
        self, public_key: rsa.RSAPublicKey, token: str, send_timeout: int = 60, execution_timeout: int = 60
    ) -> None:
        """
        Encrypt the token to the instance's key and write it to the instance.

        :param public_key: The key :meth:`request_key` returned.
        :type public_key: cryptography.hazmat.primitives.asymmetric.rsa.RSAPublicKey
        :param token: The registration token.
        :type token: str
        :param send_timeout: Time in seconds to attempt to send the command.
        :type send_timeout: int
        :param execution_timeout: Time in seconds to wait for the command to complete.
        :type execution_timeout: int
        :raise IHAlreadyRegistered: when the instance has the marker.
        :raise IHTokenDeliveryFailed: when the command fails.
        :raise ValueError: when the token is empty.
        """
        if not token:
            raise ValueError("The registration token is empty.")
        ciphertext = public_key.encrypt(token.encode("utf-8"), oaep_padding())
        exit_code, _, stderr = self._instance.execute_command(
            ciphertext_delivery_command(ciphertext), send_timeout=send_timeout, execution_timeout=execution_timeout
        )
        self._check_exit_code("The token delivery", exit_code, stderr)
        LOG.info("Delivered the encrypted registration token to %s.", self._instance.instance_id)

    def request_key(self, send_timeout: int = 240, execution_timeout: int = 60) -> rsa.RSAPublicKey:
        """
        Have the instance make its key, and verify the reply.

        :param send_timeout: Time in seconds to attempt to send the command. The instance's SSM agent may not be
            online yet when the launch lifecycle hook fires.
        :type send_timeout: int
        :param execution_timeout: Time in seconds to wait for the command to complete.
        :type execution_timeout: int
        :return: The instance's public key, after its identity document is verified.
        :rtype: cryptography.hazmat.primitives.asymmetric.rsa.RSAPublicKey
        :raise IHAlreadyRegistered: when the instance has the marker.
        :raise IHTokenDeliveryFailed: when the command fails.
        :raise IHTokenDeliveryRejected: when there is no certificate for the region (checked before the command is
            sent), the reply is malformed, its identity document or signature doesn't verify, the document names
            another instance, account or region, or the key isn't acceptable.
        """
        try:
            get_identity_certificate(self._region, certificates=self._certificates)
        except IHInstanceIdentityException as err:
            raise IHTokenDeliveryRejected(f"{self._instance.instance_id} gets no token: {err}") from err

        exit_code, stdout, stderr = self._instance.execute_command(
            key_request_command(), send_timeout=send_timeout, execution_timeout=execution_timeout
        )
        self._check_exit_code("The key request", exit_code, stderr)
        return self.verify_reply(stdout)

    def verify_reply(self, reply: str) -> rsa.RSAPublicKey:
        """
        Verify the key request's output.

        :param reply: The command's standard output.
        :type reply: str
        :return: The instance's public key.
        :rtype: cryptography.hazmat.primitives.asymmetric.rsa.RSAPublicKey
        :raise IHTokenDeliveryRejected: when the reply fails a check, or there is no certificate for the region.
        """
        fields = _parse_reply(reply)
        try:
            identity = verify_instance_identity(
                fields["document"],
                fields["rsa2048"],
                instance_id=self._instance.instance_id,
                account_id=self._account_id,
                region=self._region,
                certificates=self._certificates,
            )
        except IHInstanceIdentityException as err:
            raise IHTokenDeliveryRejected(f"{self._instance.instance_id}'s reply is rejected: {err}") from err

        public_key = _load_public_key(fields["key"])
        LOG.info(
            "%s's identity document verifies (%s, %s); its key is RSA %d.",
            identity["instanceId"],
            identity["accountId"],
            identity["region"],
            public_key.key_size,
        )
        return public_key

    def _check_exit_code(self, what: str, exit_code: int, stderr: str) -> None:
        """
        Turn a command's exit code into an exception.

        :param what: The command, for the message.
        :type what: str
        :param exit_code: The command's exit code.
        :type exit_code: int
        :param stderr: The command's standard error, which holds nothing secret.
        :type stderr: str
        :raise IHAlreadyRegistered: when the instance has the marker.
        :raise IHTokenDeliveryFailed: on any other non-zero exit code.
        """
        if exit_code == EXIT_REGISTERED:
            raise IHAlreadyRegistered(f"{self._instance.instance_id} is registered already: {what.lower()} refused.")
        if exit_code != 0:
            raise IHTokenDeliveryFailed(
                f"{what} failed on {self._instance.instance_id} with exit code {exit_code}: {stderr.strip()}"
            )


def _load_public_key(der: bytes) -> rsa.RSAPublicKey:
    """
    Load the instance's public key and check it.

    :param der: The DER of the SubjectPublicKeyInfo.
    :type der: bytes
    :return: The key.
    :rtype: cryptography.hazmat.primitives.asymmetric.rsa.RSAPublicKey
    :raise IHTokenDeliveryRejected: when it isn't an RSA key of :data:`MIN_KEY_BITS` to :data:`MAX_KEY_BITS` bits.
    """
    try:
        public_key = load_der_public_key(der)
    except ValueError as err:
        raise IHTokenDeliveryRejected(f"The instance's key isn't a public key: {err}") from err
    if not isinstance(public_key, rsa.RSAPublicKey):
        raise IHTokenDeliveryRejected(f"The instance's key is {type(public_key).__name__}, not RSA.")
    if not MIN_KEY_BITS <= public_key.key_size <= MAX_KEY_BITS:
        raise IHTokenDeliveryRejected(
            f"The instance's key has {public_key.key_size} bits, not {MIN_KEY_BITS} to {MAX_KEY_BITS}."
        )
    return public_key


def _parse_reply(reply: str) -> Dict[str, bytes]:
    """
    Parse the key request's output: one ``<name>=<base64>`` line for each of :data:`REPLY_FIELDS`.

    :param reply: The output.
    :type reply: str
    :return: The decoded fields.
    :rtype: dict
    :raise IHTokenDeliveryRejected: when a field is missing, repeated, unknown or not base64.
    """
    fields: Dict[str, bytes] = {}
    for line in reply.splitlines():
        if not line.strip():
            continue
        name, value = _split_line(line)
        if name not in REPLY_FIELDS:
            raise IHTokenDeliveryRejected(f"The instance's reply has an unknown field {name!r}.")
        if name in fields:
            raise IHTokenDeliveryRejected(f"The instance's reply has {name!r} twice.")
        if not is_base64(value):
            raise IHTokenDeliveryRejected(f"The instance's {name!r} isn't base64.")
        try:
            fields[name] = base64.b64decode(value, validate=True)
        except binascii.Error as err:
            raise IHTokenDeliveryRejected(f"The instance's {name!r} isn't base64: {err}") from err

    missing = [name for name in REPLY_FIELDS if name not in fields]
    if missing:
        raise IHTokenDeliveryRejected(f"The instance's reply has no {', '.join(missing)}.")
    return fields


def _split_line(line: str) -> Tuple[str, str]:
    """
    Split a reply line into its name and value.

    :param line: The line.
    :type line: str
    :return: The name and the value.
    :rtype: tuple
    :raise IHTokenDeliveryRejected: when the line has no ``=``.
    """
    name, separator, value = line.strip().partition("=")
    if not separator:
        raise IHTokenDeliveryRejected("The instance's reply has a line without a field name.")
    return name, value
