"""
Tests for GitHub App installation tokens: the JWT signers and the token sources (SEC-46).

The App source runs against a local HTTP server that answers the GitHub App endpoints, so the tests see the JWT and
the body of every request the App sends. KMS is a fake client that signs with an RSA key generated for the test.
Nothing here calls GitHub or AWS.
"""

import base64
import inspect
import json
import logging
import re
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterator, List, Optional
from unittest import mock
from urllib.parse import urlparse

import jwt
import pytest
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from github import GithubException
from github.Consts import DEFAULT_JWT_ISSUED_AT, MAX_JWT_EXPIRY
from requests import HTTPError

from infrahouse_core import github as ih_github
from infrahouse_core.aws import secretsmanager
from infrahouse_core.exceptions import IHGitHubTokenScopeError
from infrahouse_core.github import (
    GitHubAppTokenSource,
    GitHubTokenSource,
    JWTSigner,
    KMSSigner,
    PEMSecretSigner,
    get_tmp_token,
)

# The new code must not call deprecated PyGithub APIs, such as GithubIntegration.create_jwt() or the positional
# GithubIntegration(app_id, private_key) form.
pytestmark = pytest.mark.filterwarnings("error::DeprecationWarning")

APP_ID = 123456
ORG = "test-org"
INSTALLATION_ID = 42
TOKEN = "ghs_TestInstallationToken0123456789"
REGION = "us-west-2"
ROLE_ARN = "arn:aws:iam::123456789012:role/github-token-reader"
KEY_ARN = "arn:aws:kms:us-west-2:123456789012:key/1234abcd-12ab-34cd-56ef-1234567890ab"
PEM_SECRET = "arn:aws:secretsmanager:us-west-2:123456789012:secret:github-app-pem-AbCdEf"
TOKEN_PATH = f"/app/installations/{INSTALLATION_ID}/access_tokens"
# The three requests the App source sends as the App, in order: list installations, look up the account of the
# installation, exchange the JWT for an installation token.
APP_REQUESTS = [
    ("GET", "/app/installations"),
    ("GET", f"/app/installations/{INSTALLATION_ID}"),
    ("POST", TOKEN_PATH),
]


# --- Keys and fake AWS clients ---


@dataclass(frozen=True)
class AppKey:
    """A GitHub App private key generated for the tests."""

    private_key: rsa.RSAPrivateKey
    pem: str

    @property
    def public_key(self) -> rsa.RSAPublicKey:
        return self.private_key.public_key()


@pytest.fixture(scope="module")
def app_key() -> AppKey:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    # GitHub hands out the App key as PKCS#1 PEM ("BEGIN RSA PRIVATE KEY").
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()
    return AppKey(private_key, pem)


class FakeKMS:
    """
    A KMS client whose ``sign()`` signs as ``kms:Sign`` does with ``RSASSA_PKCS1_V1_5_SHA_256`` and
    ``MessageType=RAW``: it hashes ``Message`` with SHA-256 and signs with PKCS#1 v1.5.

    Every call's arguments are recorded in ``calls``. With ``error_code``, ``sign()`` raises a ``ClientError`` with that
    code instead.
    """

    def __init__(self, private_key: rsa.RSAPrivateKey, error_code: Optional[str] = None):
        self._private_key = private_key
        self._error_code = error_code
        self.calls: List[Dict[str, Any]] = []

    def sign(self, **kwargs) -> dict:
        self.calls.append(kwargs)
        if self._error_code:
            raise ClientError({"Error": {"Code": self._error_code, "Message": "fake KMS error"}}, "Sign")
        signature = self._private_key.sign(kwargs["Message"], padding.PKCS1v15(), hashes.SHA256())
        return {"KeyId": kwargs["KeyId"], "Signature": signature, "SigningAlgorithm": kwargs["SigningAlgorithm"]}


@pytest.fixture
def fake_kms(app_key) -> FakeKMS:
    return FakeKMS(app_key.private_key)


@pytest.fixture
def kms_get_client(fake_kms) -> Iterator[mock.Mock]:
    """Patch the helper that ``KMSSigner`` creates its boto3 client with; the patch returns ``fake_kms``."""
    with mock.patch.object(ih_github, "get_client", return_value=fake_kms) as get_client:
        yield get_client


@pytest.fixture
def secrets_client(app_key) -> mock.Mock:
    """A Secrets Manager client that returns the App's PEM."""
    client = mock.Mock()
    client.get_secret_value.return_value = {"SecretString": app_key.pem}
    return client


@pytest.fixture
def secrets_get_client(secrets_client) -> Iterator[mock.Mock]:
    """Patch the helper that ``Secret`` creates its boto3 client with; the patch returns ``secrets_client``."""
    with mock.patch.object(secretsmanager, "get_client", return_value=secrets_client) as get_client:
        yield get_client


@pytest.fixture(params=["pem", "kms"])
def signer(request, secrets_get_client, kms_get_client) -> JWTSigner:
    """Each of the two signers, backed by the same App key."""
    if request.param == "pem":
        return PEMSecretSigner(PEM_SECRET, region=REGION)
    return KMSSigner(KEY_ARN, region=REGION)


# --- A local server that answers the GitHub App endpoints ---


