"""Tests for SecurityGroup.network_interfaces, referencing_group_ids, and delete() on a group in use."""

import logging
import pickle
from typing import Dict, List, Optional
from unittest import mock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from infrahouse_core.aws.exceptions import IHAWSException, IHSecurityGroupInUse
from infrahouse_core.aws.security_group import NetworkInterface, SecurityGroup

SG_ID = "sg-0a4a9857029b7385b"
OTHER_SG_ID = "sg-0fedcba9876543210"
INSTANCE_ID = "i-0123456789abcdef0"
LAMBDA_DESCRIPTION = "AWS Lambda VPC ENI-actions-runner-deregistration"
DEPENDENT_OBJECT_MESSAGE = f"resource {SG_ID} has a dependent object"


def _make_client_error(code, message="test", operation_name="test_operation"):
    """Helper to create a ClientError with a specific error code."""
    return ClientError({"Error": {"Code": code, "Message": message}}, operation_name)


def _dependency_violation():
    """The error delete_security_group raises while something still uses the group."""
    return _make_client_error("DependencyViolation", DEPENDENT_OBJECT_MESSAGE, "DeleteSecurityGroup")


def _orphaned_lambda_interface(eni_id: str, description: str = LAMBDA_DESCRIPTION) -> dict:
    """A Lambda interface the function left behind: available, no attachment."""
    return {
        "NetworkInterfaceId": eni_id,
        "Status": "available",
        "InterfaceType": "interface",
        "Description": description,
    }


def _in_use_lambda_interface(eni_id: str) -> dict:
    """A Lambda interface AWS hasn't released yet: in use, attached, but not to an instance."""
    return {
        "NetworkInterfaceId": eni_id,
        "Status": "in-use",
        "InterfaceType": "interface",
        "Description": "AWS Lambda VPC ENI-percona-pmm-test-raft-lifecycle",
        "Attachment": {"AttachmentId": f"ela-attach-{eni_id[4:]}", "Status": "attached"},
    }


def _instance_interface(eni_id: str) -> dict:
    """An instance's primary interface."""
    return {
        "NetworkInterfaceId": eni_id,
        "Status": "in-use",
        "InterfaceType": "interface",
        "Description": "",
        "Attachment": {"AttachmentId": f"eni-attach-{eni_id[4:]}", "InstanceId": INSTANCE_ID, "Status": "attached"},
    }


class FakeEC2:
    """
    A mock EC2 client.

    ``interface_listings`` is a list of listings, one per ``describe_network_interfaces`` pagination; each
    listing is a list of interfaces, returned one per page. The last listing repeats once they run out.
    ``referencing_groups`` maps a ``describe_security_groups`` filter name to the groups it returns.
    ``delete_group_errors`` are raised by successive ``delete_security_group`` calls; ``None`` succeeds.
    ``delete_interface_errors`` maps an interface ID to the error ``delete_network_interface`` raises for it.
    """

    def __init__(
        self,
        interface_listings: Optional[List[List[dict]]] = None,
        referencing_groups: Optional[Dict[str, List[dict]]] = None,
        delete_group_errors: Optional[List[Optional[ClientError]]] = None,
        delete_interface_errors: Optional[Dict[str, ClientError]] = None,
    ):
        self.client = mock.MagicMock()
        self.interface_listings = interface_listings or [[]]
        self.referencing_groups = referencing_groups or {}
        self.delete_group_errors = list(delete_group_errors or [])
        self.delete_interface_errors = delete_interface_errors or {}
        self.interface_error: Optional[Exception] = None
        self.group_error: Optional[Exception] = None
        self.client.get_paginator.side_effect = self._get_paginator
        self.client.delete_security_group.side_effect = self._delete_security_group
        self.client.delete_network_interface.side_effect = self._delete_network_interface

    @property
    def deleted_interface_ids(self) -> List[str]:
        """IDs passed to ``delete_network_interface``, in order."""
        return [c.kwargs["NetworkInterfaceId"] for c in self.client.delete_network_interface.call_args_list]

    def _get_paginator(self, operation_name: str):
        paginator = mock.MagicMock()
        if operation_name == "describe_network_interfaces":
            paginator.paginate.side_effect = self._paginate_interfaces
        elif operation_name == "describe_security_groups":
            paginator.paginate.side_effect = self._paginate_groups
        else:
            raise AssertionError(f"unexpected paginator {operation_name}")
        return paginator

    def _paginate_interfaces(self, **kwargs):
        assert kwargs == {"Filters": [{"Name": "group-id", "Values": [SG_ID]}]}
        if self.interface_error is not None:
            raise self.interface_error
        listing = self.interface_listings[0]
        if len(self.interface_listings) > 1:
            self.interface_listings.pop(0)
        return iter([{"NetworkInterfaces": [interface]} for interface in listing] or [{"NetworkInterfaces": []}])

    def _paginate_groups(self, **kwargs):
        (group_filter,) = kwargs["Filters"]
        assert group_filter["Values"] == [SG_ID]
        if self.group_error is not None:
            raise self.group_error
        return iter([{"SecurityGroups": self.referencing_groups.get(group_filter["Name"], [])}])

    def _delete_security_group(self, **kwargs):
        assert kwargs == {"GroupId": SG_ID}
        error = self.delete_group_errors.pop(0) if self.delete_group_errors else None
        if error is not None:
            raise error

    def _delete_network_interface(self, **kwargs):
        error = self.delete_interface_errors.get(kwargs["NetworkInterfaceId"])
        if error is not None:
            raise error


