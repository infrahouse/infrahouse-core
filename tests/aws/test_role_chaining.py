"""
Tests for the ``session`` parameter of ``get_session()``, ``get_client()``, ``get_resource()`` and ``assume_role()``
(issue #102), and for the line they log when ``sts:AssumeRole`` fails (issue #68).

Nothing here talks to AWS: the STS clients and the sessions are mocks, and the AWS environment is cleared so a missed
mock can't reach a real account.
"""

import logging
from unittest import mock

import boto3
import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws import assume_role, get_client, get_resource, get_session

ROLE_ARN = "arn:aws:iam::123456789012:role/probe-role"
CREDENTIALS = {
    "AccessKeyId": "ASIAEXAMPLEEXAMPLE",
    "SecretAccessKey": "secret",
    "SessionToken": "token",
}


@pytest.fixture(autouse=True)
def no_aws_environment(monkeypatch, tmp_path):
    """Clear every AWS credential and profile setting the tests could otherwise pick up."""
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
        "AWS_DEFAULT_PROFILE",
        "AWS_DEFAULT_REGION",
        "AWS_REGION",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture
def given_session():
    """The caller's session, e.g. one for the role the target role trusts. Its STS client answers AssumeRole."""
    session = mock.create_autospec(boto3.Session, instance=True)
    session.region_name = "us-west-2"
    session.client.return_value.assume_role.return_value = {"Credentials": CREDENTIALS}
    return session


@pytest.fixture
def default_sts():
    """``boto3.client``, the STS client from the default credentials. Patched so the test can tell it was (not) used."""
    with mock.patch("infrahouse_core.aws.boto3.client") as client:
        client.return_value.assume_role.return_value = {"Credentials": CREDENTIALS}
        yield client


@pytest.fixture
def new_session():
    """``boto3.Session``, the class the assumed-role session is made from."""
    with mock.patch("infrahouse_core.aws.boto3.Session") as session_class:
        # get_session() checks the assumed identity and logs it as JSON.
        session_class.return_value.client.return_value.get_caller_identity.return_value = {
            "Arn": "arn:aws:sts::123456789012:assumed-role/probe-role/probe"
        }
        yield session_class


def _assumed_session_call(region):
    """The call that makes the assumed-role session from ``CREDENTIALS``."""
    return mock.call(
        aws_access_key_id=CREDENTIALS["AccessKeyId"],
        aws_secret_access_key=CREDENTIALS["SecretAccessKey"],
        aws_session_token=CREDENTIALS["SessionToken"],
        region_name=region,
    )


def _access_denied() -> ClientError:
    """What STS answers when the role doesn't trust the caller."""
    return ClientError(
        {
            "Error": {
                "Code": "AccessDenied",
                "Message": "User: arn:aws:sts::123456789012:assumed-role/sso/me is not authorized to perform:"
                " sts:AssumeRole on resource: " + ROLE_ARN,
            }
        },
        "AssumeRole",
    )


# ---------------------------------------------------------------------------
# get_session() with role_arn
# ---------------------------------------------------------------------------


def test_get_session_assumes_role_through_given_session(given_session, default_sts, new_session):
    """With a session, the AssumeRole call is made by that session's STS client, not by the default credentials."""
    result = get_session(role_arn=ROLE_ARN, region="eu-west-1", session_name="probe", session=given_session)

    given_session.client.assert_called_once_with("sts", region_name="eu-west-1")
    given_session.client.return_value.assume_role.assert_called_once_with(RoleArn=ROLE_ARN, RoleSessionName="probe")
    default_sts.assert_not_called()
    assert new_session.call_args_list == [_assumed_session_call("eu-west-1")]
    assert result is new_session.return_value


def test_get_session_chained_region_defaults_to_given_session_region(given_session, default_sts, new_session):
    """Without a region, the chained STS call and the assumed-role session use the given session's region."""
    get_session(role_arn=ROLE_ARN, session_name="probe", session=given_session)

    given_session.client.assert_called_once_with("sts", region_name="us-west-2")
    default_sts.assert_not_called()
    assert new_session.call_args_list == [_assumed_session_call("us-west-2")]


def test_get_session_default_credentials_without_session(default_sts, new_session):
    """Without a session, behaviour is unchanged: the default credentials' STS client assumes the role."""
    result = get_session(role_arn=ROLE_ARN, region="eu-west-1", session_name="probe")

    default_sts.assert_called_once_with("sts", region_name="eu-west-1")
    default_sts.return_value.assume_role.assert_called_once_with(RoleArn=ROLE_ARN, RoleSessionName="probe")
    assert new_session.call_args_list == [_assumed_session_call("eu-west-1")]
    assert result is new_session.return_value


