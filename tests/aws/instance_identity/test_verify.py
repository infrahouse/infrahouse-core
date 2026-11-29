"""
Tests for InstanceIdentity.verify(): the PKCS#7 signature over an instance identity document, and the instance,
account and region the document names. A test signer stands in for AWS's regional key. Nothing here calls AWS.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
from asn1crypto import cms
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import pkcs7
from cryptography.x509.oid import NameOID

from infrahouse_core.aws.exceptions import (
    IHIdentityCertificateExpired,
    IHInstanceIdentityInvalid,
    IHUnknownRegion,
)
from infrahouse_core.aws.instance_identity import (
    InstanceIdentity,
    InstanceIdentityCertificates,
)
from tests.identity import (
    ACCOUNT_ID,
    INSTANCE_ID,
    REGION,
    IdentitySigner,
    make_document,
)


@pytest.fixture(scope="module")
def signer() -> IdentitySigner:
    return IdentitySigner.generate("Test AWS us-west-2")


@pytest.fixture(scope="module")
def certificates(signer) -> InstanceIdentityCertificates:
    return InstanceIdentityCertificates({REGION: signer.pem})


def _verify(document, signature, certificates, **overrides):
    expected = {"instance_id": INSTANCE_ID, "account_id": ACCOUNT_ID, "region": REGION}
    expected.update(overrides)
    return InstanceIdentity(document, signature, certificates=certificates).verify(**expected)


@pytest.mark.parametrize(
    "options",
    [
        pytest.param([], id="embedded-with-attributes"),
        pytest.param([pkcs7.PKCS7Options.NoAttributes], id="embedded-no-attributes"),
        pytest.param([pkcs7.PKCS7Options.DetachedSignature], id="detached-with-attributes"),
        pytest.param([pkcs7.PKCS7Options.NoCerts], id="no-embedded-certificate"),
    ],
)
@pytest.mark.parametrize("digest", [hashes.SHA256(), hashes.SHA384(), hashes.SHA512()], ids=lambda d: d.name)
def test_valid_signature(signer, certificates, options, digest):
    """Happy path: every form of a valid signature verifies, and the document comes back parsed."""
    document = make_document()
    identity = _verify(document, signer.sign(document, options, digest), certificates)
    assert identity["instanceId"] == INSTANCE_ID
    assert identity["accountId"] == ACCOUNT_ID
    assert identity["region"] == REGION


def test_signature_from_another_key(certificates):
    """A forged reply: a document signed with a key other than the region's is rejected."""
    forger = IdentitySigner.generate("Test AWS us-west-2")
    document = make_document()
    with pytest.raises(IHInstanceIdentityInvalid, match="doesn't verify"):
        _verify(document, forger.sign(document), certificates)


def test_embedded_certificate_is_not_trusted(signer, certificates):
    """
    The forger's signature embeds the forger's certificate. Verification uses only the bundle's certificate, so the
    embedded one doesn't help.
    """
    forger = IdentitySigner.generate("Test AWS us-west-2")
    document = make_document()
    signature = forger.sign(document)
    signed_data = cms.ContentInfo.load(signature)["content"]
    assert len(signed_data["certificates"]) == 1
    with pytest.raises(IHInstanceIdentityInvalid):
        _verify(document, signature, certificates)


def test_wrong_instance(signer, certificates):
    """A valid signature over another instance's document is rejected."""
    document = make_document(instance_id="i-0fedcba9876543210")
    with pytest.raises(IHInstanceIdentityInvalid, match="instanceId"):
        _verify(document, signer.sign(document), certificates)


def test_wrong_account(signer, certificates):
    """A valid signature over a document from another account is rejected."""
    document = make_document(account_id="210987654321")
    with pytest.raises(IHInstanceIdentityInvalid, match="accountId"):
        _verify(document, signer.sign(document), certificates)


def test_wrong_region(signer, certificates):
    """A document that names another region is rejected, even with a valid signature from the expected region."""
    document = make_document(region="us-east-1")
    with pytest.raises(IHInstanceIdentityInvalid, match="region"):
        _verify(document, signer.sign(document), certificates)


