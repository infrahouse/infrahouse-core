"""
Module for a Route53 zone
"""

import logging
from typing import List

from infrahouse_core.aws import get_client
from infrahouse_core.aws.route53.exceptions import IHRecordNotFound, IHZoneNotFound
from infrahouse_core.validation import (
    validate_dns_name,
    validate_region,
    validate_role_arn,
    validate_zone_id,
)

LOG = logging.getLogger(__name__)


class Zone:
    """
    Zone represents a Route53 zone.
    The zone can be instantiated from either a zone identifier or name.
    Either of them must be not None. If both are not None, zone identifier is preferred.

    :param zone_id: Zone identifier.
    :type zone_id: str
    :param zone_name: Zone name.
    :type zone_name: str
    """

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, zone_id: str = None, zone_name: str = None, region: str = None, role_arn: str = None, session=None
    ):
        if zone_name is None and zone_id is None:
            raise RuntimeError("Either zone_id or zone_name must be passed. Both can't be None.")

        # Validate input parameters
        validate_zone_id(zone_id)
        validate_dns_name(zone_name)
        validate_region(region)
        validate_role_arn(role_arn)

        self._zone_id = zone_id
        self._zone_name = zone_name
        self._region = region
        self._role_arn = role_arn
        self._session = session
        self._client_instance = None

    @property
    def zone_id(self):
        """Zone identifier. Find by name if not specified during instantiation."""
        if self._zone_id is None:
            response = self._client.list_hosted_zones_by_name(DNSName=self.zone_name, MaxItems="1")
            if len(response["HostedZones"]) < 1:
                raise IHZoneNotFound(f"Route53 zone {self.zone_name} doesn't exist")

            if response["HostedZones"][0]["Name"] == self.zone_name:
                self._zone_id = response["HostedZones"][0]["Id"].split("/")[2]
            else:
                raise IHZoneNotFound(f"Route53 zone {self.zone_name} doesn't exist")

        return self._zone_id

    @property
    def zone_name(self):
        """Zone name. Find from zone identifier if not specified during instantiation."""
        if self._zone_name is None:
            try:
                response = self._client.get_hosted_zone(Id=self.zone_id)
                return response["HostedZone"]["Name"]
            except self._client.exceptions.NoSuchHostedZone as err:
                raise IHZoneNotFound(f"Route53 zone with identifier {self.zone_id} doesn't exist") from err

        if not self._zone_name.endswith("."):
            self._zone_name = self._zone_name + "."

        return self._zone_name

    @property
    def exists(self) -> bool:
        """
        Check whether the hosted zone currently exists.

        :return: ``True`` if the zone exists, ``False`` otherwise.
        """
        try:
            zone_id = self.zone_id
        except IHZoneNotFound:
            return False

        try:
            self._client.get_hosted_zone(Id=zone_id)
            return True
        except self._client.exceptions.NoSuchHostedZone:
            return False

    def delete(self) -> None:
        """
        Delete the hosted zone.

        Deletes all non-NS/SOA record sets first, then deletes the zone
        itself.  Idempotent -- does nothing if the zone does not exist.
        """
        try:
            zone_id = self.zone_id
        except IHZoneNotFound:
            LOG.info("Route53 zone %s does not exist.", self._zone_name)
            return

        try:
            # Delete all records except NS and SOA (required by AWS)
            paginator = self._client.get_paginator("list_resource_record_sets")
            for page in paginator.paginate(HostedZoneId=zone_id):
                changes = []
                for record_set in page["ResourceRecordSets"]:
                    if record_set["Type"] not in ("NS", "SOA"):
                        changes.append({"Action": "DELETE", "ResourceRecordSet": record_set})
                if changes:
                    self._client.change_resource_record_sets(
                        HostedZoneId=zone_id,
                        ChangeBatch={"Changes": changes},
                    )

            LOG.info("Deleting Route53 zone %s (%s)", self.zone_name, zone_id)
            self._client.delete_hosted_zone(Id=zone_id)
        except self._client.exceptions.NoSuchHostedZone:
            LOG.info("Route53 zone %s does not exist.", self._zone_id or self._zone_name)

    def add_record(self, hostname: str, ip_address: str, ttl: int = 300):
        """
        Add A record.
        If the hostname record already exists in the zone, the ip_address will be added.
        Otherwise, a new record is created.

        The record never holds a value twice: adding an IP address the record already holds keeps one copy of it,
        and the add removes duplicate values an older version of this method wrote. The values keep their order,
        with a new IP address last. The record is written with ``ttl``, whether it exists or not.

        :param hostname: Hostname without the domain part (e.g. ``"www"`` not ``"www.example.com"``).
        :type hostname: str
        :param ip_address: IP address to add to the record.
        :type ip_address: str
        :param ttl: Time-to-live in seconds (default 300).
        :type ttl: int

        Example::

            zone = Zone(zone_name="example.com", region="us-east-1")
            # Creates a new A record www.example.com -> 1.2.3.4
            zone.add_record("www", "1.2.3.4")
            # Adds a second IP to the same record
            zone.add_record("www", "5.6.7.8")
            # Keeps one copy of 1.2.3.4: the record already holds it
            zone.add_record("www", "1.2.3.4")
        """
        try:
            ip_list = self.search_hostname(hostname)
        except IHRecordNotFound:
            self._change_a_record("CREATE", f"{hostname}.{self.zone_name}", ttl, [ip_address])
            return

        self._change_a_record("UPSERT", f"{hostname}.{self.zone_name}", ttl, self._unique(ip_list + [ip_address]))

    def delete_record(self, hostname: str, ip_address: str):
        """
        Delete ip_address from the A record of hostname.

        Every copy of ip_address is removed. If no value is left, the record is deleted; otherwise the remaining
        values are written back, in their order, once each, with the record's current TTL.
        If the record doesn't exist or doesn't hold ip_address, a warning is logged and nothing changes.

        :param hostname: Hostname without the domain part (e.g. ``"www"`` not ``"www.example.com"``).
        :type hostname: str
        :param ip_address: IP address to remove from the record.
        :type ip_address: str
        """
        try:
            # One read gives the values and the TTL together: a DELETE must match the record set Route53 holds.
            record_set = self._get_a_record(hostname)
            ip_list = [record["Value"] for record in record_set["ResourceRecords"]]
            if ip_address not in ip_list:
                raise IHRecordNotFound(f"A record {record_set['Name']} doesn't hold {ip_address}")

            remaining = self._unique([ip for ip in ip_list if ip != ip_address])
            if remaining:
                self._change_a_record("UPSERT", record_set["Name"], record_set["TTL"], remaining)
            else:
                # the last IP address in the record, maybe in several copies; DELETE them as Route53 holds them
                self._change_a_record("DELETE", record_set["Name"], record_set["TTL"], ip_list)

        except IHRecordNotFound:
            LOG.warning(
                "Could not find A record in zone %s(%s) with hostname %s and IP address %s.",
                self.zone_name,
                self.zone_id,
                hostname,
                ip_address,
            )

    def search_hostname(self, hostname) -> List[str]:
        """
        Given a hostname, search an A record in the zone.
        The hostname should be w/o the domain part. I.e. foo, not foo.infrahouse.com.

        Returns a list of IP addresses or raises IHRecordNotFound.

        :param hostname: Hostname
        :type hostname: str
        :return: List of IP addresses
        :rtype: list(str)
        :raise IHRecordNotFound: if the given hostname can't be found.
        """
        return [record["Value"] for record in self._get_a_record(hostname)["ResourceRecords"]]

    @property
    def _client(self):
        if self._client_instance is None:
            if self._session is not None:
                self._client_instance = self._session.client("route53", region_name=self._region)
            else:
                self._client_instance = get_client("route53", region=self._region, role_arn=self._role_arn)
            LOG.debug("Created route53 client in %s region", self._client_instance.meta.region_name)
        return self._client_instance

    def _change_a_record(self, action: str, name: str, ttl: int, ip_list: List[str]) -> None:
        """
        Send one change of an A record set to Route53.

        :param action: ``CREATE``, ``UPSERT`` or ``DELETE``.
        :param name: Full record name, with the zone and the trailing dot.
        :param ttl: Record TTL in seconds.
        :param ip_list: Record values, written in this order.
        """
        self._client.change_resource_record_sets(
            HostedZoneId=self.zone_id,
            ChangeBatch={
                "Changes": [
                    {
                        "Action": action,
                        "ResourceRecordSet": {
                            "Name": name,
                            "Type": "A",
                            "TTL": ttl,
                            "ResourceRecords": [{"Value": ip} for ip in ip_list],
                        },
                    }
                ]
            },
        )

    def _get_a_record(self, hostname: str) -> dict:
        """
        Read the A record set of a hostname as Route53 holds it.

        :param hostname: Hostname without the domain part.
        :return: The record set, as ``list_resource_record_sets`` returns it.
        :raise IHRecordNotFound: if the given hostname can't be found.
        """
        full_name = f"{hostname}.{self.zone_name}"
        response = self._client.list_resource_record_sets(
            HostedZoneId=self.zone_id, StartRecordName=full_name, StartRecordType="A", MaxItems="1"
        )
        if response["ResourceRecordSets"] and response["ResourceRecordSets"][0]["Name"] == full_name:
            return response["ResourceRecordSets"][0]

        raise IHRecordNotFound(f"A record {full_name} not found")

    @staticmethod
    def _unique(ip_list: List[str]) -> List[str]:
        """
        Drop repeated values, keeping the first copy of each in place.

        :param ip_list: IP addresses, maybe with duplicates.
        :return: The IP addresses, once each, in the order they first appear.
        """
        return list(dict.fromkeys(ip_list))
