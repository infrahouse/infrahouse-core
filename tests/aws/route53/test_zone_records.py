"""
Tests for Zone.add_record() and Zone.delete_record() against an in-memory Route53 (issue #145).

The fake holds A record sets the way Route53 returns them, duplicates included, so a test can seed the state
an older version wrote. Like Route53, it rejects a DELETE whose record set doesn't match the one it holds.
"""

import logging
from copy import deepcopy
from typing import Callable, Dict, List, Optional
from unittest import mock

import pytest
from botocore.exceptions import ClientError

from infrahouse_core.aws.route53.zone import Zone

ZONE_ID = "Z1234567890ABC"
ZONE_NAME = "example.com."


class FakeRoute53:
    """
    An in-memory Route53 hosted zone holding A record sets.

    :param error: Factory of the ``ClientError`` Route53 raises for a rejected change batch.
    :param records: Initial A records, ``{full_name: (ttl, [values])}``.
    """

    def __init__(self, error: Callable[[], ClientError], records: Optional[Dict[str, tuple]] = None):
        self._error = error
        self.record_sets: Dict[str, dict] = {}
        self.change_batches: List[dict] = []
        for name, (ttl, values) in (records or {}).items():
            self.record_sets[name] = {
                "Name": name,
                "Type": "A",
                "TTL": ttl,
                "ResourceRecords": [{"Value": value} for value in values],
            }

    def change_resource_record_sets(self, HostedZoneId: str, ChangeBatch: dict) -> dict:  # pylint: disable=invalid-name
        """Apply a change batch the way Route53 does: all or nothing."""
        assert HostedZoneId == ZONE_ID
        self.change_batches.append(deepcopy(ChangeBatch))
        record_sets = deepcopy(self.record_sets)
        for change in ChangeBatch["Changes"]:
            record_set = change["ResourceRecordSet"]
            name = record_set["Name"]
            if change["Action"] == "CREATE":
                if name in record_sets:
                    raise self._error()
                record_sets[name] = deepcopy(record_set)
            elif change["Action"] == "UPSERT":
                record_sets[name] = deepcopy(record_set)
            elif change["Action"] == "DELETE":
                if record_sets.get(name) != record_set:
                    raise self._error()
                del record_sets[name]
            else:
                raise self._error()
        self.record_sets = record_sets
        return {"ChangeInfo": {"Status": "PENDING"}}

    def list_resource_record_sets(  # pylint: disable=invalid-name
        self, HostedZoneId: str, StartRecordName: str, StartRecordType: str, MaxItems: str
    ) -> dict:
        """Return record sets starting at ``StartRecordName``, the next one when it doesn't exist."""
        assert HostedZoneId == ZONE_ID
        assert StartRecordType == "A"
        names = sorted(name for name in self.record_sets if name >= StartRecordName)[: int(MaxItems)]
        return {
            "ResourceRecordSets": [deepcopy(self.record_sets[name]) for name in names],
            "IsTruncated": False,
            "MaxItems": MaxItems,
        }

    def values(self, hostname: str) -> Optional[List[str]]:
        """Values of the A record ``hostname`` holds, ``None`` if there is no such record."""
        record_set = self.record_sets.get(f"{hostname}.{ZONE_NAME}")
        return None if record_set is None else [r["Value"] for r in record_set["ResourceRecords"]]

    def written_values(self) -> List[List[str]]:
        """The values of every record set written by a CREATE or UPSERT, in order."""
        return [
            [r["Value"] for r in change["ResourceRecordSet"]["ResourceRecords"]]
            for batch in self.change_batches
            for change in batch["Changes"]
            if change["Action"] in ("CREATE", "UPSERT")
        ]


@pytest.fixture
def route53(aws_error):
    """A factory of a ``(Zone, FakeRoute53)`` pair; the zone talks to the fake."""
    patchers = []

    def _make(records: Optional[Dict[str, tuple]] = None):
        fake = FakeRoute53(lambda: aws_error("route53", "InvalidChangeBatch"), records)
        for name, value in (("_client", fake), ("zone_id", ZONE_ID)):
            patcher = mock.patch.object(Zone, name, new_callable=mock.PropertyMock, return_value=value)
            patcher.start()
            patchers.append(patcher)
        return Zone(zone_name=ZONE_NAME), fake

    yield _make
    for patcher in patchers:
        patcher.stop()