def test_other_region_certificate_is_not_used(signer):
    """A document signed with another region's key doesn't verify with the expected region's certificate."""
    other_region = IdentitySigner.generate("Test AWS us-east-1")
    document = make_document()
    certificates = InstanceIdentityCertificates({REGION: signer.pem, "us-east-1": other_region.pem})
    with pytest.raises(IHInstanceIdentityInvalid, match="doesn't verify"):
        _verify(document, other_region.sign(document), certificates)


def test_unknown_region(signer, certificates):
    """A region without a certificate fails closed, with an error that names it."""
    document = make_document(region="xx-south-9")
    with pytest.raises(IHUnknownRegion, match="xx-south-9"):
        _verify(document, signer.sign(document), certificates, region="xx-south-9")


def test_unknown_region_in_the_bundle():
    """The bundle that ships with the package has no certificate for a made-up region."""
    with pytest.raises(IHUnknownRegion, match="xx-south-9"):
        InstanceIdentityCertificates().certificate("xx-south-9")


def test_expired_certificate():
    """A certificate outside its validity period is refused, with its own exception."""
    expired = IdentitySigner.generate(not_before=datetime.now(timezone.utc) - timedelta(days=60), days=30)
    document = make_document()
    with pytest.raises(IHIdentityCertificateExpired, match="not now"):
        _verify(document, expired.sign(document), InstanceIdentityCertificates({REGION: expired.pem}))


def test_tampered_document_detached(signer, certificates):
    """With a detached signature, a document changed after signing doesn't verify."""
    document = make_document()
    signature = signer.sign(document, [pkcs7.PKCS7Options.DetachedSignature])
    tampered = document.replace(b"10.1.2.3", b"10.1.2.4")
    with pytest.raises(IHInstanceIdentityInvalid, match="message digest"):
        _verify(tampered, signature, certificates)


def test_tampered_document_embedded(signer, certificates):
    """With an embedded signature, a separately sent document that differs from the signed content is rejected."""
    document = make_document()
    signature = signer.sign(document)
    other = make_document(instance_id="i-0fedcba9876543210")
    with pytest.raises(IHInstanceIdentityInvalid, match="differs"):
        _verify(other, signature, certificates)


def test_embedded_content_is_what_counts(signer, certificates):
    """
    The signed content decides, not the separately sent document: a document that only differs in layout verifies,
    because both parse to the same fields.
    """
    document = make_document()
    signature = signer.sign(document)
    relaid = json.dumps(json.loads(document)).encode()
    assert _verify(relaid, signature, certificates)["instanceId"] == INSTANCE_ID


def test_tampered_signed_content(signer, certificates):
    """Changing the content inside the signature, and the document with it, breaks the signed message digest."""
    document = make_document()
    signature = signer.sign(document)
    tampered_signature = signature.replace(b"10.1.2.3", b"10.1.2.4")
    assert tampered_signature != signature
    with pytest.raises(IHInstanceIdentityInvalid, match="message digest"):
        _verify(document.replace(b"10.1.2.3", b"10.1.2.4"), tampered_signature, certificates)


def test_tampered_signature_value(signer, certificates):
    """A flipped bit in the signature value doesn't verify."""
    document = make_document()
    signature = bytearray(signer.sign(document, [pkcs7.PKCS7Options.NoCerts]))
    signature[-1] ^= 0x01
    with pytest.raises(IHInstanceIdentityInvalid):
        _verify(document, bytes(signature), certificates)


@pytest.mark.parametrize("garbage", [b"", b"not der", b"\x30\x03\x02\x01\x01"])
def test_malformed_signature(certificates, garbage):
    """Garbage instead of a PKCS#7 signature is rejected, not crashed on."""
    with pytest.raises(IHInstanceIdentityInvalid):
        _verify(make_document(), garbage, certificates)


def test_document_not_json(signer, certificates):
    """A signed document that isn't a JSON object is rejected."""
    document = b"[1, 2, 3]"
    with pytest.raises(IHInstanceIdentityInvalid, match="JSON object"):
        _verify(document, signer.sign(document), certificates)