def _security_group(fake: FakeEC2) -> SecurityGroup:
    group = SecurityGroup(SG_ID, region="us-east-1")
    group._client_instance = fake.client  # pylint: disable=protected-access
    return group


# -- NetworkInterface ---------------------------------------------------------


@pytest.mark.parametrize(
    "interface, orphaned",
    [
        (_orphaned_lambda_interface("eni-085042e5c96fc7282"), True),
        (_in_use_lambda_interface("eni-0aaaaaaaaaaaaaaa1"), False),
        (_instance_interface("eni-0bbbbbbbbbbbbbbb1"), False),
        # Available and unattached, but EFS's, not a Lambda's.
        (
            _orphaned_lambda_interface(
                "eni-0ccccccccccccccc1",
                description="EFS mount target for fs-0bef0cf279aa1bb11 (fsmt-0bef0cf279aa1bb11)",
            ),
            False,
        ),
        # A Lambda description, available, but with an attachment record.
        (
            {**_orphaned_lambda_interface("eni-0ddddddddddddddd1"), "Attachment": {"AttachmentId": "ela-attach-1"}},
            False,
        ),
    ],
    ids=["orphaned-lambda", "in-use-lambda", "instance", "efs-mount-target", "available-attached-lambda"],
)
def test_is_orphaned_lambda_interface(interface, orphaned):
    """Only an available, unattached interface whose description says Lambda counts as a Lambda leftover."""
    assert NetworkInterface.from_api(interface).is_orphaned_lambda_interface is orphaned


def test_network_interface_from_api():
    """from_api() reads the ID, status, type, description and attachment."""
    interface = NetworkInterface.from_api(_instance_interface("eni-0bbbbbbbbbbbbbbb1"))
    assert interface == NetworkInterface(
        network_interface_id="eni-0bbbbbbbbbbbbbbb1",
        status="in-use",
        interface_type="interface",
        description="",
        attachment_id="eni-attach-0bbbbbbbbbbbbbbb1",
        instance_id=INSTANCE_ID,
    )
    orphan = NetworkInterface.from_api(_orphaned_lambda_interface("eni-085042e5c96fc7282"))
    assert orphan.attachment_id is None
    assert orphan.instance_id is None


# -- network_interfaces / referencing_group_ids -------------------------------


def test_network_interfaces_all_pages():
    """network_interfaces reads every page of describe_network_interfaces, filtered by group-id."""
    fake = FakeEC2(
        interface_listings=[
            [_orphaned_lambda_interface("eni-085042e5c96fc7282"), _instance_interface("eni-0bbbbbbbbbbbbbbb1")]
        ]
    )
    interfaces = _security_group(fake).network_interfaces
    assert [i.network_interface_id for i in interfaces] == ["eni-085042e5c96fc7282", "eni-0bbbbbbbbbbbbbbb1"]
    fake.client.get_paginator.assert_called_with("describe_network_interfaces")


def test_network_interfaces_error():
    """network_interfaces re-raises API errors."""
    fake = FakeEC2()
    fake.interface_error = _make_client_error("UnauthorizedOperation")
    with pytest.raises(ClientError) as exc_info:
        _ = _security_group(fake).network_interfaces
    assert exc_info.value.response["Error"]["Code"] == "UnauthorizedOperation"


