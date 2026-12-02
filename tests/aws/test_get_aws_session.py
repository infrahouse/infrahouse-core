"""Tests for get_aws_session() profile handling (issue #113)."""

import logging
from unittest import mock

import pytest
from botocore.exceptions import (
    ClientError,
    InvalidConfigError,
    NoCredentialsError,
    NoRegionError,
    SSOError,
    SSOTokenLoadError,
    TokenRetrievalError,
    UnauthorizedSSOTokenError,
)

from infrahouse_core.aws import get_aws_session
from infrahouse_core.aws.config import AWSConfig


def test_get_aws_session_passes_profile_on_success_path():
    """
    When get_caller_identity() succeeds (SSO token already valid),
    get_aws_session() must return a session with the requested profile_name.

    Regression test for https://github.com/infrahouse/infrahouse-core/issues/113
    """
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["profile-a", "profile-b"]

    with mock.patch("infrahouse_core.aws.get_aws_client") as mock_get_client:
        # Simulate successful get_caller_identity (SSO token is valid)
        mock_sts = mock.MagicMock()
        mock_sts.get_caller_identity.return_value = {"Arn": "arn:aws:iam::123456789012:user/test"}
        mock_get_client.return_value = mock_sts

        with mock.patch("infrahouse_core.aws.boto3.Session") as mock_session_cls:
            mock_session = mock.MagicMock()
            mock_session_cls.return_value = mock_session

            result = get_aws_session(mock_config, "profile-a", "us-west-2")

            # The key assertion: profile_name must be passed
            mock_session_cls.assert_called_once_with(region_name="us-west-2", profile_name="profile-a")
            assert result is mock_session


def test_get_aws_session_passes_default_profile_when_none():
    """
    When aws_profile is None, no env credentials, and 'default' exists in config,
    the session should use 'default' as profile_name.
    """
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["default", "other"]

    env_patch = mock.patch.dict("os.environ", {}, clear=True)
    with env_patch, mock.patch("infrahouse_core.aws.get_aws_client") as mock_get_client:
        mock_sts = mock.MagicMock()
        mock_sts.get_caller_identity.return_value = {"Arn": "arn:aws:iam::123456789012:user/test"}
        mock_get_client.return_value = mock_sts

        with mock.patch("infrahouse_core.aws.boto3.Session") as mock_session_cls:
            mock_session = mock.MagicMock()
            mock_session_cls.return_value = mock_session

            result = get_aws_session(mock_config, None, "us-east-1")

            mock_session_cls.assert_called_once_with(region_name="us-east-1", profile_name="default")
            assert result is mock_session


def test_get_aws_session_env_credentials_override_default_profile():
    """
    When aws_profile is None but AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY
    are set in the environment, the default profile must NOT be used.

    Regression test for https://github.com/infrahouse/infrahouse-core/issues/115
    """
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["default", "other"]

    env_vars = {
        "AWS_ACCESS_KEY_ID": "AKIAIOSFODNN7EXAMPLE",
        "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "AWS_SESSION_TOKEN": "FwoGZXIvYXdzEBYaDCmphExample",
    }
    env_patch = mock.patch.dict("os.environ", env_vars, clear=True)
    with env_patch, mock.patch("infrahouse_core.aws.get_aws_client") as mock_get_client:
        mock_sts = mock.MagicMock()
        mock_sts.get_caller_identity.return_value = {"Arn": "arn:aws:sts::123456789012:assumed-role/MyRole/session"}
        mock_get_client.return_value = mock_sts

        with mock.patch("infrahouse_core.aws.boto3.Session") as mock_session_cls:
            mock_session = mock.MagicMock()
            mock_session_cls.return_value = mock_session

            result = get_aws_session(mock_config, None, "us-west-1")

            # profile_name must be None so boto3 uses env credentials
            mock_session_cls.assert_called_once_with(region_name="us-west-1", profile_name=None)
            assert result is mock_session


# --- Falling back to aws_sso_login (issue #141) ---

SSO_ERRORS = [
    pytest.param(SSOTokenLoadError(error_msg="Token for my-sso does not exist"), id="SSOTokenLoadError"),
    pytest.param(UnauthorizedSSOTokenError(), id="UnauthorizedSSOTokenError"),
    pytest.param(SSOError(), id="SSOError"),
    pytest.param(
        TokenRetrievalError(provider="sso", error_msg="Token has expired and refresh failed"), id="TokenRetrievalError"
    ),
]