def _mutate(signature: bytes, change) -> bytes:
    """Change the parsed PKCS#7 structure and return its new DER."""
    content_info = cms.ContentInfo.load(signature)
    change(content_info)
    return content_info.dump(force=True)


def _set_digest(name):
    def change(content_info):
        content_info["content"]["signer_infos"][0]["digest_algorithm"] = {"algorithm": name}

    return change


def _set_signature_algorithm(name):
    def change(content_info):
        content_info["content"]["signer_infos"][0]["signature_algorithm"] = {"algorithm": name}

    return change


def _drop_content_type(content_info):
    signer_info = content_info["content"]["signer_infos"][0]
    signer_info["signed_attrs"] = [
        attribute for attribute in signer_info["signed_attrs"] if attribute["type"].native != "content_type"
    ]


@pytest.mark.parametrize(
    "change, message",
    [
        pytest.param(_set_digest("sha1"), "Unsupported signature digest 'sha1'", id="sha1"),
        pytest.param(_set_digest("md5"), "Unsupported signature digest 'md5'", id="md5"),
        pytest.param(_set_signature_algorithm("rsassa_pss"), "Unsupported signature algorithm", id="pss"),
        pytest.param(_set_signature_algorithm("sha512_rsa"), "differs from the signer's digest", id="digest-mismatch"),
        pytest.param(_drop_content_type, "content-type", id="no-content-type"),
    ],
)
def test_unacceptable_signature_structure(signer, certificates, change, message):
    document = make_document()
    with pytest.raises(IHInstanceIdentityInvalid, match=message):
        _verify(document, _mutate(signer.sign(document), change), certificates)


def test_sha256_rsa_signature_algorithm(signer, certificates):
    """sha256WithRSAEncryption, instead of plain rsaEncryption, is the same signature and verifies."""
    document = make_document()
    signature = _mutate(signer.sign(document), _set_signature_algorithm("sha256_rsa"))
    assert _verify(document, signature, certificates)["instanceId"] == INSTANCE_ID


def test_two_signers(signer, certificates):
    other = IdentitySigner.generate()
    document = make_document()
    signature = (
        pkcs7.PKCS7SignatureBuilder()
        .set_data(document)
        .add_signer(signer.certificate, signer.key, hashes.SHA256())
        .add_signer(other.certificate, other.key, hashes.SHA256())
        .sign(serialization.Encoding.DER, [pkcs7.PKCS7Options.Binary])
    )
    with pytest.raises(IHInstanceIdentityInvalid, match="2 signers"):
        _verify(document, signature, certificates)


def test_not_signed_data(certificates):
    signature = cms.ContentInfo({"content_type": "data", "content": b"x"}).dump()
    with pytest.raises(IHInstanceIdentityInvalid, match="SignedData"):
        _verify(make_document(), signature, certificates)


def test_document_not_utf8(signer, certificates):
    document = b"\xff\xfe{}"
    with pytest.raises(IHInstanceIdentityInvalid, match="isn't JSON"):
        _verify(document, signer.sign(document), certificates)


def test_certificate_without_rsa_key(signer):
    """A bundle entry whose key isn't RSA can't verify anything."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "EC")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    document = make_document()
    with pytest.raises(IHInstanceIdentityInvalid, match="RSA"):
        _verify(
            document,
            signer.sign(document),
            InstanceIdentityCertificates({REGION: certificate.public_bytes(serialization.Encoding.PEM).decode()}),
        )


def test_bundle_is_the_default(signer):
    """Without certificates, the bundle is used: the test signer isn't AWS, so its signature doesn't verify."""
    document = make_document()
    with pytest.raises(IHInstanceIdentityInvalid, match="doesn't verify"):
        InstanceIdentity(document, signer.sign(document)).verify(
            instance_id=INSTANCE_ID, account_id=ACCOUNT_ID, region=REGION
        )


def test_no_unverified_accessor(signer, certificates):
    """The document's content is reachable only through verify(): no public attribute holds the document."""
    document = make_document()
    identity = InstanceIdentity(document, signer.sign(document), certificates=certificates)
    public = [name for name in dir(identity) if not name.startswith("_")]
    assert public == ["verify"]
