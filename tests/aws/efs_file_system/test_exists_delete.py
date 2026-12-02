"""Tests for EFSFileSystem: exists, mount_targets and delete()."""

import logging
from typing import Iterator, List, Optional
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws import EFSFileSystem
from infrahouse_core.aws.efs_file_system import EFSFileSystem as EFSFileSystemFromModule
from infrahouse_core.aws.efs_file_system import EFSMountTarget
from infrahouse_core.aws.exceptions import IHEFSMountTargetsTimeout

FILE_SYSTEM_ID = "fs-0bef0cf279aa1bb11"
MODULE = "infrahouse_core.aws.efs_file_system"


def _make_client_error(code, message="test"):
    """Helper to create a ClientError with a specific error code."""
    return ClientError({"Error": {"Code": code, "Message": message}}, "test_operation")


def _mount_target(mount_target_id: str, state: str = "available", eni: Optional[str] = None) -> dict:
    """A mount target as ``describe_mount_targets`` returns it."""
    return {
        "MountTargetId": mount_target_id,
        "FileSystemId": FILE_SYSTEM_ID,
        "SubnetId": f"subnet-{mount_target_id[5:]}",
        "LifeCycleState": state,
        "NetworkInterfaceId": eni or f"eni-{mount_target_id[5:]}",
        "IpAddress": "10.0.0.10",
    }


def _pages(*pages: dict, error: Optional[ClientError] = None) -> Iterator[dict]:
    """Yield pages the way a botocore paginator does; raise ``error`` when iterated, if given."""
    if error is not None:
        raise error
    yield from pages


class FakeClock:
    """A monotonic clock that only moves when ``sleep()`` is called."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps: List[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(name="clock")
def fixture_clock():
    """Patch the module's ``monotonic`` and ``sleep`` with a fake clock, so the wait doesn't sleep."""
    fake = FakeClock()
    with mock.patch(f"{MODULE}.monotonic", fake.monotonic), mock.patch(f"{MODULE}.sleep", fake.sleep):
        yield fake


class FakeEFS:  # pylint: disable=too-many-instance-attributes
    """
    A mock EFS client.

    ``access_point_pages`` is the list of ``describe_access_points`` pages.
    ``mount_target_listings`` is a list of listings, one per ``describe_mount_targets`` pagination; each
    listing is a list of pages. The last listing repeats once they run out.
    """

    def __init__(self, access_point_pages=None, mount_target_listings=None):
        self.client = mock.MagicMock()
        self.access_point_pages = access_point_pages if access_point_pages is not None else [{"AccessPoints": []}]
        self.mount_target_listings = mount_target_listings or [[{"MountTargets": []}]]
        self.access_point_error: Optional[ClientError] = None
        self.mount_target_error: Optional[ClientError] = None
        self.mount_target_paginations = 0

        self._access_points = mock.MagicMock()
        self._access_points.paginate.side_effect = self._paginate_access_points
        self._mount_targets = mock.MagicMock()
        self._mount_targets.paginate.side_effect = self._paginate_mount_targets
        self.client.get_paginator.side_effect = self._get_paginator

    def _get_paginator(self, operation_name):
        return {"describe_access_points": self._access_points, "describe_mount_targets": self._mount_targets}[
            operation_name
        ]

    def _paginate_access_points(self, **kwargs):
        assert kwargs == {"FileSystemId": FILE_SYSTEM_ID}
        return _pages(*self.access_point_pages, error=self.access_point_error)

    def _paginate_mount_targets(self, **kwargs):
        assert kwargs == {"FileSystemId": FILE_SYSTEM_ID}
        index = min(self.mount_target_paginations, len(self.mount_target_listings) - 1)
        self.mount_target_paginations += 1
        return _pages(*self.mount_target_listings[index], error=self.mount_target_error)

    def patch(self):
        """Patch ``EFSFileSystem._client`` with this fake."""
        return mock.patch.object(EFSFileSystem, "_client", new_callable=mock.PropertyMock, return_value=self.client)

    def delete_calls(self) -> List[str]:
        """The client's delete_* calls in order, as ``"<method> <id>"``."""
        return [
            f"{name} {next(iter(kwargs.values()))}" for name, _, kwargs in self.client.mock_calls if "delete_" in name
        ]


def test_exported_from_aws_package():
    """EFSFileSystem is exported from infrahouse_core.aws."""
    assert EFSFileSystem is EFSFileSystemFromModule


def test_file_system_id():
    """file_system_id returns the ID passed to the constructor."""
    assert EFSFileSystem(FILE_SYSTEM_ID).file_system_id == FILE_SYSTEM_ID


# -- exists -------------------------------------------------------------------