def test_referencing_group_ids():
    """Groups with an inbound or outbound rule naming this group, without this group itself, sorted, once each."""
    fake = FakeEC2(
        referencing_groups={
            "ip-permission.group-id": [{"GroupId": OTHER_SG_ID}, {"GroupId": SG_ID}],
            "egress.ip-permission.group-id": [{"GroupId": "sg-0aaaaaaaaaaaaaaa1"}, {"GroupId": OTHER_SG_ID}],
        }
    )
    assert _security_group(fake).referencing_group_ids == ["sg-0aaaaaaaaaaaaaaa1", OTHER_SG_ID]


# -- delete(): the in-use error -----------------------------------------------


def test_delete_in_use_by_orphaned_lambda_interfaces():
    """Case 1 without the flag: the error names both orphans, and they aren't deleted."""
    fake = FakeEC2(
        interface_listings=[
            [
                _orphaned_lambda_interface("eni-085042e5c96fc7282"),
                _orphaned_lambda_interface("eni-0c52bba8fe12f7108"),
            ]
        ],
        delete_group_errors=[_dependency_violation()],
    )
    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(fake).delete()

    error = exc_info.value
    assert error.group_id == SG_ID
    assert [i.network_interface_id for i in error.network_interfaces] == [
        "eni-085042e5c96fc7282",
        "eni-0c52bba8fe12f7108",
    ]
    assert error.referencing_group_ids == ()
    assert error.message == (
        f"Security group {SG_ID} is in use by 2 network interfaces: "
        f"eni-085042e5c96fc7282 (available, {LAMBDA_DESCRIPTION}), "
        f"eni-0c52bba8fe12f7108 (available, {LAMBDA_DESCRIPTION})."
    )
    fake.client.delete_network_interface.assert_not_called()
    assert fake.client.delete_security_group.call_count == 1


def test_delete_in_use_by_instance():
    """Case 3: the error names the instance's interface and the instance."""
    fake = FakeEC2(
        interface_listings=[[_instance_interface("eni-0bbbbbbbbbbbbbbb1")]],
        delete_group_errors=[_dependency_violation()],
    )
    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(fake).delete()
    assert exc_info.value.message == (
        f"Security group {SG_ID} is in use by 1 network interface: "
        f"eni-0bbbbbbbbbbbbbbb1 (in-use, instance {INSTANCE_ID})."
    )


def test_delete_in_use_names_interface_type_and_referencing_groups():
    """A non-default interface type is named, and so are groups whose rules reference this one."""
    fake = FakeEC2(
        interface_listings=[
            [{**_in_use_lambda_interface("eni-0aaaaaaaaaaaaaaa1"), "InterfaceType": "lambda", "Description": "x"}]
        ],
        referencing_groups={"ip-permission.group-id": [{"GroupId": OTHER_SG_ID}]},
        delete_group_errors=[_dependency_violation()],
    )
    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(fake).delete()
    assert exc_info.value.referencing_group_ids == (OTHER_SG_ID,)
    assert exc_info.value.message == (
        f"Security group {SG_ID} is in use by 1 network interface: eni-0aaaaaaaaaaaaaaa1 (in-use, lambda, x). "
        f"Rules in 1 security group reference it: {OTHER_SG_ID}."
    )


def test_delete_in_use_by_rules_only():
    """With no interface in the group, the error names the groups whose rules reference it."""
    fake = FakeEC2(
        referencing_groups={"egress.ip-permission.group-id": [{"GroupId": OTHER_SG_ID}]},
        delete_group_errors=[_dependency_violation()],
    )
    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(fake).delete()
    assert exc_info.value.network_interfaces == ()
    assert exc_info.value.message == (
        f"Security group {SG_ID} has a dependent object, but no network interface is in it. "
        f"Rules in 1 security group reference it: {OTHER_SG_ID}."
    )


def test_delete_in_use_nothing_found():
    """With no interface and no referencing rule found, the error says what else can hold the group."""
    fake = FakeEC2(delete_group_errors=[_dependency_violation()])
    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(fake).delete()
    message = exc_info.value.message
    assert message.startswith(f"Security group {SG_ID} has a dependent object, but no network interface is in it. ")
    assert "No security group in this account and region has a rule that references it" in message
    assert "another account" in message