@dataclass
class RecordedRequest:
    """One request the fake GitHub received. Header names are lower case."""

    method: str
    path: str
    headers: Dict[str, str]
    body: Optional[Any]

    @property
    def jwt(self) -> str:
        scheme, _, credentials = self.headers.get("authorization", "").partition(" ")
        assert scheme == "Bearer", f"{self.method} {self.path} wasn't authenticated with a JWT"
        return credentials


def _installation(installation_id: int, target_type: str, login: str) -> dict:
    return {"id": installation_id, "target_type": target_type, "account": {"login": login}}


_INSTALLATION_PATH = re.compile(r"^/app/installations/(\d+)$")
_ACCESS_TOKENS_PATH = re.compile(r"^/app/installations/(\d+)/access_tokens$")


class FakeGitHubApp(ThreadingHTTPServer):
    """
    A local HTTP server that answers the GitHub App endpoints that the token source calls.

    ``GET /app/installations`` lists ``installations``, and ``GET /app/installations/{id}`` returns one of them, or
    ``org_lookup_status`` if that isn't 200. ``POST /app/installations/{id}/access_tokens`` answers with
    ``token_status`` and ``token_body``, as JSON, or as it is if it is ``bytes``. ``DELETE /installation/token``
    answers with ``revoke_status``, or closes the connection without an answer if that is ``None``. Every request is
    recorded in ``requests``.
    """

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.installations: List[dict] = [_installation(INSTALLATION_ID, "Organization", ORG)]
        self.org_lookup_status = 200
        self.token_status = 201
        self.token_body: Any = {"token": TOKEN, "expires_at": "2026-11-26T11:00:00Z"}
        self.revoke_status: Optional[int] = 204
        self.requests: List[RecordedRequest] = []
        self.lock = threading.Lock()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    @property
    def calls(self) -> List[tuple]:
        return [(request.method, request.path) for request in self.requests]

    def find_installation(self, installation_id: int) -> Optional[dict]:
        return next((i for i in self.installations if i["id"] == installation_id), None)


class _Handler(BaseHTTPRequestHandler):
    server: FakeGitHubApp

    def do_GET(self) -> None:  # pylint: disable=invalid-name
        path = self._record()
        match = _INSTALLATION_PATH.match(path)
        if path == "/app/installations":
            self._respond(200, self.server.installations)
        elif match and self.server.find_installation(int(match.group(1))):
            if self.server.org_lookup_status == 200:
                self._respond(200, self.server.find_installation(int(match.group(1))))
            else:
                self._respond(self.server.org_lookup_status, {"message": "Not Found"})
        else:
            self._respond(404, {"message": "Not Found"})

    def do_POST(self) -> None:  # pylint: disable=invalid-name
        path = self._record()
        if _ACCESS_TOKENS_PATH.match(path):
            self._respond(self.server.token_status, self.server.token_body)
        else:
            self._respond(404, {"message": "Not Found"})

    def do_DELETE(self) -> None:  # pylint: disable=invalid-name
        path = self._record()
        if path == "/installation/token" and self.server.revoke_status is None:
            self.close_connection = True
        elif path == "/installation/token" and self.server.revoke_status == 204:
            self.send_response(204)
            self.end_headers()
        elif path == "/installation/token":
            self._respond(self.server.revoke_status, {"message": "Forbidden"})
        else:
            self._respond(404, {"message": "Not Found"})

    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        """Keep the server quiet."""

    def _record(self) -> str:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        request = RecordedRequest(
            method=self.command,
            path=urlparse(self.path).path,
            headers={name.lower(): value for name, value in self.headers.items()},
            body=json.loads(raw) if raw else None,
        )
        with self.server.lock:
            self.server.requests.append(request)
        return request.path

    def _respond(self, status: int, body: Any) -> None:
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def fake_github() -> Iterator[FakeGitHubApp]:
    """Start a fake GitHub and point the module at it, for both PyGithub and the module's own requests."""
    server = FakeGitHubApp()
    # A short poll interval keeps shutdown() fast; the default 0.5 s would add half a second to every test.
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        with mock.patch.object(ih_github, "_GITHUB_API_URL", server.base_url):
            yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# --- Helpers ---


def _claims(token: str, app_key: AppKey) -> dict:
    """Verify ``token`` against the App's public key, as GitHub does, and return its claims."""
    return jwt.decode(token, app_key.public_key, algorithms=["RS256"])


def _b64decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _payload() -> dict:
    """A JWT payload as PyGithub's AppAuth builds it."""
    now = int(time.time())
    return {"iat": now + DEFAULT_JWT_ISSUED_AT, "exp": now + MAX_JWT_EXPIRY, "iss": str(APP_ID)}


# --- KMSSigner ---


def test_kms_signer_calls_sign_with_raw_message_and_rs256(kms_get_client, fake_kms):
    token = KMSSigner(KEY_ARN, region=REGION).sign(_payload())

    signing_input = token.rsplit(".", 1)[0].encode()
    assert fake_kms.calls == [
        {
            "KeyId": KEY_ARN,
            "Message": signing_input,
            "MessageType": "RAW",
            "SigningAlgorithm": "RSASSA_PKCS1_V1_5_SHA_256",
        }
    ]


def test_kms_signer_jwt_verifies_with_app_public_key(kms_get_client, app_key):
    payload = _payload()

    token = KMSSigner(KEY_ARN, region=REGION).sign(payload)

    assert _claims(token, app_key) == payload


