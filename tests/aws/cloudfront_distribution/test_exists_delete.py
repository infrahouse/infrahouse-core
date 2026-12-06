"""Tests for CloudFrontDistribution.exists, enable/disable, and delete()."""

from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.cloudfront_distribution import CloudFrontDistribution

DIST_ID = "E1A2B3C4D5E6F7"
MODULE = "infrahouse_core.aws.cloudfront_distribution"


@pytest.fixture(name="clock")
def fixture_clock(fake_clock):
    """Patch the module's ``monotonic`` and ``sleep`` with a fake clock, so the wait doesn't sleep."""
    return fake_clock(MODULE)


def _make_client_error(code, message="test"):
    """Helper to create a ClientError with a specific error code."""
    return ClientError({"Error": {"Code": code, "Message": message}}, "test_operation")


def _config_response(enabled, etag="ETAG1"):
    """Return a mock get_distribution_config response."""
    return {
        "DistributionConfig": {"Enabled": enabled, "CallerReference": "ref-1"},
        "ETag": etag,
    }


# -- properties ---------------------------------------------------------------


def test_distribution_id():
    """distribution_id returns the ID passed to the constructor."""
    dist = CloudFrontDistribution(DIST_ID)
    assert dist.distribution_id == DIST_ID


# -- exists -------------------------------------------------------------------


def test_exists_true():
    """exists returns True when the distribution is found."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution.return_value = {"Distribution": {"Id": DIST_ID, "Status": "Deployed"}}

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        assert dist.exists is True
        mock_client.get_distribution.assert_called_once_with(Id=DIST_ID)


def test_exists_not_found():
    """exists returns False when NoSuchDistribution is raised."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution.side_effect = _make_client_error("NoSuchDistribution")

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        assert dist.exists is False


def test_exists_unexpected_error():
    """Unexpected errors are re-raised."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution.side_effect = _make_client_error("AccessDenied")

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(ClientError) as exc_info:
            _ = dist.exists
        assert exc_info.value.response["Error"]["Code"] == "AccessDenied"


# -- enable / disable --------------------------------------------------------


def test_enable_already_enabled():
    """enable() is a no-op when the distribution is already enabled."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution_config.return_value = _config_response(enabled=True)

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        dist.enable()

    mock_client.update_distribution.assert_not_called()


def test_enable_disabled_distribution():
    """enable() enables a disabled distribution."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution_config.return_value = _config_response(enabled=False)
    mock_client.update_distribution.return_value = {"ETag": "ETAG2"}

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        dist.enable()

    mock_client.update_distribution.assert_called_once()
    call_kwargs = mock_client.update_distribution.call_args[1]
    assert call_kwargs["DistributionConfig"]["Enabled"] is True
    assert call_kwargs["IfMatch"] == "ETAG1"


def test_disable_already_disabled():
    """disable() is a no-op when the distribution is already disabled."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution_config.return_value = _config_response(enabled=False)

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        dist.disable()

    mock_client.update_distribution.assert_not_called()


def test_disable_enabled_distribution():
    """disable() disables an enabled distribution."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution_config.return_value = _config_response(enabled=True)
    mock_client.update_distribution.return_value = {"ETag": "ETAG2"}

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        dist.disable()

    mock_client.update_distribution.assert_called_once()
    call_kwargs = mock_client.update_distribution.call_args[1]
    assert call_kwargs["DistributionConfig"]["Enabled"] is False
    assert call_kwargs["IfMatch"] == "ETAG1"


# -- delete -------------------------------------------------------------------


def test_delete_already_disabled(clock):
    """delete() skips the disable step if the distribution is already disabled."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()

    # get_distribution_config – called by disable() then by delete() for ETag
    mock_client.get_distribution_config.side_effect = [
        _config_response(enabled=False, etag="ETAG1"),
        _config_response(enabled=False, etag="ETAG1"),
    ]
    # get_distribution – Deployed status
    mock_client.get_distribution.return_value = {"Distribution": {"Id": DIST_ID, "Status": "Deployed"}}

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        dist.delete()

    assert not clock.sleeps

    mock_client.update_distribution.assert_not_called()
    mock_client.delete_distribution.assert_called_once_with(Id=DIST_ID, IfMatch="ETAG1")


