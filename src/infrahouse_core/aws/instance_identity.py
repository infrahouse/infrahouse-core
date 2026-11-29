"""
Verify an EC2 instance identity document with its RSA-2048 PKCS#7 signature.

An instance reads its identity document and the signature from IMDS:
``/latest/dynamic/instance-identity/document`` and ``/latest/dynamic/instance-identity/rsa2048``. AWS signs the
document with a key per region. Its certificate for each region ships with this package
(``instance_identity_certificates.pem``, from the EC2 User Guide's "AWS public certificates for instance identity
document signatures" page). See https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/verify-iid.html.

:class:`InstanceIdentityCertificates` holds the certificates by region: the bundle by default, or PEMs the caller
passes. :meth:`InstanceIdentity.verify` checks the signature against the certificate of the region the caller
expects, and then that the document names the instance, account and region the caller expects. Only a certificate
from :class:`InstanceIdentityCertificates` is trusted: certificates embedded in the signature are ignored. A region
that isn't in the bundle, or whose certificate isn't valid now, fails verification.

:class:`InstanceIdentity` has no accessor to the document: its content is available only as what
:meth:`InstanceIdentity.verify` returns, after every check passed.
"""

import hmac
import json
import re
from datetime import datetime, timezone
from functools import cache
from importlib.resources import files
from logging import getLogger
from types import MappingProxyType
from typing import Dict, List, Mapping, Optional

from asn1crypto import cms
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from infrahouse_core.aws.exceptions import (
    IHIdentityCertificateExpired,
    IHInstanceIdentityInvalid,
    IHUnknownRegion,
)

LOG = getLogger(__name__)

CERTIFICATES_RESOURCE = "instance_identity_certificates.pem"

# The digests a signature may use. SHA-1 isn't accepted.
_DIGESTS = {
    "sha224": hashes.SHA224,
    "sha256": hashes.SHA256,
    "sha384": hashes.SHA384,
    "sha512": hashes.SHA512,
}
_REGION_LINE = re.compile(r"^# region: (?P<region>[a-z0-9-]+)$")
_PEM_BEGIN = "-----BEGIN CERTIFICATE-----"
_PEM_END = "-----END CERTIFICATE-----"


class InstanceIdentityCertificates:
    """
    AWS's RSA-2048 certificates for instance identity documents, by region.

    By default, the bundle that ships with the package (:data:`CERTIFICATES_RESOURCE`), which is read and parsed once
    per process.

    :param certificates: PEM certificates by region, instead of the bundle that ships with the package.
    :type certificates: Mapping[str, str]
    """

    def __init__(self, certificates: Optional[Mapping[str, str]] = None):
        pems = self._bundled_pems() if certificates is None else certificates
        self._pems: Mapping[str, str] = MappingProxyType(dict(pems))

    @property
    def regions(self) -> List[str]:
        """
        :return: The regions that have a certificate, sorted.
        :rtype: list
        """
        return sorted(self._pems)

    def certificate(self, region: str) -> x509.Certificate:
        """
        Return AWS's RSA-2048 certificate for instance identity documents of a region.

        :param region: The AWS region, for example ``us-west-2``.
        :type region: str
        :return: The region's certificate.
        :rtype: cryptography.x509.Certificate
        :raise IHUnknownRegion: when there is no certificate for the region.
        :raise IHIdentityCertificateExpired: when the region's certificate isn't valid now.
        """
        try:
            pem = self._pems[region]
        except KeyError as err:
            raise IHUnknownRegion(
                f"No instance identity certificate for region {region!r}: can't verify an identity document from it. "
                f"Add the region's RSA-2048 certificate to infrahouse_core/aws/{CERTIFICATES_RESOURCE}."
            ) from err

        certificate = x509.load_pem_x509_certificate(pem.encode())
        now = datetime.now(timezone.utc)
        if not certificate.not_valid_before_utc <= now <= certificate.not_valid_after_utc:
            raise IHIdentityCertificateExpired(
                f"The instance identity certificate for region {region!r} is valid from "
                f"{certificate.not_valid_before_utc} to {certificate.not_valid_after_utc}, not now."
            )
        return certificate

    @classmethod
    def parse(cls, text: str) -> "InstanceIdentityCertificates":
        """
        Parse a certificate bundle in the format of ``instance_identity_certificates.pem``.

        Each certificate follows a ``# region: <name>`` line. Other comment lines and blank lines are ignored.

        :param text: The bundle's text.
        :type text: str
        :return: The bundle's certificates.
        :rtype: InstanceIdentityCertificates
        :raise ValueError: when the bundle is malformed: a certificate without a region line, a region twice, or a
            region line without a certificate.
        """
        return cls(cls._parse_pems(text))

    @staticmethod
    @cache
    def _bundled_pems() -> Mapping[str, str]:
        """
        Read the certificate bundle that ships with the package, once per process.

        :return: PEM certificates by region, read-only.
        :rtype: Mapping[str, str]
        :raise ValueError: when the bundle is malformed.
        """
        text = files("infrahouse_core.aws").joinpath(CERTIFICATES_RESOURCE).read_text(encoding="ascii")
        return MappingProxyType(InstanceIdentityCertificates._parse_pems(text))

    @staticmethod
    def _parse_pems(text: str) -> Dict[str, str]:
        """
        Parse a certificate bundle into PEM certificates by region.

        :param text: The bundle's text.
        :type text: str
        :return: PEM certificates by region.
        :rtype: dict
        :raise ValueError: when the bundle is malformed.
        """
        certificates: Dict[str, str] = {}
        region: Optional[str] = None
        pem_lines: Optional[list] = None
        for number, line in enumerate(text.splitlines(), start=1):
            if pem_lines is not None:
                pem_lines.append(line)
                if line == _PEM_END:
                    certificates[region] = "\n".join(pem_lines) + "\n"
                    region, pem_lines = None, None
                continue

            match = _REGION_LINE.match(line)
            if match:
                if region is not None:
                    raise ValueError(f"Line {number}: region {region!r} has no certificate.")
                region = match.group("region")
                if region in certificates:
                    raise ValueError(f"Line {number}: region {region!r} appears twice.")
            elif line == _PEM_BEGIN:
                if region is None:
                    raise ValueError(f"Line {number}: a certificate without a region line.")
                pem_lines = [line]
            elif line and not line.startswith("#"):
                raise ValueError(f"Line {number}: unexpected text outside a certificate.")

        if region is not None or pem_lines is not None:
            raise ValueError(f"Region {region!r} has no complete certificate.")
        return certificates