def test_get_session_default_credentials_region_none(default_sts, new_session):
    """Without a session or a region, botocore resolves the region, as before."""
    get_session(role_arn=ROLE_ARN, session_name="probe")

    default_sts.assert_called_once_with("sts", region_name=None)
    assert new_session.call_args_list == [_assumed_session_call(None)]


def test_get_session_session_positional_callers_unaffected(default_sts, new_session):
    """``session`` is the last parameter: the existing positional order still means role, region, session name."""
    get_session(ROLE_ARN, "eu-west-1", "probe")

    default_sts.return_value.assume_role.assert_called_once_with(RoleArn=ROLE_ARN, RoleSessionName="probe")
    assert new_session.call_args_list == [_assumed_session_call("eu-west-1")]


# ---------------------------------------------------------------------------
# get_session() without role_arn
# ---------------------------------------------------------------------------


def test_get_session_returns_given_session_without_role(given_session, default_sts, new_session):
    """With a session and no role, the given session is returned as it is: nothing to assume, nothing new made."""
    assert get_session(session=given_session) is given_session

    given_session.client.assert_not_called()
    default_sts.assert_not_called()
    new_session.assert_not_called()


def test_get_session_returns_given_session_same_region(given_session, new_session):
    """A region equal to the given session's region is honoured by returning that session."""
    assert get_session(region="us-west-2", session=given_session) is given_session
    new_session.assert_not_called()


def test_get_session_rejects_other_region_without_role(given_session, new_session):
    """A session can't change its region, so asking for another one fails instead of returning the wrong region."""
    with pytest.raises(ValueError) as exc_info:
        get_session(region="eu-west-1", session=given_session)

    assert "eu-west-1" in str(exc_info.value)
    assert "us-west-2" in str(exc_info.value)
    new_session.assert_not_called()


def test_get_session_rejects_region_for_session_without_region(given_session):
    """A given session with no region doesn't silently stand in for an explicit region either."""
    given_session.region_name = None
    with pytest.raises(ValueError) as exc_info:
        get_session(region="eu-west-1", session=given_session)

    assert "eu-west-1" in str(exc_info.value)


def test_get_session_without_session_or_role_unchanged(new_session):
    """No session, no role: a new default session for the region, as before."""
    assert get_session(region="eu-west-1") is new_session.return_value
    new_session.assert_called_once_with(region_name="eu-west-1")


# ---------------------------------------------------------------------------
# get_client() / get_resource()
# ---------------------------------------------------------------------------


def test_get_client_chains_through_given_session(given_session, default_sts, new_session):
    """The issue's example: key-tester's session -> assume the probe role -> a KMS client as the probe role."""
    client = get_client("kms", role_arn=ROLE_ARN, region="us-east-1", session_name="probe", session=given_session)

    given_session.client.assert_called_once_with("sts", region_name="us-east-1")
    default_sts.assert_not_called()
    assumed = new_session.return_value
    assumed.client.assert_any_call("kms", region_name="us-east-1", config=None)
    assert client is assumed.client.return_value


def test_get_resource_chains_through_given_session(given_session, default_sts, new_session):
    """get_resource() assumes the role through the given session too."""
    resource = get_resource(
        "dynamodb", role_arn=ROLE_ARN, region="us-east-1", session_name="probe", session=given_session
    )

    given_session.client.assert_called_once_with("sts", region_name="us-east-1")
    default_sts.assert_not_called()
    assumed = new_session.return_value
    assumed.resource.assert_called_once_with("dynamodb", region_name="us-east-1")
    assert resource is assumed.resource.return_value


def test_get_client_from_given_session_without_role(given_session, default_sts, new_session):
    """No role: the client comes from the given session, in the requested region, even one other than the session's."""
    client = get_client("s3", region="eu-west-1", session=given_session)

    given_session.client.assert_called_once_with("s3", region_name="eu-west-1", config=None)
    default_sts.assert_not_called()
    new_session.assert_not_called()
    assert client is given_session.client.return_value


def test_get_client_from_given_session_region_none(given_session):
    """No role, no region: the client is in the given session's region (boto3 falls back to it for None)."""
    get_client("s3", session=given_session)

    given_session.client.assert_called_once_with("s3", region_name=None, config=None)


def test_get_resource_from_given_session_without_role(given_session, new_session):
    """No role: the resource comes from the given session, in the requested region."""
    resource = get_resource("s3", region="eu-west-1", session=given_session)

    given_session.resource.assert_called_once_with("s3", region_name="eu-west-1")
    new_session.assert_not_called()
    assert resource is given_session.resource.return_value