def test_delete_in_use_lookup_fails():
    """If listing the dependents fails, the error still is the in-use error, and says what couldn't be listed."""
    fake = FakeEC2(delete_group_errors=[_dependency_violation()])
    fake.interface_error = _make_client_error("UnauthorizedOperation", "not allowed")
    fake.group_error = _make_client_error("UnauthorizedOperation", "not allowed")
    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(fake).delete()
    message = exc_info.value.message
    assert message.startswith(f"Security group {SG_ID} has a dependent object. ")
    assert "Couldn't list its network interfaces: UnauthorizedOperation" in message
    assert "Couldn't list the security groups that reference it: UnauthorizedOperation" in message


def test_delete_in_use_lookup_connection_error():
    """A botocore error in the lookups, such as a connection error, doesn't replace the in-use error either."""
    fake = FakeEC2(delete_group_errors=[_dependency_violation()])
    fake.interface_error = EndpointConnectionError(endpoint_url="https://ec2.us-east-1.amazonaws.com/")
    fake.group_error = EndpointConnectionError(endpoint_url="https://ec2.us-east-1.amazonaws.com/")
    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(fake).delete()
    message = exc_info.value.message
    assert message.startswith(f"Security group {SG_ID} has a dependent object. ")
    assert (
        "Couldn't list its network interfaces: Could not connect to the endpoint URL: \"https://ec2.us-east-1"
        in message
    )
    assert "Couldn't list the security groups that reference it: Could not connect" in message


def test_in_use_error_is_a_client_error():
    """The in-use error still is the DependencyViolation ClientError, with the clearer message, chained."""
    fake = FakeEC2(
        interface_listings=[[_orphaned_lambda_interface("eni-085042e5c96fc7282")]],
        delete_group_errors=[_dependency_violation()],
    )
    with pytest.raises(ClientError) as exc_info:
        _security_group(fake).delete()

    error = exc_info.value
    assert isinstance(error, IHSecurityGroupInUse)
    assert isinstance(error, IHAWSException)
    assert error.response["Error"]["Code"] == "DependencyViolation"
    assert error.response["Error"]["Message"] == error.message
    assert error.operation_name == "DeleteSecurityGroup"
    assert str(error) == (
        f"An error occurred (DependencyViolation) when calling the DeleteSecurityGroup operation: {error.message}"
    )
    assert isinstance(error.__cause__, ClientError)
    assert error.__cause__.response["Error"]["Message"] == DEPENDENT_OBJECT_MESSAGE


def test_in_use_error_pickles():
    """The in-use error pickles as itself, not as a plain ClientError."""
    fake = FakeEC2(
        interface_listings=[[_instance_interface("eni-0bbbbbbbbbbbbbbb1")]],
        referencing_groups={"ip-permission.group-id": [{"GroupId": OTHER_SG_ID}]},
        delete_group_errors=[_dependency_violation()],
    )
    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(fake).delete()

    copy = pickle.loads(pickle.dumps(exc_info.value))
    assert isinstance(copy, IHSecurityGroupInUse)
    assert copy.message == exc_info.value.message
    assert copy.network_interfaces == exc_info.value.network_interfaces
    assert copy.referencing_group_ids == (OTHER_SG_ID,)
    assert copy.response == exc_info.value.response
    assert str(copy) == str(exc_info.value)


def test_in_use_error_pickles_removed_interfaces():
    """The IDs of the interfaces removed before the last try survive pickling too."""
    error = IHSecurityGroupInUse(
        "in use",
        _dependency_violation(),
        group_id=SG_ID,
        removed_network_interface_ids=["eni-085042e5c96fc7282"],
    )
    copy = pickle.loads(pickle.dumps(error))
    assert copy.removed_network_interface_ids == ("eni-085042e5c96fc7282",)
    assert copy.group_id == SG_ID


# -- delete(remove_orphaned_lambda_enis=True) ---------------------------------


def test_delete_removes_orphaned_lambda_interfaces():
    """Case 1 with the flag: both orphans are deleted, then the group."""
    fake = FakeEC2(
        interface_listings=[
            [
                _orphaned_lambda_interface("eni-085042e5c96fc7282"),
                _orphaned_lambda_interface("eni-0c52bba8fe12f7108"),
            ]
        ],
        delete_group_errors=[_dependency_violation(), None],
    )
    _security_group(fake).delete(remove_orphaned_lambda_enis=True)

    assert fake.deleted_interface_ids == ["eni-085042e5c96fc7282", "eni-0c52bba8fe12f7108"]
    assert fake.client.delete_security_group.call_count == 2


