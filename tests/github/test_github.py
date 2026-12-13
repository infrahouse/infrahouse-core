"""Runner registration snapshots, live state and errors from GitHub."""

import logging
from http.server import BaseHTTPRequestHandler
from typing import Iterator
from unittest import mock

import pytest
from requests import HTTPError

from infrahouse_core.exceptions import (
    IHCoreException,
    IHGitHubException,
    IHGitHubRunnerNotFound,
    IHGitHubTokenScopeError,
)
from infrahouse_core.github import GitHubActions, GitHubActionsRunner, GitHubAuth

from .test_retries import (
    GET_RUNNERS,
    ORG,
    RUNNERS_PATH,
    FakeGitHub,
    fake_github,
    respond,
)

GET_RUNNER = ("GET", f"{RUNNERS_PATH}/252")


@pytest.fixture
def clock() -> Iterator[mock.Mock]:
    """Control the runner's clock without changing HTTP timeouts."""
    with mock.patch("infrahouse_core.github.monotonic", return_value=0) as now:
        yield now


@pytest.fixture
def mock_runner_data() -> dict:
    """A runner as GitHub first reports it."""
    return {
        "id": 252,
        "name": "test-runner",
        "os": "linux",
        "status": "online",
        "busy": False,
        "labels": [
            {"id": 1, "name": "self-hosted", "type": "read-only"},
            {"id": 2, "name": "linux", "type": "read-only"},
            {"id": 3, "name": "instance_id:i-04d5f0304e328f983", "type": "custom"},
        ],
    }


@pytest.fixture
def github_auth() -> GitHubAuth:
    """Credentials for the test organization."""
    return GitHubAuth("test-token", ORG)


def test_list_entry_seeds_shared_cache(
    fake_github: FakeGitHub, github_auth: GitHubAuth, mock_runner_data: dict, clock: mock.Mock
) -> None:
    """Listing and filtering cost one GET per page. Only live reads after expiry fetch by ID."""
    idle = dict(mock_runner_data, status="offline")
    changed = dict(mock_runner_data, name="renamed", os="windows", labels=[], busy=True)
    fake_github.script(
        respond(200, {"runners": [dict(mock_runner_data, id=251), idle]}),
        respond(200, changed),
        respond(200, idle),
    )
    runners = GitHubActions(github_auth).find_runners_by_label("self-hosted")
    assert fake_github.requests == []
    assert next(runners).status == "online"

    # Time spent processing the first runner also ages the second runner's list entry.
    clock.return_value = 9
    runner = next(runners)
    assert runner.name == "test-runner"
    assert runner.status == "offline"
    assert runner.busy is False
    assert fake_github.requests == [GET_RUNNERS]

    clock.return_value = 11
    assert runner.labels == ["self-hosted", "linux", "instance_id:i-04d5f0304e328f983"]
    assert runner.name == "test-runner"
    assert fake_github.requests == [GET_RUNNERS]
    assert runner.busy is True
    assert runner.status == "online"
    assert runner.runner_id == 252
    assert runner.name == "test-runner"
    assert runner.os == "linux"
    assert runner.instance_id == "i-04d5f0304e328f983"
    assert fake_github.requests == [GET_RUNNERS, GET_RUNNER]

    clock.return_value = 22
    assert runner.status == "offline"
    assert runner.busy is False
    assert fake_github.requests == [GET_RUNNERS, GET_RUNNER, GET_RUNNER]


@pytest.mark.parametrize("first", ["name", "status"])
def test_runner_by_id_is_lazy(
    fake_github: FakeGitHub, github_auth: GitHubAuth, mock_runner_data: dict, clock: mock.Mock, first: str
) -> None:
    """The first GET supplies registration and live state even if labels are read only after a second GET."""
    fake_github.script(respond(200, mock_runner_data), respond(200, dict(mock_runner_data, labels=[], busy=True)))
    runner = GitHubActionsRunner(252, github_auth)
    assert runner.runner_id == 252
    assert fake_github.requests == []

    clock.return_value = 30
    assert getattr(runner, first) == mock_runner_data[first]
    assert runner.busy is False
    assert fake_github.requests == [GET_RUNNER]
    clock.return_value = 41
    assert runner.busy is True
    assert runner.status == "online"
    assert runner.instance_id == "i-04d5f0304e328f983"
    assert fake_github.requests == [GET_RUNNER, GET_RUNNER]


