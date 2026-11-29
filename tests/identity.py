"""
Test helpers: an identity "CA" that signs EC2 instance identity documents the way AWS does (PKCS#7 SignedData), and
documents shaped like IMDS's.
"""

import base64
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import NameOID

INSTANCE_ID = "i-0123456789abcdef0"
ACCOUNT_ID = "123456789012"
REGION = "us-west-2"


@dataclass
class IdentitySigner:
    """A key and its self-signed certificate, standing in for AWS's key for a region."""

    key: rsa.RSAPrivateKey
    certificate: x509.Certificate

    @classmethod
    def generate(
        cls, common_name: str = "Test identity signer", not_before: Optional[datetime] = None, days: int = 30
    ) -> "IdentitySigner":
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
        start = not_before or datetime.now(timezone.utc) - timedelta(days=1)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(start)
            .not_valid_after(start + timedelta(days=days))
            .sign(key, hashes.SHA256())
        )
        return cls(key=key, certificate=certificate)

    @property
    def pem(self) -> str:
        return self.certificate.public_bytes(serialization.Encoding.PEM).decode()

    def sign(
        self,
        document: bytes,
        options: Optional[List[pkcs7.PKCS7Options]] = None,
        digest: hashes.HashAlgorithm = None,
    ) -> bytes:
        """Return the DER of a PKCS#7 signature over the document, with the document embedded by default."""
        return (
            pkcs7.PKCS7SignatureBuilder()
            .set_data(document)
            .add_signer(self.certificate, self.key, digest or hashes.SHA256())
            .sign(serialization.Encoding.DER, (options or []) + [pkcs7.PKCS7Options.Binary])
        )


def make_document(instance_id: str = INSTANCE_ID, account_id: str = ACCOUNT_ID, region: str = REGION, **extra) -> bytes:
    """An identity document laid out as IMDS returns it."""
    fields = {
        "accountId": account_id,
        "architecture": "x86_64",
        "availabilityZone": f"{region}a",
        "billingProducts": None,
        "devpayProductCodes": None,
        "marketplaceProductCodes": None,
        "imageId": "ami-0123456789abcdef0",
        "instanceId": instance_id,
        "instanceType": "t3a.medium",
        "kernelId": None,
        "pendingTime": "2026-11-28T23:00:00Z",
        "privateIp": "10.1.2.3",
        "ramdiskId": None,
        "region": region,
        "version": "2017-09-30",
    }
    fields.update(extra)
    return json.dumps(fields, indent=2, separators=(",", " : ")).encode()


def imds_base64(data: bytes) -> str:
    """Base64 wrapped at 64 characters, as IMDS returns the rsa2048 signature."""
    text = base64.b64encode(data).decode()
    return "\n".join(text[i : i + 64] for i in range(0, len(text), 64))