def _assert_no_duplicates_written(fake: FakeRoute53):
    for values in fake.written_values():
        assert len(values) == len(set(values)), f"wrote duplicate values {values}"


def test_repro_sketch(route53, caplog):
    """The issue's repro: add, add again, delete, delete another IP. The record must not survive."""
    zone, fake = route53()

    zone.add_record("host", "1.2.3.4")
    assert fake.values("host") == ["1.2.3.4"]

    zone.add_record("host", "1.2.3.4")
    assert fake.values("host") == ["1.2.3.4"]

    zone.delete_record("host", "1.2.3.4")
    assert fake.values("host") is None

    batches = len(fake.change_batches)
    with caplog.at_level(logging.WARNING, logger="infrahouse_core.aws.route53.zone"):
        zone.delete_record("host", "9.9.9.9")
    assert len(fake.change_batches) == batches
    assert "Could not find A record" in caplog.text
    _assert_no_duplicates_written(fake)


def test_add_new_record(route53):
    """Adding to a hostname with no record creates it with one value and the given TTL."""
    zone, fake = route53()
    zone.add_record("www", "10.0.0.1", ttl=60)
    assert fake.change_batches == [
        {
            "Changes": [
                {
                    "Action": "CREATE",
                    "ResourceRecordSet": {
                        "Name": f"www.{ZONE_NAME}",
                        "Type": "A",
                        "TTL": 60,
                        "ResourceRecords": [{"Value": "10.0.0.1"}],
                    },
                }
            ]
        }
    ]


def test_add_second_ip(route53):
    """A new IP is appended after the existing ones."""
    zone, fake = route53({f"www.{ZONE_NAME}": (300, ["10.0.0.2"])})
    zone.add_record("www", "10.0.0.1")
    assert fake.values("www") == ["10.0.0.2", "10.0.0.1"]
    assert fake.change_batches[-1]["Changes"][0]["Action"] == "UPSERT"


@pytest.mark.parametrize(
    "existing, ip_address, expected",
    [
        pytest.param(["10.0.0.1"], "10.0.0.1", ["10.0.0.1"], id="single-value-present"),
        pytest.param(
            ["10.0.0.2", "10.0.0.1", "10.0.0.3"], "10.0.0.1", ["10.0.0.2", "10.0.0.1", "10.0.0.3"], id="present"
        ),
        pytest.param(["10.0.0.1", "10.0.0.1"], "10.0.0.1", ["10.0.0.1"], id="present-duplicated"),
        pytest.param(
            ["10.0.0.2", "10.0.0.1", "10.0.0.2", "10.0.0.1"], "10.0.0.1", ["10.0.0.2", "10.0.0.1"], id="all-duplicated"
        ),
        pytest.param(["10.0.0.2", "10.0.0.2"], "10.0.0.1", ["10.0.0.2", "10.0.0.1"], id="new-ip-repairs-other"),
    ],
)
def test_add_ip_never_writes_duplicates(route53, existing, ip_address, expected):
    """Adding an IP the record holds leaves one copy of it; an add repairs duplicates an older version wrote."""
    zone, fake = route53({f"www.{ZONE_NAME}": (300, existing)})
    zone.add_record("www", ip_address)
    assert fake.values("www") == expected
    _assert_no_duplicates_written(fake)


def test_delete_one_of_several(route53):
    """Deleting one IP UPSERTs the rest, in their order, with the record's current TTL."""
    zone, fake = route53({f"www.{ZONE_NAME}": (60, ["10.0.0.3", "10.0.0.1", "10.0.0.2"])})
    zone.delete_record("www", "10.0.0.1")
    assert fake.change_batches == [
        {
            "Changes": [
                {
                    "Action": "UPSERT",
                    "ResourceRecordSet": {
                        "Name": f"www.{ZONE_NAME}",
                        "Type": "A",
                        "TTL": 60,
                        "ResourceRecords": [{"Value": "10.0.0.3"}, {"Value": "10.0.0.2"}],
                    },
                }
            ]
        }
    ]


