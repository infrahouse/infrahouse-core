"""
get_aws_session with credentials AWS rejects, or none at all (issue #162): one actionable error line, exit status 1,
no traceback, and no SSO login.

Against real botocore, with only the HTTP layer faked, so each error comes from botocore on the path ih-* tools take.
"""

import logging
from os import path as osp
from textwrap import dedent

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws import get_aws_session
from infrahouse_core.aws.config import AWSConfig

from .conftest import PROFILE_A, PROFILE_B, write_config

ENVIRONMENT_CREDENTIALS = {
    "AWS_ACCESS_KEY_ID": "ASIAEXPIREDKEYEXAMPLE",
    "AWS_SECRET_ACCESS_KEY": "expired-secret-access-key",
    "AWS_SESSION_TOKEN": "expired-session-token",
}
EXPIRED = (400, "ExpiredToken", "The security token included in the request is expired")
INVALID = (403, "InvalidClientTokenId", "The security token included in the request is invalid.")


# Variables that give botocore credentials from somewhere other than the environment's keys or ~/.aws. The ``home``
# fixture clears the AWS_* variables of a login; a test that needs no credentials at all clears these too.
OTHER_CREDENTIAL_SOURCES = (
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_ROLE_ARN",
    "AWS_ROLE_SESSION_NAME",
)


@pytest.fixture
def no_credentials_elsewhere(home, monkeypatch):  # pylint: disable=unused-argument
    """
    botocore finds no credentials on any machine: no container or web-identity credentials, and no EC2 instance
    metadata service. Applied after ``home``, which clears the environment's keys and profile.
    """
    for name in OTHER_CREDENTIAL_SOURCES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")


@pytest.fixture
def environment_credentials(home, monkeypatch):  # pylint: disable=unused-argument
    """Credentials in the environment, set after ``home`` clears every AWS variable."""
    for name, value in ENVIRONMENT_CREDENTIALS.items():
        monkeypatch.setenv(name, value)


def error_records(caplog):
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


def assert_one_message_and_exit(caplog, capfd, excinfo) -> str:
    """Exit status 1, exactly one error record, no traceback anywhere. Returns the message."""
    assert excinfo.value.code == 1
    [record] = error_records(caplog)
    assert record.exc_info is None
    out, err = capfd.readouterr()
    assert "Traceback" not in out + err
    assert "\n" not in record.getMessage()
    return record.getMessage()


@pytest.mark.parametrize(
    "sts_error, problem",
    [(EXPIRED, "have expired (ExpiredToken)"), (INVALID, "are not valid (InvalidClientTokenId)")],
    ids=["expired", "invalid"],
)
@pytest.mark.usefixtures("environment_credentials")
def test_rejected_environment_credentials(
    aws_config, oidc, fake_aws, caplog, capfd, sts_error, problem
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """The case from the issue: credentials left in the environment by `ih-aws ... credentials -e` expire."""
    fake_aws.sts_error = sts_error

    with pytest.raises(SystemExit) as excinfo:
        get_aws_session(aws_config, None, "us-east-1")

    message = assert_one_message_and_exit(caplog, capfd, excinfo)
    assert message == (
        f"The AWS credentials in the environment (AWS_ACCESS_KEY_ID) {problem}. Refresh them, unset"
        " AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_SESSION_TOKEN, or pass --aws-profile."
    )
    # botocore signed the request with the environment's key, and nothing tried to log in.
    assert f"Credential={ENVIRONMENT_CREDENTIALS['AWS_ACCESS_KEY_ID']}/" in fake_aws.sts_authorizations[0]
    assert not oidc.calls


@pytest.mark.usefixtures("environment_credentials")
def test_rejected_profile_credentials(home, oidc, fake_aws, caplog, capfd):
    """A profile passed explicitly wins over the environment, in botocore and in the message."""
    write_config(home)
    with open(osp.join(home, ".aws", "credentials"), "w", encoding="utf-8") as credentials:
        credentials.write(dedent("""
            [static]
            aws_access_key_id = AKIASTATICKEYEXAMPLE
            aws_secret_access_key = static-secret-access-key
            """))
    fake_aws.sts_error = EXPIRED

    with pytest.raises(SystemExit) as excinfo:
        get_aws_session(AWSConfig(), "static", "us-east-1")

    message = assert_one_message_and_exit(caplog, capfd, excinfo)
    assert message == (
        "The AWS credentials of profile 'static' have expired (ExpiredToken). Refresh the profile's credentials, or"
        " pass another --aws-profile."
    )
    assert "Credential=AKIASTATICKEYEXAMPLE/" in fake_aws.sts_authorizations[0]
    assert not oidc.calls


@pytest.mark.usefixtures("environment_credentials")
def test_other_errors_still_raise(aws_config, fake_aws):
    fake_aws.sts_error = (403, "AccessDenied", "User is not authorized to perform: sts:GetCallerIdentity")

    with pytest.raises(ClientError) as excinfo:
        get_aws_session(aws_config, None, "us-east-1")

    assert excinfo.value.response["Error"]["Code"] == "AccessDenied"


@pytest.mark.usefixtures("no_credentials_elsewhere")
def test_no_credentials_at_all(aws_config, fake_aws, caplog, capfd):
    """No environment credentials, no --aws-profile, no default profile: the hint and the profiles are errors now."""
    with pytest.raises(SystemExit) as excinfo:
        get_aws_session(aws_config, None, "us-east-1")

    message = assert_one_message_and_exit(caplog, capfd, excinfo)
    assert message == (
        "No AWS credentials found: none in the environment, no --aws-profile, and no 'default' profile. Pass"
        f" --aws-profile, or set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY. Available profiles: {PROFILE_A},"
        f" {PROFILE_B}."
    )
    assert not fake_aws.sts_authorizations


@pytest.mark.usefixtures("home", "fake_aws", "no_credentials_elsewhere")
def test_no_credentials_and_no_profiles(caplog, capfd):
    with pytest.raises(SystemExit) as excinfo:
        get_aws_session(AWSConfig(), None, "us-east-1")

    message = assert_one_message_and_exit(caplog, capfd, excinfo)
    assert message.endswith("No AWS profiles are configured.")


@pytest.mark.usefixtures("fake_aws", "no_credentials_elsewhere")
def test_profile_without_credentials(home, caplog, capfd):
    write_config(home)
    with open(osp.join(home, ".aws", "config"), "a", encoding="utf-8") as config:
        config.write("\n[profile bare]\nregion = us-east-1\n")

    with pytest.raises(SystemExit) as excinfo:
        get_aws_session(AWSConfig(), "bare", None)

    message = assert_one_message_and_exit(caplog, capfd, excinfo)
    assert message == (
        "Profile 'bare' has no AWS credentials. Configure them for the profile, or pass another --aws-profile."
        f" Available profiles: {PROFILE_A}, {PROFILE_B}, bare."
    )