def test_get_client_default_path_unchanged(default_sts, new_session):
    """No session: get_client() assumes the role with the default credentials, as before."""
    client = get_client("ec2", role_arn=ROLE_ARN, region="us-east-1", session_name="probe")

    default_sts.assert_called_once_with("sts", region_name="us-east-1")
    assert client is new_session.return_value.client.return_value


# ---------------------------------------------------------------------------
# assume_role()
# ---------------------------------------------------------------------------


def test_assume_role_through_given_session(given_session, default_sts):
    """assume_role() takes the same session parameter and makes the call with that session's STS client."""
    result = assume_role(ROLE_ARN, region="eu-west-1", session_name="probe", session=given_session)

    given_session.client.assert_called_once_with("sts", region_name="eu-west-1")
    given_session.client.return_value.assume_role.assert_called_once_with(RoleArn=ROLE_ARN, RoleSessionName="probe")
    default_sts.assert_not_called()
    assert result["AWS_ACCESS_KEY_ID"] == CREDENTIALS["AccessKeyId"]
    assert result["AWS_SECRET_ACCESS_KEY"] == CREDENTIALS["SecretAccessKey"]
    assert result["AWS_SESSION_TOKEN"] == CREDENTIALS["SessionToken"]


def test_assume_role_default_credentials_without_session(default_sts):
    """Without a session, assume_role() uses the default credentials, as before."""
    assume_role(ROLE_ARN, region="eu-west-1", session_name="probe")

    default_sts.assert_called_once_with("sts", region_name="eu-west-1")
    default_sts.return_value.assume_role.assert_called_once_with(RoleArn=ROLE_ARN, RoleSessionName="probe")


# ---------------------------------------------------------------------------
# Failure logging (#68)
# ---------------------------------------------------------------------------


def _error_lines(caplog):
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]


def test_assume_role_logs_one_line_on_client_error(default_sts, caplog):
    """A refused AssumeRole logs one line with the role ARN, the error code and message, and re-raises the error."""
    error = _access_denied()
    default_sts.return_value.assume_role.side_effect = error

    with caplog.at_level(logging.DEBUG, logger="infrahouse_core.aws"):
        with pytest.raises(ClientError) as exc_info:
            assume_role(ROLE_ARN, session_name="probe")

    assert exc_info.value is error
    assert _error_lines(caplog) == [
        f"Failed to assume role {ROLE_ARN}: AccessDenied: {error.response['Error']['Message']}",
    ]


@pytest.fixture
def region_disabled(aws_error):
    """STS's modeled ``RegionDisabledException``, built before ``default_sts`` patches ``boto3.client``."""
    return aws_error("sts", "RegionDisabledException")


def test_assume_role_logs_modeled_sts_error(region_disabled, default_sts, caplog):
    """A modeled STS error is logged with the code from the STS model."""
    default_sts.return_value.assume_role.side_effect = region_disabled

    with pytest.raises(ClientError):
        assume_role(ROLE_ARN, session_name="probe")

    assert _error_lines(caplog) == [f"Failed to assume role {ROLE_ARN}: RegionDisabledException: test"]


def test_assume_role_logs_error_without_message(default_sts, caplog):
    """An error with no message still logs one informative line."""
    default_sts.return_value.assume_role.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "AssumeRole")

    with pytest.raises(ClientError):
        assume_role(ROLE_ARN, session_name="probe")

    assert _error_lines(caplog) == [f"Failed to assume role {ROLE_ARN}: AccessDenied: No details provided"]


def test_get_session_logs_same_line_on_client_error(given_session, new_session, caplog):
    """get_session() logs the same line as assume_role() when AssumeRole fails, re-raises, and makes no session."""
    error = _access_denied()
    given_session.client.return_value.assume_role.side_effect = error

    with pytest.raises(ClientError) as exc_info:
        get_session(role_arn=ROLE_ARN, session_name="probe", session=given_session)

    assert exc_info.value is error
    assert _error_lines(caplog) == [
        f"Failed to assume role {ROLE_ARN}: AccessDenied: {error.response['Error']['Message']}",
    ]
    new_session.assert_not_called()


def test_get_client_logs_same_line_on_client_error(default_sts, new_session, caplog):
    """The default-credentials path of get_client() logs the same line on failure."""
    default_sts.return_value.assume_role.side_effect = _access_denied()

    with pytest.raises(ClientError):
        get_client("ec2", role_arn=ROLE_ARN, session_name="probe")

    assert len(_error_lines(caplog)) == 1
    assert _error_lines(caplog)[0].startswith(f"Failed to assume role {ROLE_ARN}: AccessDenied: ")
    new_session.assert_not_called()