def test_delete_enabled_distribution(clock):
    """delete() disables, waits, then deletes an enabled distribution."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()

    # get_distribution_config – first call (disable), second call (re-fetch ETag)
    mock_client.get_distribution_config.side_effect = [
        _config_response(enabled=True, etag="ETAG1"),
        _config_response(enabled=False, etag="ETAG3"),
    ]
    # update_distribution returns new ETag
    mock_client.update_distribution.return_value = {"ETag": "ETAG2"}
    # get_distribution – Deployed (for _wait_until_deployed)
    mock_client.get_distribution.return_value = {"Distribution": {"Id": DIST_ID, "Status": "Deployed"}}

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        dist.delete()

    assert not clock.sleeps

    # Should have disabled the distribution
    mock_client.update_distribution.assert_called_once()
    call_kwargs = mock_client.update_distribution.call_args[1]
    assert call_kwargs["DistributionConfig"]["Enabled"] is False
    assert call_kwargs["IfMatch"] == "ETAG1"

    # Should delete with the re-fetched ETag
    mock_client.delete_distribution.assert_called_once_with(Id=DIST_ID, IfMatch="ETAG3")


def test_delete_not_found():
    """delete() on a non-existent distribution is a no-op."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution_config.side_effect = _make_client_error("NoSuchDistribution")

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        dist.delete()  # Should not raise

    mock_client.delete_distribution.assert_not_called()


def test_delete_unexpected_error():
    """delete() re-raises unexpected errors."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution_config.side_effect = _make_client_error("AccessDenied")

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(ClientError) as exc_info:
            dist.delete()
        assert exc_info.value.response["Error"]["Code"] == "AccessDenied"


# -- _wait_until_deployed -----------------------------------------------------


def _in_progress():
    return {"Distribution": {"Id": DIST_ID, "Status": "InProgress"}}


def _deployed():
    return {"Distribution": {"Id": DIST_ID, "Status": "Deployed"}}


def test_wait_until_deployed_immediate(clock):
    """_wait_until_deployed returns immediately if status is Deployed."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution.return_value = _deployed()

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        dist._wait_until_deployed()  # pylint: disable=protected-access

    mock_client.get_distribution.assert_called_once_with(Id=DIST_ID)
    assert not clock.sleeps


def test_wait_until_deployed_polls(clock):
    """_wait_until_deployed polls until status is Deployed."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution.side_effect = [_in_progress(), _in_progress(), _deployed()]

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        dist._wait_until_deployed()  # pylint: disable=protected-access

    assert mock_client.get_distribution.call_count == 3
    assert clock.sleeps == [30, 30]


def test_wait_until_deployed_timeout(clock):
    """_wait_until_deployed raises TimeoutError at the deadline, naming the distribution and its status."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution.return_value = _in_progress()
    start = clock.now

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(TimeoutError) as exc_info:
            dist._wait_until_deployed()  # pylint: disable=protected-access

    assert clock.now == start + 1800
    message = str(exc_info.value)
    assert DIST_ID in message
    assert "1800 seconds" in message
    assert "InProgress" in message


def test_wait_until_deployed_never_sleeps_past_the_deadline(clock, monkeypatch):
    """With 100 seconds to wait and 30-second polls, the last sleep is cut to the 10 seconds left."""
    monkeypatch.setattr(f"{MODULE}._MAX_WAIT_SECONDS", 100)
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()
    mock_client.get_distribution.return_value = _in_progress()

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(TimeoutError, match="100 seconds"):
            dist._wait_until_deployed()  # pylint: disable=protected-access

    assert clock.sleeps == [30, 30, 30, 10]


def test_wait_until_deployed_call_uses_up_the_time(clock):
    """A get_distribution that returns InProgress after the deadline ends in TimeoutError, without a sleep."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()

    def _slow_call(**_):
        clock.advance(1800)
        return _in_progress()

    mock_client.get_distribution.side_effect = _slow_call

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        with pytest.raises(TimeoutError, match="InProgress"):
            dist._wait_until_deployed()  # pylint: disable=protected-access

    assert not clock.sleeps
    assert mock_client.get_distribution.call_count == 1


def test_wait_until_deployed_returns_deployed_read_after_the_deadline(clock):
    """A Deployed status read after the deadline is returned, not turned into a timeout."""
    dist = CloudFrontDistribution(DIST_ID, region="us-east-1")
    mock_client = mock.MagicMock()

    def _slow_call(**_):
        clock.advance(1801)
        return _deployed()

    mock_client.get_distribution.side_effect = _slow_call

    with mock.patch.object(CloudFrontDistribution, "_client", new_callable=mock.PropertyMock, return_value=mock_client):
        dist._wait_until_deployed()  # pylint: disable=protected-access

    mock_client.get_distribution.assert_called_once_with(Id=DIST_ID)