def test_kms_signer_jwt_does_not_verify_with_another_key(kms_get_client):
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    token = KMSSigner(KEY_ARN, region=REGION).sign(_payload())

    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(token, other_key.public_key(), algorithms=["RS256"])


def test_kms_signer_header_is_rs256_jwt(kms_get_client):
    token = KMSSigner(KEY_ARN, region=REGION).sign(_payload())

    assert jwt.get_unverified_header(token) == {"alg": "RS256", "typ": "JWT"}
    # Compact JSON, keys in this order: the same bytes PyJWT writes.
    assert _b64decode(token.split(".")[0]) == b'{"alg":"RS256","typ":"JWT"}'


def test_kms_signer_payload_is_compact_json(kms_get_client):
    payload = {"iat": 1700000000, "exp": 1700000600, "iss": str(APP_ID)}

    token = KMSSigner(KEY_ARN, region=REGION).sign(payload)

    assert _b64decode(token.split(".")[1]) == b'{"iat":1700000000,"exp":1700000600,"iss":"123456"}'


def test_kms_signer_base64url_without_padding(kms_get_client):
    token = KMSSigner(KEY_ARN, region=REGION).sign(_payload())

    segments = token.split(".")
    assert len(segments) == 3
    for segment in segments:
        assert re.fullmatch(r"[A-Za-z0-9_-]+", segment), segment


def test_kms_signer_jwt_identical_to_pem_signer(kms_get_client, secrets_get_client):
    """PKCS#1 v1.5 is deterministic: with the same key and payload, both signers must produce the same JWT."""
    payload = _payload()

    kms_token = KMSSigner(KEY_ARN, region=REGION).sign(payload)
    pem_token = PEMSecretSigner(PEM_SECRET, region=REGION).sign(payload)

    assert kms_token == pem_token


@pytest.mark.parametrize(
    "key_id",
    [
        pytest.param("1234abcd-12ab-34cd-56ef-1234567890ab", id="key-id"),
        pytest.param(KEY_ARN, id="key-arn"),
        pytest.param("alias/github-app", id="alias-name"),
        pytest.param("arn:aws:kms:us-west-2:123456789012:alias/github-app", id="alias-arn"),
    ],
)
def test_kms_signer_passes_key_id_through(kms_get_client, fake_kms, key_id):
    KMSSigner(key_id, region=REGION).sign(_payload())

    assert fake_kms.calls[0]["KeyId"] == key_id


def test_kms_signer_creates_client_lazily_with_region_and_role(kms_get_client):
    signer = KMSSigner(KEY_ARN, region=REGION, role_arn=ROLE_ARN)
    kms_get_client.assert_not_called()

    signer.sign(_payload())
    signer.sign(_payload())

    kms_get_client.assert_called_once_with("kms", role_arn=ROLE_ARN, region=REGION)


def test_kms_signer_creates_client_from_session(kms_get_client, fake_kms):
    session = mock.Mock()
    session.client.return_value = fake_kms
    signer = KMSSigner(KEY_ARN, region=REGION, session=session)

    signer.sign(_payload())
    signer.sign(_payload())

    session.client.assert_called_once_with("kms", region_name=REGION)
    kms_get_client.assert_not_called()


@pytest.mark.parametrize("error_code", ["AccessDeniedException", "DisabledException", "KMSInvalidStateException"])
def test_kms_signer_client_error_propagates(app_key, error_code):
    kms = FakeKMS(app_key.private_key, error_code=error_code)
    with mock.patch.object(ih_github, "get_client", return_value=kms):
        with pytest.raises(ClientError) as err:
            KMSSigner(KEY_ARN, region=REGION).sign(_payload())

    assert err.value.response["Error"]["Code"] == error_code


# --- PEMSecretSigner ---


def test_pem_signer_signs_like_pyjwt(secrets_get_client, app_key):
    payload = _payload()

    token = PEMSecretSigner(PEM_SECRET, region=REGION).sign(payload)

    assert token == jwt.encode(payload, app_key.pem, algorithm="RS256")
    assert _claims(token, app_key) == payload


def test_pem_signer_reads_secret_once_lazily(secrets_get_client, secrets_client):
    signer = PEMSecretSigner(PEM_SECRET, region=REGION, role_arn=ROLE_ARN)
    secrets_get_client.assert_not_called()

    signer.sign(_payload())
    signer.sign(_payload())

    secrets_get_client.assert_called_once_with("secretsmanager", role_arn=ROLE_ARN, region=REGION)
    secrets_client.get_secret_value.assert_called_once_with(SecretId=PEM_SECRET)


# --- GitHubAppTokenSource ---


def test_token_source_is_the_interface():
    assert issubclass(GitHubAppTokenSource, GitHubTokenSource)
    with pytest.raises(TypeError):
        GitHubTokenSource()  # pylint: disable=abstract-class-instantiated


def test_token_source_interface_needs_only_installation_token():
    """A source that gets tokens elsewhere, such as from a broker, implements one method and nothing else."""

    class StaticTokenSource(GitHubTokenSource):
        def installation_token(self, github_org_name: str, permissions: Optional[dict] = None) -> str:
            return f"token for {github_org_name} with {permissions}"

    source: GitHubTokenSource = StaticTokenSource()

    assert (
        source.installation_token(ORG, permissions={"metadata": "read"})
        == "token for test-org with {'metadata': 'read'}"
    )


