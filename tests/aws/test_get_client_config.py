"""
Tests for ``get_client(config=...)`` (issue #185): the botocore ``Config`` goes to the returned client only. The STS
calls ``get_session()`` makes for ``role_arn`` keep botocore's defaults.

Nothing here talks to AWS: STS and the sessions are mocks, or a real client that is never called, from a session with
dummy credentials.
"""

from unittest import mock

import boto3
import pytest

from infrahouse_core.aws import get_client

ROLE_ARN = "arn:aws:iam::123456789012:role/probe-role"
REGION = "us-east-1"
CREDENTIALS = {
    "AccessKeyId": "ASIAEXAMPLEEXAMPLE",
    "SecretAccessKey": "secret",
    "SessionToken": "token",
}

pytestmark = pytest.mark.usefixtures("no_aws_environment")


@pytest.fixture
def given_session():
    """The caller's session. Its STS client answers AssumeRole."""
    session = mock.create_autospec(boto3.Session, instance=True)
    session.region_name = "us-west-2"
    session.client.return_value.assume_role.return_value = {"Credentials": CREDENTIALS}
    return session


@pytest.fixture
def default_sts():
    """``boto3.client``, the STS client from the default credentials."""
    with mock.patch("infrahouse_core.aws.boto3.client") as client:
        client.return_value.assume_role.return_value = {"Credentials": CREDENTIALS}
        yield client


@pytest.fixture
def new_session():
    """``boto3.Session``: the default session, or the assumed-role session."""
    with mock.patch("infrahouse_core.aws.boto3.Session") as session_class:
        session_class.return_value.client.return_value.get_caller_identity.return_value = {
            "Arn": "arn:aws:sts::123456789012:assumed-role/probe-role/probe"
        }
        yield session_class


def test_config_given_session_without_role(given_session, bounded_config):
    """No role_arn, a session: its client() gets the config."""
    client = get_client("autoscaling", region=REGION, session=given_session, config=bounded_config)

    given_session.client.assert_called_once_with("autoscaling", region_name=REGION, config=bounded_config)
    assert client is given_session.client.return_value


def test_config_default_session_without_role(default_sts, new_session, bounded_config):
    """No role_arn, no session: the default session's client() gets the config. No STS call is made."""
    client = get_client("autoscaling", region=REGION, config=bounded_config)

    new_session.assert_called_once_with(region_name=REGION)
    new_session.return_value.client.assert_called_once_with("autoscaling", region_name=REGION, config=bounded_config)
    default_sts.assert_not_called()
    assert client is new_session.return_value.client.return_value


def test_config_with_role_default_credentials(default_sts, new_session, bounded_config):
    """role_arn: the returned client gets the config; AssumeRole and the identity check keep botocore's defaults."""
    client = get_client("autoscaling", role_arn=ROLE_ARN, region=REGION, session_name="probe", config=bounded_config)

    default_sts.assert_called_once_with("sts", region_name=REGION)
    assert new_session.return_value.client.call_args_list == [
        mock.call("sts", region_name=REGION),
        mock.call("autoscaling", region_name=REGION, config=bounded_config),
    ]
    assert client is new_session.return_value.client.return_value


def test_config_with_role_chained_through_session(given_session, default_sts, new_session, bounded_config):
    """role_arn and a session: the chained AssumeRole keeps botocore's defaults; the returned client gets the config."""
    get_client(
        "autoscaling",
        role_arn=ROLE_ARN,
        region=REGION,
        session_name="probe",
        session=given_session,
        config=bounded_config,
    )

    given_session.client.assert_called_once_with("sts", region_name=REGION)
    default_sts.assert_not_called()
    assert new_session.return_value.client.call_args_list == [
        mock.call("sts", region_name=REGION),
        mock.call("autoscaling", region_name=REGION, config=bounded_config),
    ]


def test_without_config(given_session):
    """No config: client() gets what it gets on main, and config=None, botocore's default."""
    get_client("autoscaling", region=REGION, session=given_session)

    given_session.client.assert_called_once_with("autoscaling", region_name=REGION, config=None)


def test_config_is_keyword_only(given_session, bounded_config):
    """config can't be passed positionally."""
    with pytest.raises(TypeError):
        get_client(
            "autoscaling", None, REGION, None, given_session, bounded_config
        )  # pylint: disable=too-many-function-args
    given_session.client.assert_not_called()


def test_real_client_has_config(dummy_session, bounded_config):
    """The real client get_client() returns carries the Config's timeouts and its single attempt."""
    client = get_client("autoscaling", session=dummy_session, config=bounded_config)

    assert client.meta.config.connect_timeout == 2
    assert client.meta.config.read_timeout == 5
    assert client.meta.config.retries["total_max_attempts"] == 1