def test_delete_every_copy_of_ip(route53):
    """Every copy of the IP goes; duplicates of the remaining IPs are written once."""
    zone, fake = route53({f"www.{ZONE_NAME}": (300, ["10.0.0.1", "10.0.0.2", "10.0.0.1", "10.0.0.2"])})
    zone.delete_record("www", "10.0.0.1")
    assert fake.values("www") == ["10.0.0.2"]
    _assert_no_duplicates_written(fake)


def test_delete_last_ip(route53):
    """Deleting the only IP deletes the record with the TTL Route53 holds, not the default."""
    zone, fake = route53({f"www.{ZONE_NAME}": (60, ["10.0.0.1"])})
    zone.delete_record("www", "10.0.0.1")
    assert fake.values("www") is None
    assert fake.change_batches == [
        {
            "Changes": [
                {
                    "Action": "DELETE",
                    "ResourceRecordSet": {
                        "Name": f"www.{ZONE_NAME}",
                        "Type": "A",
                        "TTL": 60,
                        "ResourceRecords": [{"Value": "10.0.0.1"}],
                    },
                }
            ]
        }
    ]


def test_delete_from_duplicated_record(route53):
    """``[x, x]`` minus ``x`` deletes the record; the DELETE carries both copies, as Route53 holds them."""
    zone, fake = route53({f"www.{ZONE_NAME}": (120, ["10.0.0.1", "10.0.0.1"])})
    zone.delete_record("www", "10.0.0.1")
    assert fake.values("www") is None
    assert fake.change_batches == [
        {
            "Changes": [
                {
                    "Action": "DELETE",
                    "ResourceRecordSet": {
                        "Name": f"www.{ZONE_NAME}",
                        "Type": "A",
                        "TTL": 120,
                        "ResourceRecords": [{"Value": "10.0.0.1"}, {"Value": "10.0.0.1"}],
                    },
                }
            ]
        }
    ]


def test_delete_absent_ip(route53, caplog):
    """Deleting an IP the record doesn't hold logs a warning and changes nothing."""
    zone, fake = route53({f"www.{ZONE_NAME}": (300, ["10.0.0.1"])})
    with caplog.at_level(logging.WARNING, logger="infrahouse_core.aws.route53.zone"):
        zone.delete_record("www", "10.0.0.2")
    assert fake.change_batches == []
    assert fake.values("www") == ["10.0.0.1"]
    assert "Could not find A record" in caplog.text
    assert "10.0.0.2" in caplog.text


@pytest.mark.parametrize(
    "records",
    [
        pytest.param({}, id="empty-zone"),
        pytest.param({f"zzz.{ZONE_NAME}": (300, ["10.0.0.1"])}, id="next-record-is-another-name"),
    ],
)
def test_delete_absent_record(route53, caplog, records):
    """Deleting from a record that doesn't exist logs a warning and changes nothing."""
    zone, fake = route53(records)
    with caplog.at_level(logging.WARNING, logger="infrahouse_core.aws.route53.zone"):
        zone.delete_record("www", "10.0.0.1")
    assert fake.change_batches == []
    assert "Could not find A record" in caplog.text


def test_fake_rejects_mismatched_delete(route53):
    """The fake is as strict as Route53: a DELETE that doesn't match the record set fails."""
    _, fake = route53({f"www.{ZONE_NAME}": (60, ["10.0.0.1", "10.0.0.1"])})
    with pytest.raises(ClientError):
        fake.change_resource_record_sets(
            HostedZoneId=ZONE_ID,
            ChangeBatch={
                "Changes": [
                    {
                        "Action": "DELETE",
                        "ResourceRecordSet": {
                            "Name": f"www.{ZONE_NAME}",
                            "Type": "A",
                            "TTL": 300,
                            "ResourceRecords": [{"Value": "10.0.0.1"}],
                        },
                    }
                ]
            },
        )
    assert fake.values("www") == ["10.0.0.1", "10.0.0.1"]
