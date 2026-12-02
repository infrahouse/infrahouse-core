"""Tests for ELBListener.exists and ELBListener.delete()."""

import logging
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws import ELBListener
from infrahouse_core.aws.elb_listener import ELBListener as ELBListenerFromModule

LISTENER_ARN = (
    "arn:aws:elasticloadbalancing:us-east-1:123456789012:listener/net/my-nlb/2c38920f24ba9420/0edddfebea2c3f17"
)


def _make_client_error(code, message="test"):
    """Helper to create a ClientError with a specific error code."""
    return ClientError({"Error": {"Code": code, "Message": message}}, "test_operation")


def test_exported_from_aws_package():
    """ELBListener is exported from infrahouse_core.aws."""
    assert ELBListener is ELBListenerFromModule


# -- listener_arn property ----------------------------------------------------


def test_listener_arn():
    """listener_arn returns the ARN passed to the constructor."""
    listener = ELBListener(LISTENER_ARN)
    assert listener.listener_arn == LISTENER_ARN


# -- exists -------------------------------------------------------------------


def test_exists_true():
    """exists returns True when the listener is found."""
    listener = ELBListener(LISTENER_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.describe_listeners.return_value = {"Listeners": [{"ListenerArn": LISTENER_ARN}]}

    with mock.patch.object(ELBListener, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        assert listener.exists is True
        mock_client.describe_listeners.assert_called_once_with(ListenerArns=[LISTENER_ARN])


def test_exists_not_found(elbv2_error):
    """exists returns False when ListenerNotFoundException is raised."""
    listener = ELBListener(LISTENER_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.describe_listeners.side_effect = elbv2_error("ListenerNotFoundException")

    with mock.patch.object(ELBListener, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        assert listener.exists is False


def test_exists_unexpected_error():
    """Unexpected errors from describe_listeners are re-raised."""
    listener = ELBListener(LISTENER_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.describe_listeners.side_effect = _make_client_error("AccessDenied")

    with mock.patch.object(ELBListener, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(ClientError) as exc_info:
            _ = listener.exists
        assert exc_info.value.response["Error"]["Code"] == "AccessDenied"


# -- delete -------------------------------------------------------------------


def test_delete(caplog):
    """delete() calls delete_listener with the correct ARN and logs it."""
    listener = ELBListener(LISTENER_ARN, region="us-east-1")
    mock_client = mock.MagicMock()

    with mock.patch.object(ELBListener, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with caplog.at_level(logging.INFO, logger="infrahouse_core.aws.elb_listener"):
            listener.delete()

    mock_client.delete_listener.assert_called_once_with(ListenerArn=LISTENER_ARN)
    assert f"Deleted listener {LISTENER_ARN}" in caplog.text


def test_delete_not_found(elbv2_error, caplog):
    """delete() on a non-existent listener is a no-op."""
    listener = ELBListener(LISTENER_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.delete_listener.side_effect = elbv2_error("ListenerNotFoundException")

    with mock.patch.object(ELBListener, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with caplog.at_level(logging.INFO, logger="infrahouse_core.aws.elb_listener"):
            listener.delete()  # Should not raise

    assert f"Listener {LISTENER_ARN} does not exist." in caplog.text


def test_delete_in_use(elbv2_error):
    """delete() re-raises ResourceInUseException: the listener is still there."""
    listener = ELBListener(LISTENER_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.delete_listener.side_effect = elbv2_error("ResourceInUseException")

    with mock.patch.object(ELBListener, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(ClientError) as exc_info:
            listener.delete()
        assert exc_info.value.response["Error"]["Code"] == "ResourceInUse"


def test_delete_unexpected_error():
    """delete() re-raises unexpected errors."""
    listener = ELBListener(LISTENER_ARN, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.delete_listener.side_effect = _make_client_error("AccessDenied")

    with mock.patch.object(ELBListener, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(ClientError) as exc_info:
            listener.delete()
        assert exc_info.value.response["Error"]["Code"] == "AccessDenied"