def test_app_source_returns_installation_token(fake_github, signer):
    assert GitHubAppTokenSource(APP_ID, signer).installation_token(ORG) == TOKEN
    assert fake_github.calls == APP_REQUESTS


def test_app_source_signs_every_app_request(fake_github, signer, app_key):
    """Every request made as the App carries a JWT from the signer that verifies against the App's public key."""
    before = int(time.time())

    GitHubAppTokenSource(APP_ID, signer).installation_token(ORG)

    after = int(time.time())
    assert fake_github.calls == APP_REQUESTS
    for request in fake_github.requests:
        claims = _claims(request.jwt, app_key)
        assert claims["iss"] == str(APP_ID), request.path
        # GitHub rejects a JWT whose exp is more than 10 minutes (MAX_JWT_EXPIRY) after the time it was made.
        assert before + MAX_JWT_EXPIRY <= claims["exp"] <= after + MAX_JWT_EXPIRY, request.path
        # PyGithub sets iat 60 seconds in the past against clock drift, as GitHub's docs recommend.
        assert before + DEFAULT_JWT_ISSUED_AT <= claims["iat"] <= after + DEFAULT_JWT_ISSUED_AT, request.path


def test_app_source_kms_and_pem_send_the_same_jwt(fake_github, secrets_get_client, kms_get_client, app_key):
    """Both signers send a JWT that verifies against the same public key, with the same claims, on every request."""
    sources = [
        GitHubAppTokenSource(APP_ID, PEMSecretSigner(PEM_SECRET, region=REGION)),
        GitHubAppTokenSource(APP_ID, KMSSigner(KEY_ARN, region=REGION)),
    ]

    for source in sources:
        assert source.installation_token(ORG) == TOKEN

    pem_requests, kms_requests = fake_github.requests[:3], fake_github.requests[3:]
    assert [(r.method, r.path) for r in pem_requests] == APP_REQUESTS
    assert [(r.method, r.path) for r in kms_requests] == APP_REQUESTS
    for pem_request, kms_request in zip(pem_requests, kms_requests):
        assert _claims(pem_request.jwt, app_key)["iss"] == _claims(kms_request.jwt, app_key)["iss"] == str(APP_ID)
        assert jwt.get_unverified_header(pem_request.jwt) == jwt.get_unverified_header(kms_request.jwt)


def test_app_source_sends_permissions_unchanged(fake_github, signer):
    permissions = {"organization_self_hosted_runners": "write", "metadata": "read"}

    GitHubAppTokenSource(APP_ID, signer).installation_token(ORG, permissions=permissions)

    token_request = fake_github.requests[-1]
    assert (token_request.method, token_request.path) == ("POST", TOKEN_PATH)
    assert token_request.body == {"permissions": permissions}


def test_app_source_without_permissions_requests_none(fake_github, signer):
    """
    Without ``permissions``, no permission is requested, and GitHub grants all the App's permissions.

    PyGithub sends an empty map in that case. ``get_tmp_token`` has always sent the same body.
    """
    GitHubAppTokenSource(APP_ID, signer).installation_token(ORG)

    token_request = fake_github.requests[-1]
    assert (token_request.method, token_request.path) == ("POST", TOKEN_PATH)
    assert token_request.body == {"permissions": {}}


def test_app_source_finds_installation_by_org_name(fake_github, signer):
    """User installations are skipped without a lookup; the organization is matched by its login."""
    fake_github.installations = [
        _installation(7, "User", ORG),
        _installation(8, "Organization", "another-org"),
        _installation(INSTALLATION_ID, "Organization", ORG),
    ]

    assert GitHubAppTokenSource(APP_ID, signer).installation_token(ORG) == TOKEN
    assert fake_github.calls == [
        ("GET", "/app/installations"),
        ("GET", "/app/installations/8"),
        ("GET", f"/app/installations/{INSTALLATION_ID}"),
        ("POST", TOKEN_PATH),
    ]


def test_app_source_no_installation_in_org(fake_github, signer):
    fake_github.installations = [_installation(7, "User", ORG), _installation(8, "Organization", "another-org")]

    with pytest.raises(RuntimeError, match=f"^Could not find installation of {APP_ID} in organization {ORG}$"):
        GitHubAppTokenSource(APP_ID, signer).installation_token(ORG)

    assert ("POST", TOKEN_PATH) not in fake_github.calls


def test_app_source_kms_error_reaches_caller(fake_github, app_key):
    kms = FakeKMS(app_key.private_key, error_code="AccessDeniedException")
    with mock.patch.object(ih_github, "get_client", return_value=kms):
        with pytest.raises(ClientError) as err:
            GitHubAppTokenSource(APP_ID, KMSSigner(KEY_ARN, region=REGION)).installation_token(ORG)

    assert err.value.response["Error"]["Code"] == "AccessDeniedException"
    # The JWT is signed before the first request is sent, so nothing reached GitHub.
    assert fake_github.requests == []


def test_app_source_token_exchange_error_reaches_caller(fake_github, signer):
    fake_github.token_status = 422
    fake_github.token_body = {"message": "The permissions requested are not granted to this installation."}

    with pytest.raises(GithubException) as err:
        GitHubAppTokenSource(APP_ID, signer).installation_token(
            ORG, permissions={"organization_self_hosted_runners": "write"}
        )

    assert err.value.status == 422
    assert "422" in str(err.value)