@pytest.mark.parametrize(
    "state, expected",
    [
        ("creating", True),
        ("available", True),
        ("updating", True),
        ("error", True),
        ("deleting", False),
        ("deleted", False),
    ],
)
def test_exists_by_lifecycle_state(state, expected):
    """exists follows LifeCycleState: deleting and deleted are gone; error is still there to delete."""
    efs = FakeEFS()
    efs.client.describe_file_systems.return_value = {
        "FileSystems": [{"FileSystemId": FILE_SYSTEM_ID, "LifeCycleState": state}]
    }
    with efs.patch():
        assert EFSFileSystem(FILE_SYSTEM_ID, region="us-east-1").exists is expected
    efs.client.describe_file_systems.assert_called_once_with(FileSystemId=FILE_SYSTEM_ID)


def test_exists_empty_response():
    """exists returns False when the API returns no file systems."""
    efs = FakeEFS()
    efs.client.describe_file_systems.return_value = {"FileSystems": []}
    with efs.patch():
        assert EFSFileSystem(FILE_SYSTEM_ID).exists is False


def test_exists_not_found(aws_error):
    """exists returns False when the API raises FileSystemNotFound."""
    efs = FakeEFS()
    efs.client.describe_file_systems.side_effect = aws_error("efs", "FileSystemNotFound")
    with efs.patch():
        assert EFSFileSystem(FILE_SYSTEM_ID).exists is False


def test_exists_unexpected_error():
    """Unexpected errors from describe_file_systems are re-raised."""
    efs = FakeEFS()
    efs.client.describe_file_systems.side_effect = _make_client_error("AccessDenied")
    with efs.patch():
        with pytest.raises(ClientError) as exc_info:
            _ = EFSFileSystem(FILE_SYSTEM_ID).exists
    assert exc_info.value.response["Error"]["Code"] == "AccessDenied"


# -- mount_targets ------------------------------------------------------------


def test_mount_targets_across_pages():
    """mount_targets reads every page and gives each mount target's network interface."""
    efs = FakeEFS(
        mount_target_listings=[
            [
                {"MountTargets": [_mount_target("fsmt-a", eni="eni-aaa")]},
                {"MountTargets": [_mount_target("fsmt-b", state="deleting", eni="eni-bbb")]},
            ]
        ]
    )
    with efs.patch():
        mount_targets = EFSFileSystem(FILE_SYSTEM_ID).mount_targets

    assert mount_targets == [
        EFSMountTarget(
            mount_target_id="fsmt-a", network_interface_id="eni-aaa", subnet_id="subnet-a", lifecycle_state="available"
        ),
        EFSMountTarget(
            mount_target_id="fsmt-b", network_interface_id="eni-bbb", subnet_id="subnet-b", lifecycle_state="deleting"
        ),
    ]


def test_mount_targets_file_system_not_found(aws_error):
    """mount_targets is empty when the file system doesn't exist."""
    efs = FakeEFS()
    efs.mount_target_error = aws_error("efs", "FileSystemNotFound")
    with efs.patch():
        assert EFSFileSystem(FILE_SYSTEM_ID).mount_targets == []


def test_mount_targets_unexpected_error():
    """Unexpected errors from describe_mount_targets are re-raised."""
    efs = FakeEFS()
    efs.mount_target_error = _make_client_error("AccessDenied")
    with efs.patch():
        with pytest.raises(ClientError) as exc_info:
            _ = EFSFileSystem(FILE_SYSTEM_ID).mount_targets
    assert exc_info.value.response["Error"]["Code"] == "AccessDenied"


# -- delete -------------------------------------------------------------------


def test_delete_order_and_wait(clock, caplog):
    """delete() removes access points, then mount targets, waits for them to go, then deletes the file system."""
    efs = FakeEFS(
        access_point_pages=[
            {"AccessPoints": [{"AccessPointId": "fsap-1"}]},
            {"AccessPoints": [{"AccessPointId": "fsap-2"}]},
        ],
        mount_target_listings=[
            # Before deleting: two mount targets.
            [{"MountTargets": [_mount_target("fsmt-a")]}, {"MountTargets": [_mount_target("fsmt-b")]}],
            # First poll: one is still deleting.
            [{"MountTargets": [_mount_target("fsmt-b", state="deleting")]}],
            # Second poll: none left.
            [{"MountTargets": []}],
        ],
    )
    with efs.patch():
        with caplog.at_level(logging.INFO, logger=MODULE):
            EFSFileSystem(FILE_SYSTEM_ID).delete()

    assert efs.delete_calls() == [
        "delete_access_point fsap-1",
        "delete_access_point fsap-2",
        "delete_mount_target fsmt-a",
        "delete_mount_target fsmt-b",
        f"delete_file_system {FILE_SYSTEM_ID}",
    ]
    assert efs.mount_target_paginations == 3
    assert len(clock.sleeps) == 1
    assert f"Deleted EFS file system {FILE_SYSTEM_ID}" in caplog.text