OTHER_ERRORS = [
    # A token file that isn't JSON, or that holds `null`: see tests/aws/sso_login/test_botocore_contract.py.
    pytest.param(KeyError("0123abcd"), id="KeyError"),
    pytest.param(TypeError("argument of type 'NoneType' is not iterable"), id="TypeError"),
    pytest.param(
        ClientError({"Error": {"Code": "AccessDenied", "Message": "nope"}}, "GetCallerIdentity"), id="ClientError"
    ),
    pytest.param(NoRegionError(), id="NoRegionError"),
    pytest.param(InvalidConfigError(error_msg="The specified sso-session does not exist"), id="InvalidConfigError"),
]


def _sts_clients(first_error):
    """get_aws_client() side effect: the first STS call fails, the call with the SSO session succeeds."""
    failing = mock.MagicMock()
    failing.get_caller_identity.side_effect = first_error
    working = mock.MagicMock()
    working.get_caller_identity.return_value = {"Arn": "arn:aws:sts::123456789012:assumed-role/Admin/me"}
    return [failing, working]


@pytest.mark.parametrize("error", SSO_ERRORS)
@pytest.mark.parametrize("use_device_code", [False, True])
def test_get_aws_session_falls_back_to_sso_login(error, use_device_code):
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["dev", "prod"]
    sso_session = mock.MagicMock(name="sso session")

    with (
        mock.patch("infrahouse_core.aws.get_aws_client", side_effect=_sts_clients(error)) as get_client,
        mock.patch("infrahouse_core.aws.aws_sso_login", return_value=sso_session) as login,
    ):
        result = get_aws_session(mock_config, "dev", "us-west-2", use_device_code=use_device_code)

    assert result is sso_session
    login.assert_called_once_with(mock_config, "dev", region="us-west-2", use_device_code=use_device_code)
    assert get_client.call_args_list[1] == mock.call("sts", "dev", "us-west-2", session=sso_session)


def test_get_aws_session_use_device_code_defaults_to_false():
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["dev"]

    with (
        mock.patch(
            "infrahouse_core.aws.get_aws_client", side_effect=_sts_clients(SSOTokenLoadError(error_msg="missing"))
        ),
        mock.patch("infrahouse_core.aws.aws_sso_login") as login,
    ):
        get_aws_session(mock_config, "dev", "us-west-2")

    login.assert_called_once_with(mock_config, "dev", region="us-west-2", use_device_code=False)


@pytest.mark.parametrize("error", OTHER_ERRORS)
def test_get_aws_session_does_not_fall_back_on_other_errors(error):
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["dev"]

    with (
        mock.patch("infrahouse_core.aws.get_aws_client", side_effect=_sts_clients(error)),
        mock.patch("infrahouse_core.aws.aws_sso_login") as login,
    ):
        with pytest.raises(type(error)):
            get_aws_session(mock_config, "dev", "us-west-2")

    login.assert_not_called()


@pytest.mark.parametrize("error", SSO_ERRORS)
def test_get_aws_session_without_profile_exits(error):
    """With no profile there is nothing to log in to; ih-aws asks for --aws-profile, as before."""
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["dev", "prod"]

    with (
        mock.patch.dict("os.environ", {}, clear=True),
        mock.patch("infrahouse_core.aws.get_aws_client", side_effect=_sts_clients(error)),
        mock.patch("infrahouse_core.aws.aws_sso_login") as login,
    ):
        with pytest.raises(SystemExit):
            get_aws_session(mock_config, None, "us-west-2")

    login.assert_not_called()


# --- Credentials AWS rejects, or none at all (issue #162) ---


def _credential_error(code):
    return ClientError({"Error": {"Code": code, "Message": "test"}}, "GetCallerIdentity")


CREDENTIAL_ERRORS = [
    pytest.param("ExpiredToken", "have expired", id="ExpiredToken"),
    pytest.param("ExpiredTokenException", "have expired", id="ExpiredTokenException"),
    pytest.param("InvalidClientTokenId", "are not valid", id="InvalidClientTokenId"),
    pytest.param("UnrecognizedClientException", "are not valid", id="UnrecognizedClientException"),
]