def test_delete_flag_leaves_in_use_lambda_interfaces():
    """Case 2 with the flag: in-use Lambda interfaces are not touched, and the error names them."""
    fake = FakeEC2(
        interface_listings=[[_in_use_lambda_interface("eni-0aaaaaaaaaaaaaaa1"), _in_use_lambda_interface("eni-0a2")]],
        delete_group_errors=[_dependency_violation()],
    )
    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(fake).delete(remove_orphaned_lambda_enis=True)

    fake.client.delete_network_interface.assert_not_called()
    # Nothing was removed, so the group delete isn't retried.
    assert fake.client.delete_security_group.call_count == 1
    assert [i.network_interface_id for i in exc_info.value.network_interfaces] == [
        "eni-0aaaaaaaaaaaaaaa1",
        "eni-0a2",
    ]


def test_delete_flag_leaves_instance_interface():
    """Case 3 with the flag: an instance's interface is not touched."""
    fake = FakeEC2(
        interface_listings=[[_instance_interface("eni-0bbbbbbbbbbbbbbb1")]],
        delete_group_errors=[_dependency_violation()],
    )
    with pytest.raises(IHSecurityGroupInUse):
        _security_group(fake).delete(remove_orphaned_lambda_enis=True)
    fake.client.delete_network_interface.assert_not_called()


def test_delete_flag_mixed_reports_what_remains():
    """Orphans go, the retry still fails, and the error lists only what remains."""
    orphan = _orphaned_lambda_interface("eni-085042e5c96fc7282")
    instance = _instance_interface("eni-0bbbbbbbbbbbbbbb1")
    fake = FakeEC2(
        interface_listings=[[orphan, instance], [instance]],
        delete_group_errors=[_dependency_violation(), _dependency_violation()],
    )
    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(fake).delete(remove_orphaned_lambda_enis=True)

    assert fake.deleted_interface_ids == ["eni-085042e5c96fc7282"]
    assert fake.client.delete_security_group.call_count == 2
    assert [i.network_interface_id for i in exc_info.value.network_interfaces] == ["eni-0bbbbbbbbbbbbbbb1"]
    assert exc_info.value.removed_network_interface_ids == ("eni-085042e5c96fc7282",)
    assert exc_info.value.message == (
        f"Security group {SG_ID} is in use by 1 network interface: "
        f"eni-0bbbbbbbbbbbbbbb1 (in-use, instance {INSTANCE_ID}). "
        "This call just removed 1 orphaned Lambda network interface from it: eni-085042e5c96fc7282. "
        "AWS can take a moment to release the group after that; deleting it again shortly may succeed."
    )


def test_delete_flag_orphan_already_gone():
    """An orphan that is already gone counts as removed: the group delete is retried."""
    fake = FakeEC2(
        interface_listings=[[_orphaned_lambda_interface("eni-085042e5c96fc7282")]],
        delete_group_errors=[_dependency_violation(), None],
        delete_interface_errors={
            "eni-085042e5c96fc7282": _make_client_error("InvalidNetworkInterfaceID.NotFound"),
        },
    )
    _security_group(fake).delete(remove_orphaned_lambda_enis=True)
    assert fake.client.delete_security_group.call_count == 2


def test_delete_flag_orphan_delete_fails(caplog):
    """An orphan that can't be deleted is logged; the others still go, and the error lists what remains."""
    stuck = _orphaned_lambda_interface("eni-0c52bba8fe12f7108")
    fake = FakeEC2(
        interface_listings=[[_orphaned_lambda_interface("eni-085042e5c96fc7282"), stuck], [stuck]],
        delete_group_errors=[_dependency_violation(), _dependency_violation()],
        delete_interface_errors={
            "eni-0c52bba8fe12f7108": _make_client_error("UnauthorizedOperation", "not allowed"),
        },
    )
    with caplog.at_level(logging.WARNING, logger="infrahouse_core.aws.security_group"):
        with pytest.raises(IHSecurityGroupInUse) as exc_info:
            _security_group(fake).delete(remove_orphaned_lambda_enis=True)

    assert fake.deleted_interface_ids == ["eni-085042e5c96fc7282", "eni-0c52bba8fe12f7108"]
    assert [i.network_interface_id for i in exc_info.value.network_interfaces] == ["eni-0c52bba8fe12f7108"]
    assert "eni-0c52bba8fe12f7108" in caplog.text
    assert "UnauthorizedOperation" in caplog.text