def test_app_source_org_lookup_error_reaches_caller(fake_github, signer):
    fake_github.org_lookup_status = 404

    with pytest.raises(HTTPError) as err:
        GitHubAppTokenSource(APP_ID, signer).installation_token(ORG)

    assert err.value.response.status_code == 404
    assert ("POST", TOKEN_PATH) not in fake_github.calls


# --- GitHubAppTokenSource, a token for some repositories ---

REPOSITORIES = ["test-repo"]
REPOSITORY_PERMISSIONS = {"contents": "write", "issues": "write", "pull_requests": "write"}
REVOKE = ("DELETE", "/installation/token")


def _repository(name: str, owner: str = ORG) -> dict:
    """A repository as GitHub lists it in a token's answer, with the fields the check reads."""
    return {"name": name, "full_name": f"{owner}/{name}"}


def _repository_token(names: Optional[List[str]] = None, **overrides) -> dict:
    """
    GitHub's answer to a token request for the repositories ``names`` (REPOSITORIES by default) with
    REPOSITORY_PERMISSIONS, with ``overrides`` changed.
    """
    body = {
        "token": TOKEN,
        "expires_at": "2026-11-26T11:00:00Z",
        # GitHub adds metadata: read to every token.
        "permissions": {**REPOSITORY_PERMISSIONS, "metadata": "read"},
        "repository_selection": "selected",
        "repositories": [_repository(name) for name in names or REPOSITORIES],
    }
    body.update(overrides)
    return body


def _exception_texts(err: BaseException) -> List[str]:
    """``str()`` and ``repr()`` of ``err`` and of every exception it was raised from or while handling."""
    texts = []
    seen = set()
    current: Optional[BaseException] = err
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        texts += [str(current), repr(current)]
        current = current.__cause__ or current.__context__
    return texts


@pytest.fixture
def fresh_session() -> Iterator[None]:
    """
    Give the test its own retrying session, without backoff sleeps.

    The module keeps one session for the process; the fixture drops it before and after the test, so that later tests
    don't get a session without backoff.
    """
    ih_github._get_session.cache_clear()
    try:
        with mock.patch.object(ih_github, "_RETRY_BACKOFF_FACTOR", 0):
            yield
    finally:
        ih_github._get_session.cache_clear()


def test_installation_token_arguments_keep_their_order():
    """``repositories`` comes last, with a default, so a call written for 1.10 means the same."""
    for source in (GitHubTokenSource, GitHubAppTokenSource):
        parameters = inspect.signature(source.installation_token).parameters

        assert list(parameters) == ["self", "github_org_name", "permissions", "repositories"]
        assert parameters["permissions"].default is None
        assert parameters["repositories"].default is None


@pytest.mark.parametrize("permissions", [None, {"organization_self_hosted_runners": "write"}])
def test_app_source_repositories_none_sends_what_it_always_sent(fake_github, signer, permissions):
    """With ``repositories=None``, the request is the one without the argument, and GitHub's answer isn't checked."""
    fake_github.token_body = _repository_token(repository_selection="all", repositories=None)

    token = GitHubAppTokenSource(APP_ID, signer).installation_token(ORG, permissions=permissions, repositories=None)

    assert token == TOKEN
    assert fake_github.calls == APP_REQUESTS
    assert fake_github.requests[-1].body == {"permissions": permissions or {}}


def test_request_without_body_is_sent_as_before():
    """Calls without a body, every call before repositories, reach the session without a ``json`` argument."""
    session = mock.Mock()
    with mock.patch.object(ih_github, "_get_session", return_value=session):
        ih_github._request("GET", "https://api.github.com/app", headers={"Accept": "a"}, timeout=30)

    session.request.assert_called_once_with("GET", "https://api.github.com/app", headers={"Accept": "a"}, timeout=30)


def test_request_with_body_sends_it_as_json():
    session = mock.Mock()
    with mock.patch.object(ih_github, "_get_session", return_value=session):
        ih_github._request("POST", "https://api.github.com/app", headers={}, timeout=30, body={"a": ["b"]})

    session.request.assert_called_once_with(
        "POST", "https://api.github.com/app", headers={}, timeout=30, json={"a": ["b"]}
    )


@pytest.mark.parametrize(
    "repositories",
    [pytest.param(["test-repo"], id="one"), pytest.param(["test-repo", "other-repo"], id="two")],
)
def test_app_source_requests_only_the_repositories(fake_github, signer, app_key, repositories):
    fake_github.token_body = _repository_token(repositories)

    token = GitHubAppTokenSource(APP_ID, signer).installation_token(
        ORG, permissions=REPOSITORY_PERMISSIONS, repositories=repositories
    )

    assert token == TOKEN
    assert fake_github.calls == APP_REQUESTS
    token_request = fake_github.requests[-1]
    assert token_request.body == {"repositories": repositories, "permissions": REPOSITORY_PERMISSIONS}
    assert _claims(token_request.jwt, app_key)["iss"] == str(APP_ID)


def test_app_source_repositories_without_permissions(fake_github, signer):
    """Without ``permissions``, the token has the installation's permissions; only the repositories are checked."""
    fake_github.token_body = _repository_token(permissions={"contents": "read", "metadata": "read"})

    assert GitHubAppTokenSource(APP_ID, signer).installation_token(ORG, repositories=REPOSITORIES) == TOKEN
    assert fake_github.requests[-1].body == {"repositories": REPOSITORIES}
    assert REVOKE not in fake_github.calls


