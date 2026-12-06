"""Tests for EMRServerlessApplication.exists and EMRServerlessApplication.delete()."""

from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.emr_serverless_application import EMRServerlessApplication

APP_ID = "00g2g3qttanqf409"
MODULE = "infrahouse_core.aws.emr_serverless_application"


@pytest.fixture(name="clock")
def fixture_clock(fake_clock):
    """Patch the module's ``monotonic`` and ``sleep`` with a fake clock, so the wait doesn't sleep."""
    return fake_clock(MODULE)


def _make_client_error(code, message="test"):
    return ClientError({"Error": {"Code": code, "Message": message}}, "test_operation")


def test_application_id():
    app = EMRServerlessApplication(APP_ID)
    assert app.application_id == APP_ID


def test_exists_true():
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_application.return_value = {"application": {"state": "CREATED"}}
    with mock.patch.object(
        EMRServerlessApplication, "_client", new_callable=mock.PropertyMock, return_value=mock_client
    ):
        assert app.exists is True
    mock_client.get_application.assert_called_once_with(applicationId=APP_ID)


def test_exists_false_not_found():
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_application.side_effect = _make_client_error("ResourceNotFoundException")
    with mock.patch.object(
        EMRServerlessApplication, "_client", new_callable=mock.PropertyMock, return_value=mock_client
    ):
        assert app.exists is False


def test_exists_false_terminated():
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_application.return_value = {"application": {"state": "TERMINATED"}}
    with mock.patch.object(
        EMRServerlessApplication, "_client", new_callable=mock.PropertyMock, return_value=mock_client
    ):
        assert app.exists is False


def test_delete_stopped():
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_application.return_value = {"application": {"state": "STOPPED"}}
    with mock.patch.object(
        EMRServerlessApplication, "_client", new_callable=mock.PropertyMock, return_value=mock_client
    ):
        app.delete()
    mock_client.delete_application.assert_called_once_with(applicationId=APP_ID)
    mock_client.stop_application.assert_not_called()


def test_delete_not_found():
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_application.side_effect = _make_client_error("ResourceNotFoundException")
    with mock.patch.object(
        EMRServerlessApplication, "_client", new_callable=mock.PropertyMock, return_value=mock_client
    ):
        app.delete()  # Should not raise
    mock_client.delete_application.assert_not_called()


def test_delete_unexpected_error():
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_application.side_effect = _make_client_error("AccessDeniedException")
    with mock.patch.object(
        EMRServerlessApplication, "_client", new_callable=mock.PropertyMock, return_value=mock_client
    ):
        with pytest.raises(ClientError) as exc_info:
            app.delete()
        assert exc_info.value.response["Error"]["Code"] == "AccessDeniedException"


# -- stop, then delete: _wait_for_stopped ----------------------------------------


def _state(state):
    return {"application": {"state": state}}


def _patched_client(mock_client):
    return mock.patch.object(
        EMRServerlessApplication, "_client", new_callable=mock.PropertyMock, return_value=mock_client
    )


def test_delete_started_stops_then_deletes(clock):
    """delete() stops a STARTED application, waits for STOPPED, then deletes it."""
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_application.side_effect = [_state("STARTED"), _state("STOPPING"), _state("STOPPED")]
    with _patched_client(mock_client):
        app.delete()
    mock_client.stop_application.assert_called_once_with(applicationId=APP_ID)
    mock_client.delete_application.assert_called_once_with(applicationId=APP_ID)
    assert clock.sleeps == [5]


def test_delete_started_never_stops(clock):
    """delete() raises the wait's TimeoutError, and doesn't try to delete an application that is not STOPPED."""
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_application.side_effect = [_state("STARTED")] + [_state("STOPPING")] * 100
    with _patched_client(mock_client):
        with pytest.raises(TimeoutError, match=APP_ID):
            app.delete()
    mock_client.delete_application.assert_not_called()
    assert sum(clock.sleeps) == 120


def test_wait_for_stopped_raises_at_the_deadline(clock):
    """_wait_for_stopped raises TimeoutError at the deadline, naming the application and its state."""
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_application.return_value = _state("STOPPING")
    start = clock.now
    with _patched_client(mock_client):
        with pytest.raises(TimeoutError) as exc_info:
            app._wait_for_stopped()  # pylint: disable=protected-access
    assert clock.now == start + 120
    message = str(exc_info.value)
    assert APP_ID in message
    assert "120 seconds" in message
    assert "STOPPING" in message


def test_wait_for_stopped_never_sleeps_past_the_deadline(clock, monkeypatch):
    """With 12 seconds to wait and 5-second polls, the last sleep is cut to the 2 seconds left."""
    monkeypatch.setattr(f"{MODULE}._STOP_TIMEOUT", 12)
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_application.return_value = _state("STOPPING")
    with _patched_client(mock_client):
        with pytest.raises(TimeoutError, match="12 seconds"):
            app._wait_for_stopped()  # pylint: disable=protected-access
    assert clock.sleeps == [5, 5, 2]


def test_wait_for_stopped_call_uses_up_the_time(clock):
    """A get_application that returns STOPPING after the deadline ends in TimeoutError, without a sleep."""
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()

    def _slow_call(**_):
        clock.advance(120)
        return _state("STOPPING")

    mock_client.get_application.side_effect = _slow_call
    with _patched_client(mock_client):
        with pytest.raises(TimeoutError, match="STOPPING"):
            app._wait_for_stopped()  # pylint: disable=protected-access
    assert not clock.sleeps
    assert mock_client.get_application.call_count == 1


def test_wait_for_stopped_returns_stopped_read_after_the_deadline(clock):
    """A STOPPED state read after the deadline is returned, not turned into a timeout."""
    app = EMRServerlessApplication(APP_ID, region="us-east-1")
    mock_client = mock.MagicMock()

    def _slow_call(**_):
        clock.advance(121)
        return _state("STOPPED")

    mock_client.get_application.side_effect = _slow_call
    with _patched_client(mock_client):
        app._wait_for_stopped()  # pylint: disable=protected-access
    mock_client.get_application.assert_called_once_with(applicationId=APP_ID)
