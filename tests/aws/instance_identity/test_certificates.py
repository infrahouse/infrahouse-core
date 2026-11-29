"""
Tests for the certificate bundle that ships with the package, instance_identity_certificates.pem, and its parser.
"""

from datetime import datetime, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from infrahouse_core.aws.instance_identity import (
    get_identity_certificate,
    load_identity_certificates,
    parse_identity_certificates,
)
from tests.identity import IdentitySigner

# The regions InfraHouse runs pools in must be in the bundle.
REQUIRED_REGIONS = ["us-east-1", "us-east-2", "us-west-1", "us-west-2"]


def test_bundle_has_the_us_regions():
    certificates = load_identity_certificates()
    for region in REQUIRED_REGIONS:
        assert region in certificates
    assert len(certificates) >= 30


@pytest.mark.parametrize("region", sorted(load_identity_certificates()))
def test_bundle_certificate(region):
    """
    Each certificate is a self-signed RSA-2048 certificate that verifies with its own key and is valid now. That it
    verifies also shows it was copied from the documentation without a mistake.
    """
    certificate = get_identity_certificate(region)
    public_key = certificate.public_key()
    assert isinstance(public_key, rsa.RSAPublicKey)
    assert public_key.key_size == 2048
    assert certificate.issuer == certificate.subject
    public_key.verify(
        certificate.signature,
        certificate.tbs_certificate_bytes,
        padding.PKCS1v15(),
        certificate.signature_hash_algorithm,
    )
    assert certificate.not_valid_before_utc <= datetime.now(timezone.utc) <= certificate.not_valid_after_utc


def test_us_west_2_is_awss():
    """Spot check one certificate against the documentation: us-west-2's serial number and validity."""
    certificate = get_identity_certificate("us-west-2")
    assert certificate.serial_number == 0xB64BDE5AD00924CC
    assert certificate.not_valid_after_utc.year == 2195


def _pem() -> str:
    return IdentitySigner.generate().pem


def test_parse_bundle():
    pem_a, pem_b = _pem(), _pem()
    text = f"# A comment\n\n# region: aa-east-1\n{pem_a}\n# region: bb-west-2\n{pem_b}"
    certificates = parse_identity_certificates(text)
    assert certificates == {"aa-east-1": pem_a, "bb-west-2": pem_b}
    x509.load_pem_x509_certificate(certificates["aa-east-1"].encode())


@pytest.mark.parametrize(
    "text, message",
    [
        ("{pem}", "without a region line"),
        ("# region: aa-east-1\n# region: bb-west-2\n{pem}", "has no certificate"),
        ("# region: aa-east-1\n{pem}# region: aa-east-1\n{pem}", "appears twice"),
        ("# region: aa-east-1\n", "no complete certificate"),
        ("# region: aa-east-1\n-----BEGIN CERTIFICATE-----\nMIIB\n", "no complete certificate"),
        ("stray text\n", "unexpected text"),
    ],
)
def test_parse_malformed_bundle(text, message):
    with pytest.raises(ValueError, match=message):
        parse_identity_certificates(text.format(pem=_pem()))