@pytest.mark.parametrize(
    "permissions",
    [
        pytest.param(REPOSITORY_PERMISSIONS, id="without-metadata"),
        pytest.param({**REPOSITORY_PERMISSIONS, "metadata": "read"}, id="with-metadata-read"),
    ],
)
def test_app_source_accepts_metadata_read(fake_github, signer, permissions):
    """GitHub adds ``metadata: read`` to every token, whether it lists it or not."""
    fake_github.token_body = _repository_token(permissions=permissions)

    token = GitHubAppTokenSource(APP_ID, signer).installation_token(
        ORG, permissions=REPOSITORY_PERMISSIONS, repositories=REPOSITORIES
    )

    assert token == TOKEN
    assert REVOKE not in fake_github.calls


def test_app_source_compares_repository_names_case_insensitively(fake_github, signer):
    """GitHub finds a repository whatever the case of its name, and answers with the name as it is spelled."""
    fake_github.token_body = _repository_token()

    token = GitHubAppTokenSource(APP_ID, signer).installation_token(
        ORG, permissions=REPOSITORY_PERMISSIONS, repositories=["Test-Repo"]
    )

    assert token == TOKEN
    assert fake_github.requests[-1].body["repositories"] == ["Test-Repo"]
    assert REVOKE not in fake_github.calls


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"repository_selection": "all", "repositories": None}, id="all-repositories"),
        pytest.param({"repository_selection": "all"}, id="selection-all"),
        pytest.param({"repository_selection": None}, id="no-selection"),
        pytest.param({"repositories": []}, id="no-repository"),
        pytest.param({"repositories": None}, id="repositories-missing"),
        pytest.param({"repositories": "test-repo"}, id="repositories-not-a-list"),
        pytest.param({"repositories": [_repository("test-repo"), _repository("other-repo")]}, id="another-repository"),
        pytest.param({"repositories": [_repository("other-repo")]}, id="other-repository"),
        pytest.param({"repositories": [_repository("test-repo", owner="other-org")]}, id="other-owner"),
        pytest.param({"repositories": [_repository("test-repo")] * 2}, id="repository-twice"),
        pytest.param({"repositories": [{"name": "test-repo"}]}, id="repository-without-full-name"),
        pytest.param({"repositories": ["test-org/test-repo"]}, id="repository-not-an-object"),
        pytest.param({"permissions": {**REPOSITORY_PERMISSIONS, "workflows": "write"}}, id="more-permissions"),
        pytest.param({"permissions": {"contents": "write"}}, id="fewer-permissions"),
        pytest.param({"permissions": {**REPOSITORY_PERMISSIONS, "contents": "read"}}, id="other-access"),
        pytest.param({"permissions": {**REPOSITORY_PERMISSIONS, "metadata": "write"}}, id="metadata-write"),
        pytest.param({"permissions": None}, id="permissions-missing"),
        pytest.param({"permissions": ["contents"]}, id="permissions-not-an-object"),
    ],
)
def test_app_source_revokes_a_token_other_than_requested(fake_github, signer, overrides):
    fake_github.token_body = _repository_token(**overrides)

    with pytest.raises(IHGitHubTokenScopeError, match="it was revoked") as err:
        GitHubAppTokenSource(APP_ID, signer).installation_token(
            ORG, permissions=REPOSITORY_PERMISSIONS, repositories=REPOSITORIES
        )

    assert fake_github.calls == [*APP_REQUESTS, REVOKE]
    # Revoked as the token itself: GitHub revokes the token a request is authenticated with.
    assert fake_github.requests[-1].headers["authorization"] == f"token {TOKEN}"
    for text in _exception_texts(err.value):
        assert TOKEN not in text


def test_app_source_without_permissions_revokes_other_repositories(fake_github, signer):
    fake_github.token_body = _repository_token(repository_selection="all", repositories=None)

    with pytest.raises(IHGitHubTokenScopeError, match="it was revoked"):
        GitHubAppTokenSource(APP_ID, signer).installation_token(ORG, repositories=REPOSITORIES)

    assert fake_github.calls == [*APP_REQUESTS, REVOKE]


@pytest.mark.parametrize("revoke_status", [403, 404, 200])
def test_app_source_says_when_revoking_fails(fake_github, signer, revoke_status):
    """Only GitHub's 204 means the token was revoked; the scope error is raised either way."""
    fake_github.token_body = _repository_token(repository_selection="all", repositories=None)
    fake_github.revoke_status = revoke_status

    with pytest.raises(IHGitHubTokenScopeError, match=f"not revoked: GitHub answered {revoke_status}") as err:
        GitHubAppTokenSource(APP_ID, signer).installation_token(ORG, repositories=REPOSITORIES)

    assert fake_github.calls == [*APP_REQUESTS, REVOKE]
    for text in _exception_texts(err.value):
        assert TOKEN not in text