def test_delete_without_access_points_or_mount_targets(clock):
    """With nothing attached, delete() deletes the file system without waiting."""
    efs = FakeEFS()
    with efs.patch():
        EFSFileSystem(FILE_SYSTEM_ID).delete()

    assert efs.delete_calls() == [f"delete_file_system {FILE_SYSTEM_ID}"]
    assert efs.mount_target_paginations == 1
    assert not clock.sleeps


def test_delete_waits_for_mount_targets_already_deleting(clock):
    """A mount target already deleting isn't deleted again, but delete() still waits for it."""
    efs = FakeEFS(
        mount_target_listings=[
            [{"MountTargets": [_mount_target("fsmt-a", state="deleting")]}],
            [{"MountTargets": [_mount_target("fsmt-a", state="deleting")]}],
            [{"MountTargets": []}],
        ]
    )
    with efs.patch():
        EFSFileSystem(FILE_SYSTEM_ID).delete()

    assert efs.delete_calls() == [f"delete_file_system {FILE_SYSTEM_ID}"]
    assert efs.mount_target_paginations == 3
    assert len(clock.sleeps) == 1


def test_delete_ignores_deleted_mount_targets(clock):
    """A mount target listed as deleted is gone: delete() neither deletes it nor waits for it."""
    efs = FakeEFS(mount_target_listings=[[{"MountTargets": [_mount_target("fsmt-a", state="deleted")]}]])
    with efs.patch():
        EFSFileSystem(FILE_SYSTEM_ID).delete()

    assert efs.delete_calls() == [f"delete_file_system {FILE_SYSTEM_ID}"]
    assert not clock.sleeps


def test_delete_wait_ends_on_deleted_mount_targets(clock):
    """A poll that still lists a mount target, but as deleted, ends the wait: delete() doesn't stall on it."""
    efs = FakeEFS(
        mount_target_listings=[
            [{"MountTargets": [_mount_target("fsmt-a")]}],
            [{"MountTargets": [_mount_target("fsmt-a", state="deleted")]}],
        ]
    )
    with efs.patch():
        EFSFileSystem(FILE_SYSTEM_ID).delete()

    assert efs.delete_calls() == ["delete_mount_target fsmt-a", f"delete_file_system {FILE_SYSTEM_ID}"]
    assert efs.mount_target_paginations == 2
    assert not clock.sleeps


def test_delete_access_point_not_found(aws_error, clock):
    """An access point deleted meanwhile (AccessPointNotFound) doesn't stop delete()."""
    efs = FakeEFS(access_point_pages=[{"AccessPoints": [{"AccessPointId": "fsap-1"}, {"AccessPointId": "fsap-2"}]}])
    efs.client.delete_access_point.side_effect = [aws_error("efs", "AccessPointNotFound"), None]
    with efs.patch():
        EFSFileSystem(FILE_SYSTEM_ID).delete()

    assert efs.delete_calls() == [
        "delete_access_point fsap-1",
        "delete_access_point fsap-2",
        f"delete_file_system {FILE_SYSTEM_ID}",
    ]
    assert not clock.sleeps


def test_delete_mount_target_not_found(aws_error, clock):
    """A mount target deleted meanwhile (MountTargetNotFound) doesn't stop delete()."""
    efs = FakeEFS(
        mount_target_listings=[
            [{"MountTargets": [_mount_target("fsmt-a"), _mount_target("fsmt-b")]}],
            [{"MountTargets": []}],
        ]
    )
    efs.client.delete_mount_target.side_effect = [aws_error("efs", "MountTargetNotFound"), None]
    with efs.patch():
        EFSFileSystem(FILE_SYSTEM_ID).delete()

    assert efs.delete_calls() == [
        "delete_mount_target fsmt-a",
        "delete_mount_target fsmt-b",
        f"delete_file_system {FILE_SYSTEM_ID}",
    ]
    assert not clock.sleeps


def test_delete_file_system_not_found_on_access_points(aws_error, caplog):
    """delete() on a file system that doesn't exist is a no-op."""
    efs = FakeEFS()
    efs.access_point_error = aws_error("efs", "FileSystemNotFound")
    with efs.patch():
        with caplog.at_level(logging.INFO, logger=MODULE):
            EFSFileSystem(FILE_SYSTEM_ID).delete()

    assert not efs.delete_calls()
    assert f"EFS file system {FILE_SYSTEM_ID} does not exist." in caplog.text


def test_delete_file_system_not_found_on_mount_targets(aws_error):
    """A file system that goes away before its mount targets are listed is a no-op from there on."""
    efs = FakeEFS(access_point_pages=[{"AccessPoints": [{"AccessPointId": "fsap-1"}]}])
    efs.mount_target_error = aws_error("efs", "FileSystemNotFound")
    with efs.patch():
        EFSFileSystem(FILE_SYSTEM_ID).delete()

    assert efs.delete_calls() == ["delete_access_point fsap-1"]