class InstanceIdentity:  # pylint: disable=too-few-public-methods
    """
    An EC2 instance identity document and its RSA-2048 PKCS#7 signature, as an instance read them from IMDS.

    Nothing here returns the document's content except :meth:`verify`, after the signature and the instance, account
    and region it names are checked.

    :param document: The document as IMDS returns it (``/latest/dynamic/instance-identity/document``).
    :type document: bytes
    :param signature: The DER of the PKCS#7 signature: IMDS's ``/latest/dynamic/instance-identity/rsa2048``,
        base64-decoded.
    :type signature: bytes
    :param certificates: The certificates to verify the signature with. By default, the bundle that ships with the
        package.
    :type certificates: InstanceIdentityCertificates
    """

    def __init__(self, document: bytes, signature: bytes, certificates: Optional[InstanceIdentityCertificates] = None):
        self._document = document
        self._signature = signature
        self._certificates = InstanceIdentityCertificates() if certificates is None else certificates

    def verify(self, *, instance_id: str, account_id: str, region: str) -> dict:
        """
        Verify the document's signature and the instance, account and region it names.

        :param instance_id: The instance the document must be for.
        :type instance_id: str
        :param account_id: The AWS account the instance must be in.
        :type account_id: str
        :param region: The region the instance must be in. Its certificate verifies the signature.
        :type region: str
        :return: The verified document.
        :rtype: dict
        :raise IHUnknownRegion: when there is no certificate for ``region``.
        :raise IHIdentityCertificateExpired: when the certificate for ``region`` isn't valid now.
        :raise IHInstanceIdentityInvalid: when the signature doesn't verify, or the document names another instance,
            account or region.
        """
        certificate = self._certificates.certificate(region)
        signed_content = self._verify_pkcs7(certificate)
        identity = self._parse_document(signed_content)

        if signed_content is not self._document and self._parse_document(self._document) != identity:
            raise IHInstanceIdentityInvalid("The identity document differs from the content its signature covers.")

        for field, expected in (("instanceId", instance_id), ("accountId", account_id), ("region", region)):
            if identity.get(field) != expected:
                raise IHInstanceIdentityInvalid(
                    f"The identity document's {field} is {identity.get(field)!r}, expected {expected!r}."
                )
        return identity

    @staticmethod
    def _digest_algorithm(signer_info: cms.SignerInfo) -> hashes.HashAlgorithm:
        """
        Return the signer's digest algorithm, after checking that the signature is RSASSA-PKCS1-v1_5 with it.

        :param signer_info: The signer.
        :type signer_info: asn1crypto.cms.SignerInfo
        :return: The digest algorithm.
        :rtype: cryptography.hazmat.primitives.hashes.HashAlgorithm
        :raise IHInstanceIdentityInvalid: for another digest or signature algorithm, or when the two disagree.
        """
        digest_name = signer_info["digest_algorithm"]["algorithm"].native
        if digest_name not in _DIGESTS:
            raise IHInstanceIdentityInvalid(f"Unsupported signature digest {digest_name!r}.")

        signature_algorithm = signer_info["signature_algorithm"]
        if signature_algorithm.signature_algo != "rsassa_pkcs1v15":
            raise IHInstanceIdentityInvalid(f"Unsupported signature algorithm {signature_algorithm.signature_algo!r}.")
        # Either plain rsaEncryption, or an algorithm that names its digest too, such as sha256WithRSAEncryption.
        if (
            signature_algorithm["algorithm"].native != "rsassa_pkcs1v15"
            and signature_algorithm.hash_algo != digest_name
        ):
            raise IHInstanceIdentityInvalid("The signature algorithm's digest differs from the signer's digest.")
        return _DIGESTS[digest_name]()

    @staticmethod
    def _parse_document(content: bytes) -> dict:
        """
        Parse an identity document.

        :param content: The document's JSON.
        :type content: bytes
        :return: The document.
        :rtype: dict
        :raise IHInstanceIdentityInvalid: when it isn't a JSON object.
        """
        try:
            identity = json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            raise IHInstanceIdentityInvalid(f"The identity document isn't JSON: {err}") from err
        if not isinstance(identity, dict):
            raise IHInstanceIdentityInvalid("The identity document isn't a JSON object.")
        return identity

    @staticmethod
    def _signed_bytes(signer_info: cms.SignerInfo, content: bytes, digest_algorithm: hashes.HashAlgorithm) -> bytes:
        """
        Return the bytes the signer's signature covers.

        :param signer_info: The signer.
        :type signer_info: asn1crypto.cms.SignerInfo
        :param content: The signed content.
        :type content: bytes
        :param digest_algorithm: The signer's digest algorithm.
        :type digest_algorithm: cryptography.hazmat.primitives.hashes.HashAlgorithm
        :return: The content, or the DER of the signed attributes as a SET OF (RFC 5652, section 5.4).
        :rtype: bytes
        :raise IHInstanceIdentityInvalid: when the signed attributes don't have exactly one ``message-digest`` and one
            ``content-type`` of ``data``, or the message digest doesn't match the content.
        """
        signed_attrs = signer_info["signed_attrs"]
        if not signed_attrs:
            return content

        values: Dict[str, list] = {}
        for attribute in signed_attrs:
            values.setdefault(attribute["type"].native, []).extend(attribute["values"])

        content_types = values.get("content_type", [])
        if len(content_types) != 1 or content_types[0].native != "data":
            raise IHInstanceIdentityInvalid("The signed attributes need exactly one content-type, of data.")

        message_digests = values.get("message_digest", [])
        if len(message_digests) != 1:
            raise IHInstanceIdentityInvalid("The signed attributes need exactly one message-digest.")
        digest = hashes.Hash(digest_algorithm)
        digest.update(content)
        if not hmac.compare_digest(digest.finalize(), message_digests[0].native):
            raise IHInstanceIdentityInvalid("The signed message digest doesn't match the identity document.")

        # The signature covers the attributes' DER with the universal SET tag, not the [0] IMPLICIT tag they carry.
        return b"\x31" + signed_attrs.dump()[1:]

    def _verify_pkcs7(self, certificate: x509.Certificate) -> bytes:
        """
        Verify the PKCS#7 SignedData signature with a certificate's key.

        The signature has exactly one signer, RSASSA-PKCS1-v1_5 with SHA-224, 256, 384 or 512. With signed attributes,
        the ``message-digest`` attribute must match the content, and the signature covers the attributes. Without
        them, the signature covers the content.

        :param certificate: The certificate whose key must have made the signature.
        :type certificate: cryptography.x509.Certificate
        :return: The signed content: the embedded content, or the document itself when the signature is detached.
        :rtype: bytes
        :raise IHInstanceIdentityInvalid: when the signature is malformed or doesn't verify.
        """
        try:
            content_info = cms.ContentInfo.load(self._signature, strict=True)
            if content_info["content_type"].native != "signed_data":
                raise IHInstanceIdentityInvalid("The signature isn't PKCS#7 SignedData.")
            signed_data = content_info["content"]
            signer_infos = signed_data["signer_infos"]
            if len(signer_infos) != 1:
                raise IHInstanceIdentityInvalid(f"The signature has {len(signer_infos)} signers, expected one.")
            signer_info = signer_infos[0]

            embedded = signed_data["encap_content_info"]["content"]
            content = self._document if embedded.native is None else embedded.native
            if not isinstance(content, bytes):
                raise IHInstanceIdentityInvalid("The signed content isn't data.")

            digest_algorithm = self._digest_algorithm(signer_info)
            signed_bytes = self._signed_bytes(signer_info, content, digest_algorithm)
            signature_value = signer_info["signature"].native
        except (ValueError, TypeError, KeyError) as err:
            raise IHInstanceIdentityInvalid(f"The signature isn't valid PKCS#7: {err}") from err

        public_key = certificate.public_key()
        if not isinstance(public_key, rsa.RSAPublicKey):
            raise IHInstanceIdentityInvalid("The region's certificate doesn't have an RSA key.")
        try:
            public_key.verify(signature_value, signed_bytes, padding.PKCS1v15(), digest_algorithm)
        except InvalidSignature as err:
            raise IHInstanceIdentityInvalid("The identity document's signature doesn't verify.") from err
        return content