def test_app_source_says_when_revoking_gets_no_answer(fake_github, signer, fresh_session):
    """A revoke that gets no answer, after the session's retries, still raises the scope error."""
    fake_github.token_body = _repository_token(repository_selection="all", repositories=None)
    fake_github.revoke_status = None

    with pytest.raises(IHGitHubTokenScopeError, match="not revoked: ConnectionError") as err:
        GitHubAppTokenSource(APP_ID, signer).installation_token(ORG, repositories=REPOSITORIES)

    assert fake_github.calls == [*APP_REQUESTS, *[REVOKE] * (ih_github._RETRY_TOTAL + 1)]
    for text in _exception_texts(err.value):
        assert TOKEN not in text


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, "A JSON web token could not be decoded"),
        (403, "Resource not accessible by integration"),
        (404, "Not Found"),
        (422, "There is at least one repository that does not exist or is not accessible to the parent installation."),
    ],
)
def test_app_source_repository_token_error_reaches_caller(fake_github, signer, status, message):
    fake_github.token_status = status
    fake_github.token_body = {"message": message}

    with pytest.raises(HTTPError) as err:
        GitHubAppTokenSource(APP_ID, signer).installation_token(
            ORG, permissions=REPOSITORY_PERMISSIONS, repositories=REPOSITORIES
        )

    assert err.value.response.status_code == status
    assert err.value.response.json() == {"message": message}
    assert fake_github.calls == APP_REQUESTS


def test_app_source_repositories_org_lookup_error_reaches_caller(fake_github, signer):
    fake_github.org_lookup_status = 404

    with pytest.raises(HTTPError) as err:
        GitHubAppTokenSource(APP_ID, signer).installation_token(ORG, repositories=REPOSITORIES)

    assert err.value.response.status_code == 404
    assert fake_github.calls == APP_REQUESTS[:2]


def test_app_source_repositories_kms_error_reaches_caller(fake_github, app_key):
    kms = FakeKMS(app_key.private_key, error_code="AccessDeniedException")
    with mock.patch.object(ih_github, "get_client", return_value=kms):
        with pytest.raises(ClientError) as err:
            GitHubAppTokenSource(APP_ID, KMSSigner(KEY_ARN, region=REGION)).installation_token(
                ORG, repositories=REPOSITORIES
            )

    assert err.value.response["Error"]["Code"] == "AccessDeniedException"
    assert fake_github.requests == []


@pytest.mark.parametrize(
    "token_body",
    [
        pytest.param({"expires_at": "2026-11-26T11:00:00Z"}, id="no-token"),
        pytest.param(_repository_token(token=""), id="empty-token"),
        pytest.param(_repository_token(token=None), id="null-token"),
        pytest.param(_repository_token(token=42), id="token-not-a-string"),
        pytest.param([TOKEN], id="not-an-object"),
        pytest.param(b'{"token": "' + TOKEN.encode(), id="not-json"),
    ],
)
def test_app_source_answer_without_a_token(fake_github, signer, token_body):
    """Without a token in GitHub's answer there is nothing to check or revoke; the caller gets no token."""
    fake_github.token_body = token_body

    with pytest.raises(RuntimeError, match="has no usable token") as err:
        GitHubAppTokenSource(APP_ID, signer).installation_token(ORG, repositories=REPOSITORIES)

    assert fake_github.calls == APP_REQUESTS
    for text in _exception_texts(err.value):
        assert TOKEN not in text


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(TOKEN + "\n", id="ends-in-lf"),
        pytest.param(TOKEN + "\r", id="ends-in-cr"),
        pytest.param(TOKEN + "\r\n", id="ends-in-crlf"),
        pytest.param(TOKEN + "\nX", id="contains-lf"),
        pytest.param(TOKEN[:8] + "\r" + TOKEN[8:], id="contains-cr"),
        pytest.param(TOKEN + "\u2603", id="not-latin-1"),
        pytest.param(TOKEN + "\u00e9", id="not-ascii"),
        pytest.param(TOKEN + " x", id="contains-space"),
        pytest.param(" " + TOKEN, id="starts-with-space"),
        pytest.param(TOKEN + "\t", id="ends-in-tab"),
    ],
)
@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({}, id="as-requested"),
        pytest.param({"repository_selection": "all", "repositories": None}, id="differing"),
    ],
)
def test_app_source_refuses_a_token_that_cant_be_a_header(fake_github, signer, token, overrides):
    """
    A token that isn't all visible ASCII characters can't be sent in an ``Authorization`` header, so it can't be
    revoked either: http.client or requests would refuse it with an error that quotes it. It counts as no usable token,
    whatever the answer's scope, and the caller never gets it.
    """
    fake_github.token_body = _repository_token(token=token, **overrides)

    with pytest.raises(RuntimeError, match="has no usable token") as err:
        GitHubAppTokenSource(APP_ID, signer).installation_token(
            ORG, permissions=REPOSITORY_PERMISSIONS, repositories=REPOSITORIES
        )

    assert fake_github.calls == APP_REQUESTS
    for text in _exception_texts(err.value):
        assert TOKEN not in text