def test_slow_lookup_starts_ttl_when_data_arrives(
    fake_github: FakeGitHub, github_auth: GitHubAuth, mock_runner_data: dict, clock: mock.Mock
) -> None:
    """A slow retry must not exhaust the TTL before the caller even receives the response."""

    def after_backoff(handler: BaseHTTPRequestHandler) -> None:
        """Simulate time spent retrying the GET without sleeping."""
        clock.return_value = 12
        respond(200, mock_runner_data)(handler)

    fake_github.script(respond(503), after_backoff, respond(200, dict(mock_runner_data, busy=True)))
    runner = GitHubActionsRunner(252, github_auth)
    assert runner.status == "online"
    clock.return_value = 21
    assert runner.busy is False
    assert fake_github.requests == [GET_RUNNER, GET_RUNNER]
    clock.return_value = 22
    assert runner.busy is True
    assert fake_github.requests == [GET_RUNNER] * 3


def test_refresh_fetches_immediately_and_restarts_ttl(
    fake_github: FakeGitHub, github_auth: GitHubAuth, mock_runner_data: dict, clock: mock.Mock
) -> None:
    """An idle runner can pick up a job between a poll and an ambiguous DELETE response."""
    initial = dict(mock_runner_data, status="offline")
    runner = GitHubActionsRunner(252, github_auth, runner_data=initial)
    fake_github.script(
        respond(200, dict(mock_runner_data, busy=True, labels=[], name="renamed", os="windows")),
        respond(200, mock_runner_data),
    )
    assert runner.busy is False
    clock.return_value = 5
    runner.refresh()
    assert fake_github.requests == [GET_RUNNER]
    assert runner.busy is True
    assert runner.status == "online"
    assert runner.name == "test-runner"
    assert runner.os == "linux"
    assert runner.instance_id == "i-04d5f0304e328f983"

    clock.return_value = 14
    assert runner.busy is True
    assert fake_github.requests == [GET_RUNNER]
    clock.return_value = 16
    assert runner.busy is False
    assert fake_github.requests == [GET_RUNNER, GET_RUNNER]


@pytest.mark.parametrize("explicit", [False, True])
def test_runner_not_found(
    fake_github: FakeGitHub,
    github_auth: GitHubAuth,
    mock_runner_data: dict,
    clock: mock.Mock,
    caplog: pytest.LogCaptureFixture,
    explicit: bool,
) -> None:
    """A missing runner is an expected outcome and retains GitHub's original HTTP error."""
    runner = GitHubActionsRunner(252, github_auth, runner_data=mock_runner_data)
    fake_github.script(respond(404, {"message": "Not Found"}), respond(200, mock_runner_data))
    clock.return_value = 5 if explicit else 11
    with caplog.at_level(logging.ERROR), pytest.raises(IHGitHubRunnerNotFound) as caught:
        if explicit:
            runner.refresh()
        else:
            _ = runner.status

    error = caught.value
    assert isinstance(error, IHGitHubException)
    assert isinstance(error, HTTPError)
    assert isinstance(error.__cause__, HTTPError)
    assert error.response is error.__cause__.response
    assert error.response.status_code == 404
    assert not caplog.records
    assert runner.name == "test-runner"
    assert fake_github.requests == [GET_RUNNER]

    # A failed fetch must not restart the TTL or cache the exception.
    clock.return_value = 11
    assert runner.status == "online"
    assert fake_github.requests == [GET_RUNNER, GET_RUNNER]


def test_github_exception_hierarchy() -> None:
    """Both runner and token errors can be caught as GitHub or core errors."""
    assert issubclass(IHGitHubException, IHCoreException)
    assert issubclass(IHGitHubTokenScopeError, IHGitHubException)


@pytest.mark.parametrize(("status", "attempts"), [(403, 1), (503, 6)])
def test_runner_http_error(
    fake_github: FakeGitHub, github_auth: GitHubAuth, status: int, attempts: int, caplog: pytest.LogCaptureFixture
) -> None:
    """Other HTTP errors keep their type, logging and retry policy."""
    fake_github.default_action = respond(status)
    runner = GitHubActionsRunner(252, github_auth)
    with caplog.at_level(logging.ERROR), pytest.raises(HTTPError) as caught:
        _ = runner.status
    assert not isinstance(caught.value, IHGitHubException)
    assert caught.value.response.status_code == status
    assert fake_github.requests == [GET_RUNNER] * attempts
    assert "Failed to fetch runner" in caplog.text


def test_runner_no_instance_id(github_auth: GitHubAuth, mock_runner_data: dict) -> None:
    """A runner without an instance label has no instance ID."""
    data = dict(mock_runner_data, labels=[{"name": "self-hosted"}])
    runner = GitHubActionsRunner(252, github_auth, runner_data=data)
    assert runner.instance_id is None


def test_runner_headers(github_auth: GitHubAuth) -> None:
    """Runner requests use the configured token and API version."""
    runner = GitHubActionsRunner(252, github_auth)
    headers = runner._github_headers

    assert headers["Authorization"] == "Bearer test-token"
    assert headers["Accept"] == "application/vnd.github+json"
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"
