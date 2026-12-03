"""
Tests for ``ASG(client_config=...)``: the botocore ``Config`` of the group's Auto Scaling client, on both client
paths (issue #185).

No test calls AWS: the clients are mocks, or real clients that are never called, from a session with dummy
credentials.
"""

# pylint: disable=protected-access

from unittest import mock

import pytest

from infrahouse_core.aws.asg import ASG

REGION = "us-west-2"
ROLE_ARN = "arn:aws:iam::ACCOUNT-ID:role/probe-role"

pytestmark = pytest.mark.usefixtures("no_aws_environment")


# ---------------------------------------------------------------------------
# The calls each path makes
# ---------------------------------------------------------------------------


@mock.patch("infrahouse_core.aws.asg.get_client")
def test_session_path_passes_config(mock_get_client, bounded_config):
    """With session=, the client comes from session.client(), with config=<the Config>."""
    session = mock.MagicMock()

    client = ASG("my-asg", region=REGION, session=session, client_config=bounded_config)._autoscaling_client

    session.client.assert_called_once_with("autoscaling", region_name=REGION, config=bounded_config)
    mock_get_client.assert_not_called()
    assert client is session.client.return_value


@mock.patch("infrahouse_core.aws.asg.get_client")
def test_get_client_path_passes_config(mock_get_client, bounded_config):
    """Without session=, the client comes from get_client(), with config=<the Config>."""
    client = ASG("my-asg", region=REGION, role_arn=ROLE_ARN, client_config=bounded_config)._autoscaling_client

    mock_get_client.assert_called_once_with("autoscaling", region=REGION, role_arn=ROLE_ARN, config=bounded_config)
    assert client is mock_get_client.return_value


@mock.patch("infrahouse_core.aws.asg.get_client")
def test_session_path_without_config(mock_get_client):
    """No client_config: session.client() gets what it gets on main, and config=None, botocore's default."""
    session = mock.MagicMock()

    ASG("my-asg", region=REGION, session=session)._autoscaling_client  # pylint: disable=expression-not-assigned

    session.client.assert_called_once_with("autoscaling", region_name=REGION, config=None)
    mock_get_client.assert_not_called()


@mock.patch("infrahouse_core.aws.asg.get_client")
def test_get_client_path_without_config(mock_get_client):
    """No client_config: get_client() gets what it gets on main, and config=None, its default."""
    ASG("my-asg", region=REGION, role_arn=ROLE_ARN)._autoscaling_client  # pylint: disable=expression-not-assigned

    mock_get_client.assert_called_once_with("autoscaling", region=REGION, role_arn=ROLE_ARN, config=None)


def test_client_config_is_keyword_only(bounded_config):
    """client_config can't be passed positionally."""
    with pytest.raises(TypeError):
        ASG("my-asg", REGION, ROLE_ARN, None, bounded_config)  # pylint: disable=too-many-function-args


# ---------------------------------------------------------------------------
# Real clients: the Config reaches botocore
# ---------------------------------------------------------------------------


def test_session_path_real_client_has_config(dummy_session, bounded_config):
    """The session path's real Auto Scaling client carries the Config's timeouts and its single attempt."""
    client = ASG("my-asg", region=REGION, session=dummy_session, client_config=bounded_config)._autoscaling_client

    assert client.meta.service_model.service_name == "autoscaling"
    assert client.meta.region_name == REGION
    assert client.meta.config.connect_timeout == 2
    assert client.meta.config.read_timeout == 5
    assert client.meta.config.retries["total_max_attempts"] == 1


def test_get_client_path_real_client_has_config(dummy_session, bounded_config):
    """get_client()'s real Auto Scaling client, from the session get_session() returns, carries the Config."""
    with mock.patch("infrahouse_core.aws.get_session", return_value=dummy_session) as get_session:
        client = ASG("my-asg", region=REGION, client_config=bounded_config)._autoscaling_client

    get_session.assert_called_once()
    assert client.meta.service_model.service_name == "autoscaling"
    assert client.meta.region_name == REGION
    assert client.meta.config.connect_timeout == 2
    assert client.meta.config.read_timeout == 5
    assert client.meta.config.retries["total_max_attempts"] == 1


def test_real_client_without_config_is_a_plain_client(dummy_session):
    """No client_config: the client's settings are those of a plain Auto Scaling client from the same session, as
    on main, whatever SDK settings the environment holds."""
    client = ASG("my-asg", region=REGION, session=dummy_session)._autoscaling_client
    plain = dummy_session.client("autoscaling", region_name=REGION)

    assert client.meta.config.connect_timeout == plain.meta.config.connect_timeout
    assert client.meta.config.read_timeout == plain.meta.config.read_timeout
    assert client.meta.config.retries == plain.meta.config.retries
