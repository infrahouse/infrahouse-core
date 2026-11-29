"""
Tests for InstanceIdentityCertificates: the certificate bundle that ships with the package,
instance_identity_certificates.pem, its parser, and the validity check.
"""

from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from infrahouse_core.aws.exceptions import (
    IHIdentityCertificateExpired,
    IHUnknownRegion,
)
from infrahouse_core.aws.instance_identity import InstanceIdentityCertificates
from tests.identity import REGION, IdentitySigner

# The regions InfraHouse runs pools in must be in the bundle.
REQUIRED_REGIONS = ["us-east-1", "us-east-2", "us-west-1", "us-west-2"]


def test_bundle_has_the_us_regions():
    regions = InstanceIdentityCertificates().regions
    for region in REQUIRED_REGIONS:
        assert region in regions
    assert len(regions) >= 30


@pytest.mark.parametrize("region", InstanceIdentityCertificates().regions)
def test_bundle_certificate(region):
    """
    Each certificate is a self-signed RSA-2048 certificate that verifies with its own key and is valid now. That it
    verifies also shows it was copied from the documentation without a mistake.
    """
    certificate = InstanceIdentityCertificates().certificate(region)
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
    certificate = InstanceIdentityCertificates().certificate("us-west-2")
    assert certificate.serial_number == 0xB64BDE5AD00924CC
    assert certificate.not_valid_after_utc.year == 2195


def _pem() -> str:
    return IdentitySigner.generate().pem


def test_parse_bundle():
    pem_a, pem_b = _pem(), _pem()
    text = f"# A comment\n\n# region: aa-east-1\n{pem_a}\n# region: bb-west-2\n{pem_b}"
    certificates = InstanceIdentityCertificates.parse(text)
    assert certificates.regions == ["aa-east-1", "bb-west-2"]
    assert certificates.certificate("aa-east-1") == x509.load_pem_x509_certificate(pem_a.encode())
    assert certificates.certificate("bb-west-2") == x509.load_pem_x509_certificate(pem_b.encode())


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
        InstanceIdentityCertificates.parse(text.format(pem=_pem()))


def test_bundle_is_read_once():
    """The bundle that ships with the package is read and parsed once per process, not per instance."""
    # pylint: disable=protected-access
    assert InstanceIdentityCertificates._bundled_pems() is InstanceIdentityCertificates._bundled_pems()
    assert InstanceIdentityCertificates._bundled_pems.cache_info().hits > 0


def test_bundle_is_read_only():
    """Nothing can change the shared bundle: neither the caller's mapping nor the bundle is kept by reference."""
    pems = {REGION: _pem()}
    certificates = InstanceIdentityCertificates(pems)
    pems["xx-south-9"] = _pem()
    assert certificates.regions == [REGION]
    with pytest.raises(TypeError):
        InstanceIdentityCertificates._bundled_pems()["xx-south-9"] = _pem()  # pylint: disable=protected-access


def test_unknown_region():
    """A region missing from the certificates fails closed, with an error that names it."""
    with pytest.raises(IHUnknownRegion, match="xx-south-9"):
        InstanceIdentityCertificates({REGION: _pem()}).certificate("xx-south-9")


def test_expired_certificate():
    """A certificate past its validity period raises its own exception, not IHUnknownRegion, and fails closed."""
    expired = IdentitySigner.generate(not_before=datetime.now(timezone.utc) - timedelta(days=60), days=30)
    with pytest.raises(IHIdentityCertificateExpired, match="not now") as error:
        InstanceIdentityCertificates({REGION: expired.pem}).certificate(REGION)
    assert not isinstance(error.value, IHUnknownRegion)
    assert REGION in str(error.value)


def test_certificate_not_valid_yet():
    """A certificate before its validity period is refused the same way."""
    future = IdentitySigner.generate(not_before=datetime.now(timezone.utc) + timedelta(days=1), days=30)
    with pytest.raises(IHIdentityCertificateExpired, match="not now"):
        InstanceIdentityCertificates({REGION: future.pem}).certificate(REGION)