def test_delete_flag_all_orphan_deletes_fail():
    """If no orphan could be removed, the group delete isn't retried."""
    fake = FakeEC2(
        interface_listings=[[_orphaned_lambda_interface("eni-085042e5c96fc7282")]],
        delete_group_errors=[_dependency_violation()],
        delete_interface_errors={
            "eni-085042e5c96fc7282": _make_client_error("UnauthorizedOperation", "not allowed"),
        },
    )
    with pytest.raises(IHSecurityGroupInUse):
        _security_group(fake).delete(remove_orphaned_lambda_enis=True)
    assert fake.client.delete_security_group.call_count == 1


def test_delete_flag_retry_not_released_yet():
    """
    EC2 hasn't released the group yet when the retry runs: the fresh lookup finds nothing, and the error
    names the interfaces this call removed instead of pointing at other accounts' rules.
    """
    fake = FakeEC2(
        interface_listings=[
            [
                _orphaned_lambda_interface("eni-085042e5c96fc7282"),
                _orphaned_lambda_interface("eni-0c52bba8fe12f7108"),
            ],
            [],
        ],
        delete_group_errors=[_dependency_violation(), _dependency_violation()],
    )
    with pytest.raises(IHSecurityGroupInUse) as exc_info:
        _security_group(fake).delete(remove_orphaned_lambda_enis=True)

    error = exc_info.value
    assert error.network_interfaces == ()
    assert error.removed_network_interface_ids == ("eni-085042e5c96fc7282", "eni-0c52bba8fe12f7108")
    assert error.message == (
        f"Security group {SG_ID} has a dependent object, but no network interface is in it. "
        "This call just removed 2 orphaned Lambda network interfaces from it: "
        "eni-085042e5c96fc7282, eni-0c52bba8fe12f7108. "
        "AWS can take a moment to release the group after that; deleting it again shortly may succeed."
    )
    assert "another account" not in error.message


def test_delete_flag_retry_other_error():
    """A retry that fails with an error other than DependencyViolation raises it as is."""
    fake = FakeEC2(
        interface_listings=[[_orphaned_lambda_interface("eni-085042e5c96fc7282")]],
        delete_group_errors=[_dependency_violation(), _make_client_error("UnauthorizedOperation", "not allowed")],
    )
    with pytest.raises(ClientError) as exc_info:
        _security_group(fake).delete(remove_orphaned_lambda_enis=True)

    assert exc_info.value.response["Error"]["Code"] == "UnauthorizedOperation"
    assert not isinstance(exc_info.value, IHSecurityGroupInUse)
    assert fake.client.delete_security_group.call_count == 2


def test_delete_flag_group_gone_on_retry():
    """If the group is gone by the retry, delete() succeeds."""
    fake = FakeEC2(
        interface_listings=[[_orphaned_lambda_interface("eni-085042e5c96fc7282")]],
        delete_group_errors=[_dependency_violation(), _make_client_error("InvalidGroup.NotFound")],
    )
    _security_group(fake).delete(remove_orphaned_lambda_enis=True)
    assert fake.client.delete_security_group.call_count == 2


def test_delete_flag_listing_fails():
    """With the flag, a failure to list the interfaces to clean up is raised: the cleanup can't run."""
    fake = FakeEC2(delete_group_errors=[_dependency_violation()])
    fake.interface_error = _make_client_error("UnauthorizedOperation", "not allowed")
    with pytest.raises(ClientError) as exc_info:
        _security_group(fake).delete(remove_orphaned_lambda_enis=True)
    assert exc_info.value.response["Error"]["Code"] == "UnauthorizedOperation"
    fake.client.delete_network_interface.assert_not_called()


def test_delete_flag_not_in_use():
    """With the flag, a group nothing uses is deleted with one call and no listing."""
    fake = FakeEC2()
    _security_group(fake).delete(remove_orphaned_lambda_enis=True)
    assert fake.client.delete_security_group.call_count == 1
    fake.client.get_paginator.assert_not_called()


def test_delete_flag_is_keyword_only():
    """The flag can't be passed positionally."""
    with pytest.raises(TypeError):
        SecurityGroup(SG_ID).delete(True)  # pylint: disable=too-many-function-args