def _exit_message(caplog, mock_config, profile, error, env):
    """Run get_aws_session() with STS failing with ``error``; return the one error message it logged."""
    caplog.set_level(logging.INFO)
    with (
        mock.patch.dict("os.environ", env, clear=True),
        mock.patch("infrahouse_core.aws.get_aws_client", side_effect=_sts_clients(error)),
        mock.patch("infrahouse_core.aws.aws_sso_login") as login,
    ):
        with pytest.raises(SystemExit) as excinfo:
            get_aws_session(mock_config, profile, "us-west-2")

    assert excinfo.value.code == 1
    login.assert_not_called()
    [record] = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert record.exc_info is None
    return record.getMessage()


def test_sts_model_code_for_expired_token(aws_error, monkeypatch):
    """ExpiredTokenException is STS's one modelled credential error; botocore gives it the code the module handles."""
    # aws_error builds a client with explicit keys; a profile in the environment must not get in the way.
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_PROFILE", raising=False)
    error = aws_error("sts", "ExpiredTokenException")

    assert error.response["Error"]["Code"] == "ExpiredTokenException"


@pytest.mark.parametrize("code, problem", CREDENTIAL_ERRORS)
def test_rejected_environment_credentials_exit(caplog, code, problem):
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["default", "dev"]
    env = {"AWS_ACCESS_KEY_ID": "AKIAEXAMPLE", "AWS_SECRET_ACCESS_KEY": "secret"}

    message = _exit_message(caplog, mock_config, None, _credential_error(code), env)

    assert message == (
        f"The AWS credentials in the environment (AWS_ACCESS_KEY_ID) {problem} ({code}). Refresh them, unset"
        " AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY and AWS_SESSION_TOKEN, or pass --aws-profile."
    )


@pytest.mark.parametrize("code, problem", CREDENTIAL_ERRORS)
def test_rejected_profile_credentials_exit(caplog, code, problem):
    """With a profile, botocore ignores environment credentials, and so does the message."""
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["dev"]
    env = {"AWS_ACCESS_KEY_ID": "AKIAEXAMPLE", "AWS_SECRET_ACCESS_KEY": "secret"}

    message = _exit_message(caplog, mock_config, "dev", _credential_error(code), env)

    assert message == (
        f"The AWS credentials of profile 'dev' {problem} ({code}). Refresh the profile's credentials, or pass"
        " another --aws-profile."
    )


def test_rejected_default_profile_credentials_name_the_profile(caplog):
    """No --aws-profile and no environment credentials: get_aws_session() picks 'default', and the message says so."""
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["default"]

    message = _exit_message(caplog, mock_config, None, _credential_error("ExpiredToken"), {})

    assert message.startswith("The AWS credentials of profile 'default' have expired (ExpiredToken).")


def test_rejected_aws_profile_credentials_name_the_profile(caplog):
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["dev"]

    message = _exit_message(caplog, mock_config, None, _credential_error("ExpiredToken"), {"AWS_PROFILE": "dev"})

    assert message == (
        "The AWS credentials of profile 'dev' (from AWS_PROFILE) have expired (ExpiredToken). Refresh the profile's"
        " credentials, or pass --aws-profile."
    )


def test_rejected_credentials_from_elsewhere(caplog):
    """Neither a profile nor the environment: e.g. an instance or container role."""
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["dev"]

    message = _exit_message(caplog, mock_config, None, _credential_error("InvalidClientTokenId"), {})

    assert message == (
        "The AWS credentials botocore found (no profile, none in the environment) are not valid"
        " (InvalidClientTokenId). Pass --aws-profile."
    )


def test_missing_credentials_message_is_an_error(caplog):
    """The hint and the profiles used to be INFO, hidden without --debug; now they are in the one error line."""
    mock_config = mock.MagicMock(spec=AWSConfig)
    mock_config.profiles = ["dev", "prod"]

    message = _exit_message(caplog, mock_config, None, NoCredentialsError(), {})

    assert "Pass --aws-profile" in message
    assert message.endswith("Available profiles: dev, prod.")
    assert not [record for record in caplog.records if record.levelno < logging.ERROR and "profile" in record.msg]