@pytest.mark.parametrize(
    ("repositories", "error", "message"),
    [
        pytest.param([], ValueError, "repositories is empty", id="empty"),
        pytest.param(["test-org/test-repo"], ValueError, "without the owner", id="owner-name"),
        pytest.param(["test-repo", "test-org/other-repo"], ValueError, "without the owner", id="one-owner-name"),
        pytest.param([""], ValueError, "without the owner", id="empty-name"),
        pytest.param(["test repo"], ValueError, "without the owner", id="space"),
        pytest.param([None], ValueError, "without the owner", id="none"),
        pytest.param([42], ValueError, "without the owner", id="number"),
        pytest.param("test-repo", TypeError, "a list of names", id="string"),
    ],
)
def test_app_source_refuses_repositories_before_any_request(
    fake_github, kms_get_client, fake_kms, repositories, error, message
):
    """Bad ``repositories`` are refused before anything is signed or sent: never "every repository"."""
    with pytest.raises(error, match=message):
        GitHubAppTokenSource(APP_ID, KMSSigner(KEY_ARN, region=REGION)).installation_token(
            ORG, permissions=REPOSITORY_PERMISSIONS, repositories=repositories
        )

    assert fake_kms.calls == []
    assert fake_github.requests == []


def test_token_source_without_repositories_refuses_them():
    """A source written against 1.10's interface, without ``repositories``, refuses them rather than ignoring them."""

    class StaticTokenSource(GitHubTokenSource):
        def installation_token(self, github_org_name: str, permissions: Optional[dict] = None) -> str:
            return "token"

    with pytest.raises(TypeError, match="repositories"):
        StaticTokenSource().installation_token(ORG, repositories=REPOSITORIES)  # pylint: disable=unexpected-keyword-arg


def test_kms_client_created_once_for_two_tokens(fake_github, kms_get_client, fake_kms):
    source = GitHubAppTokenSource(APP_ID, KMSSigner(KEY_ARN, region=REGION, role_arn=ROLE_ARN))

    assert source.installation_token(ORG) == TOKEN
    assert source.installation_token(ORG) == TOKEN

    kms_get_client.assert_called_once_with("kms", role_arn=ROLE_ARN, region=REGION)
    # One signature for every request made as the App.
    assert len(fake_kms.calls) == 2 * len(APP_REQUESTS)


@pytest.mark.parametrize(
    ("scope", "overrides", "revoke_status", "error"),
    [
        pytest.param({}, {}, 204, None, id="installation"),
        pytest.param({"repositories": REPOSITORIES}, {}, 204, None, id="repositories"),
        pytest.param(
            {"repositories": REPOSITORIES},
            {"repository_selection": "all", "repositories": None},
            204,
            IHGitHubTokenScopeError,
            id="revoked",
        ),
        pytest.param(
            {"repositories": REPOSITORIES},
            {"repository_selection": "all", "repositories": None},
            403,
            IHGitHubTokenScopeError,
            id="not-revoked",
        ),
    ],
)
def test_no_key_jwt_or_token_in_logs(
    fake_github, signer, app_key, caplog, scope, overrides, revoke_status, error
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    if scope:
        # PyGithub never sees a token for some repositories, so its logger stays at DEBUG too.
        caplog.set_level(logging.DEBUG, logger="github")
    else:
        # PyGithub logs response bodies, the token among them, on the github logger at DEBUG (2.11 and later), as the
        # class's note says; conftest's setup_logging() puts the root logger at DEBUG. This test is about our own
        # logs.
        caplog.set_level(logging.INFO, logger="github")
    # set_level() also sets the level of caplog's handler, so the last call keeps it at DEBUG: every DEBUG record of
    # the other loggers is captured.
    caplog.set_level(logging.DEBUG, logger="urllib3")
    caplog.set_level(logging.DEBUG, logger="infrahouse_core")
    caplog.set_level(logging.DEBUG)
    fake_github.token_body = _repository_token(**overrides)
    fake_github.revoke_status = revoke_status

    if error is None:
        token = GitHubAppTokenSource(APP_ID, signer).installation_token(ORG, **scope)
    else:
        with pytest.raises(error):
            GitHubAppTokenSource(APP_ID, signer).installation_token(ORG, **scope)
        token = TOKEN

    jwts = [request.jwt for request in fake_github.requests if request.method != "DELETE"]
    assert jwts
    assert any(record.levelno == logging.DEBUG for record in caplog.records)
    for secret in [token, app_key.pem, *jwts, *(j.rsplit(".", 1)[1] for j in jwts)]:
        assert secret not in caplog.text


# --- get_tmp_token ---


def test_get_tmp_token_signature_unchanged():
    assert str(inspect.signature(get_tmp_token)) == (
        "(gh_app_id: int, pem_key_secret: str, github_org_name: str, region: str = None, role_arn: str = None) -> str"
    )


def test_get_tmp_token_reads_pem_from_given_secret(fake_github, secrets_get_client, secrets_client, app_key):
    token = get_tmp_token(APP_ID, PEM_SECRET, ORG, region=REGION, role_arn=ROLE_ARN)

    assert token == TOKEN
    secrets_get_client.assert_called_once_with("secretsmanager", role_arn=ROLE_ARN, region=REGION)
    secrets_client.get_secret_value.assert_called_once_with(SecretId=PEM_SECRET)
    assert fake_github.calls == APP_REQUESTS
    for request in fake_github.requests:
        assert _claims(request.jwt, app_key)["iss"] == str(APP_ID)
    assert fake_github.requests[-1].body == {"permissions": {}}


def test_get_tmp_token_no_installation_in_org(fake_github, secrets_get_client):
    fake_github.installations = []

    with pytest.raises(RuntimeError, match=f"^Could not find installation of {APP_ID} in organization {ORG}$"):
        get_tmp_token(APP_ID, PEM_SECRET, ORG)
