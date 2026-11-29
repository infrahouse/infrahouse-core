"""
Deliver a GitHub Actions runner registration token to a new EC2 instance over SSM.

The pool's registration Lambda (the sender) gives each new instance its registration token without the token ever
being in an SSM parameter, an SSM output, a secret or a file:

1. :meth:`~infrahouse_core.registration_token_delivery.protocol.DeliveryProtocol.key_request_command` makes an RSA
   key on the instance, in a ramfs at ``/run/gha-registration``, and prints its public key with the instance identity
   document and AWS's signature of it.
2. :class:`~infrahouse_core.registration_token_delivery.sender.RegistrationTokenSender` verifies the signature against
   AWS's certificate for the region and checks that the document names the expected instance, account and region.
   The caller checks that the instance is still waiting in a launch lifecycle hook
   (:meth:`~infrahouse_core.registration_token_delivery.sender.RegistrationTokenSender.ensure_pending_wait`) and isn't
   on GitHub yet, then mints the token. The sender encrypts it, only to the key it verified, with RSA-OAEP (SHA-256)
   and writes the ciphertext with
   :meth:`~infrahouse_core.registration_token_delivery.protocol.DeliveryProtocol.ciphertext_delivery_command`.
3. On the instance, :class:`~infrahouse_core.registration_token_delivery.receiver.RegistrationTokenReceiver` decrypts
   the token in memory for the registration, deletes the key and the ciphertext, and leaves a marker after which the
   sender's commands refuse to deliver again.
"""

from infrahouse_core.registration_token_delivery.exceptions import (
    IHAlreadyRegistered,
    IHTokenDeliveryException,
    IHTokenDeliveryFailed,
    IHTokenDeliveryRejected,
    IHTokenDeliveryTimeout,
    IHUnsafeDeliveryStorage,
)
from infrahouse_core.registration_token_delivery.protocol import DeliveryProtocol
from infrahouse_core.registration_token_delivery.receiver import (
    MountTable,
    RegistrationTokenReceiver,
)
from infrahouse_core.registration_token_delivery.sender import (
    PENDING_WAIT_STATES,
    RegistrationTokenSender,
)

__all__ = [
    "DeliveryProtocol",
    "IHAlreadyRegistered",
    "IHTokenDeliveryException",
    "IHTokenDeliveryFailed",
    "IHTokenDeliveryRejected",
    "IHTokenDeliveryTimeout",
    "IHUnsafeDeliveryStorage",
    "MountTable",
    "PENDING_WAIT_STATES",
    "RegistrationTokenReceiver",
    "RegistrationTokenSender",
]