def test_delete_file_system_not_found_on_delete(aws_error, caplog):
    """FileSystemNotFound from delete_file_system means another caller deleted it: no error."""
    efs = FakeEFS()
    efs.client.delete_file_system.side_effect = aws_error("efs", "FileSystemNotFound")
    with efs.patch():
        with caplog.at_level(logging.INFO, logger=MODULE):
            EFSFileSystem(FILE_SYSTEM_ID).delete()

    assert f"EFS file system {FILE_SYSTEM_ID} does not exist." in caplog.text


def test_delete_file_system_gone_during_wait(aws_error, clock):
    """If the file system disappears while delete() waits for its mount targets, the wait ends and delete() too."""
    efs = FakeEFS(mount_target_listings=[[{"MountTargets": [_mount_target("fsmt-a")]}]])

    def _paginate(**_):
        efs.mount_target_paginations += 1
        if efs.mount_target_paginations == 1:
            return _pages({"MountTargets": [_mount_target("fsmt-a")]})
        return _pages(error=aws_error("efs", "FileSystemNotFound"))

    efs._mount_targets.paginate.side_effect = _paginate  # pylint: disable=protected-access
    efs.client.delete_file_system.side_effect = aws_error("efs", "FileSystemNotFound")
    with efs.patch():
        EFSFileSystem(FILE_SYSTEM_ID).delete()

    assert efs.delete_calls() == ["delete_mount_target fsmt-a", f"delete_file_system {FILE_SYSTEM_ID}"]
    assert not clock.sleeps


def test_delete_times_out_waiting_for_mount_targets(clock):
    """If mount targets are still there at the deadline, delete() raises, names them, and doesn't delete the fs."""
    efs = FakeEFS(
        mount_target_listings=[
            [{"MountTargets": [_mount_target("fsmt-a", eni="eni-aaa"), _mount_target("fsmt-b", eni="eni-bbb")]}],
            [
                {
                    "MountTargets": [
                        _mount_target("fsmt-a", state="deleting", eni="eni-aaa"),
                        _mount_target("fsmt-b", state="deleting", eni="eni-bbb"),
                    ]
                }
            ],
        ]
    )
    with efs.patch():
        with pytest.raises(IHEFSMountTargetsTimeout) as exc_info:
            EFSFileSystem(FILE_SYSTEM_ID).delete()

    message = str(exc_info.value)
    assert FILE_SYSTEM_ID in message
    assert "fsmt-a (deleting, eni-aaa)" in message
    assert "fsmt-b (deleting, eni-bbb)" in message
    assert f"delete_file_system {FILE_SYSTEM_ID}" not in efs.delete_calls()
    assert clock.sleeps
    assert sum(clock.sleeps) >= 600


def test_delete_file_system_in_use(aws_error, clock):
    """FileSystemInUse from delete_file_system is re-raised: the file system is still there."""
    efs = FakeEFS()
    efs.client.delete_file_system.side_effect = aws_error("efs", "FileSystemInUse")
    with efs.patch():
        with pytest.raises(ClientError) as exc_info:
            EFSFileSystem(FILE_SYSTEM_ID).delete()
    assert exc_info.value.response["Error"]["Code"] == "FileSystemInUse"
    assert not clock.sleeps


def test_delete_access_point_unexpected_error():
    """Unexpected errors from delete_access_point are re-raised before any mount target is touched."""
    efs = FakeEFS(access_point_pages=[{"AccessPoints": [{"AccessPointId": "fsap-1"}]}])
    efs.client.delete_access_point.side_effect = _make_client_error("AccessDenied")
    with efs.patch():
        with pytest.raises(ClientError) as exc_info:
            EFSFileSystem(FILE_SYSTEM_ID).delete()
    assert exc_info.value.response["Error"]["Code"] == "AccessDenied"
    assert efs.mount_target_paginations == 0
    efs.client.delete_file_system.assert_not_called()


def test_delete_mount_target_unexpected_error(aws_error):
    """Unexpected errors from delete_mount_target (e.g. DependencyTimeout) are re-raised."""
    efs = FakeEFS(mount_target_listings=[[{"MountTargets": [_mount_target("fsmt-a")]}]])
    efs.client.delete_mount_target.side_effect = aws_error("efs", "DependencyTimeout")
    with efs.patch():
        with pytest.raises(ClientError) as exc_info:
            EFSFileSystem(FILE_SYSTEM_ID).delete()
    assert exc_info.value.response["Error"]["Code"] == "DependencyTimeout"
    efs.client.delete_file_system.assert_not_called()
