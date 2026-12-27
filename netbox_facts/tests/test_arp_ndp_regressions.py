"""Regression tests for ARP/NDP collector portability and VRF round-trip bugs."""

import re
from datetime import timedelta
from unittest.mock import MagicMock, patch

from dcim.models.device_components import Interface
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.utils import timezone
from extras.models.models import JournalEntry
from ipam.models.ip import IPAddress, Prefix
from ipam.models.vrfs import VRF
from jnpr.junos.exception import ConnectError, RpcError
from napalm.base.exceptions import CommandErrorException, ConnectionException

from netbox_facts.choices import CollectionTypeChoices, EntryActionChoices, EntryStatusChoices
from netbox_facts.constants import AUTO_D_TAG
from netbox_facts.helpers.applier import apply_entries
from netbox_facts.helpers.collector import NapalmCollector
from netbox_facts.helpers.netbox import resolve_napalm_interfaces_ip_addresses, resolve_vrf
from netbox_facts.models.facts_report import FactsReport
from netbox_facts.models.mac import MACAddress
from netbox_facts.models.orphans import OrphanCandidate
from netbox_facts.napalm.junos import EnhancedJunOSDriver
from netbox_facts.napalm.utils import junos_views
from netbox_facts.tests.test_helpers import CollectorTestMixin


class ArpNdpCollectorTestMixin(CollectorTestMixin):
    """Collector mixin with a permissive interface regex for ARP/NDP tests."""

    def _make_collector(self, plan):
        collector = super()._make_collector(plan)
        collector._interfaces_re = re.compile(r".*")
        return collector

    @staticmethod
    def _default_instance_for(interface_name):
        """Standard-driver get_network_instances payload for the global table."""
        return {
            "default": {
                "name": "default",
                "type": "DEFAULT_INSTANCE",
                "state": {"route_distinguisher": ""},
                "interfaces": {"interface": {interface_name: {}}},
            },
        }


class ArpStrIpPortabilityTest(ArpNdpCollectorTestMixin, TestCase):
    """The ARP/NDP pipeline must accept the str ip values standard drivers return."""

    def test_arp_processes_standard_driver_str_ip_table(self):
        """Str-ip ARP rows from standard NAPALM drivers are processed, not fatal.

        Regression test for issue #43: 'ip' values are plain strings on every
        standard NAPALM driver, and the str-in-network membership test raised
        AttributeError, aborting the whole run.
        """
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_ARP,
            name="Plan-arp-str-ip",
        )
        device = self._create_device("arp-strip-dev1")
        Interface.objects.create(device=device, name="Ethernet1", type="1000base-t")
        Prefix.objects.create(prefix="10.1.0.0/24")
        collector = self._make_collector(plan)
        collector._current_device = device

        driver = MagicMock()
        driver.get_arp_table.return_value = [
            {
                "interface": "Ethernet1",
                "mac": "AA:BB:CC:DD:EE:30",
                "ip": "10.1.0.50",
                "age": 12.0,
            },
        ]
        driver.get_interfaces_ip.return_value = {
            "Ethernet1": {"ipv4": {"10.1.0.1": {"prefix_length": 24}}},
        }
        driver.get_network_instances.return_value = self._default_instance_for("Ethernet1")

        collector.arp(driver)

        self.assertTrue(MACAddress.objects.filter(mac_address="AA:BB:CC:DD:EE:30").exists())
        self.assertTrue(IPAddress.objects.filter(address="10.1.0.50/24").exists())


class GeneratorRpcErrorHandlingTest(ArpNdpCollectorTestMixin, TestCase):
    """RPC errors surfacing when a generator getter is iterated must not escape."""

    @staticmethod
    def _failing_table(exc):
        raise exc
        yield  # unreachable; makes this function a generator function

    def _driver_with_failing_table(self, getter_name):
        driver = MagicMock()
        table = self._failing_table(CommandErrorException("RPC failed mid-stream"))
        getattr(driver, getter_name).return_value = table
        driver.get_network_instances.return_value = {}
        driver.get_interfaces_ip.return_value = {}
        return driver

    def test_arp_generator_rpc_error_is_logged_and_skipped(self):
        """An RPC error at first iteration of the ARP table skips the device.

        Regression test for issue #44: generator getters defer the RPC past
        _napalm_rpc, so iteration-time errors escaped arp() and aborted the
        entire multi-device run.
        """
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_ARP,
            name="Plan-arp-gen-error",
        )
        collector = self._make_collector(plan)
        collector._current_device = self._create_device("arp-gen-dev1")
        driver = self._driver_with_failing_table("get_arp_table")

        with patch.object(collector, "_log_failure") as log_failure:
            collector.arp(driver)

        log_failure.assert_called()
        self.assertEqual(MACAddress.objects.count(), 0)

    def test_ndp_generator_rpc_error_is_logged_and_skipped(self):
        """An RPC error at first iteration of the NDP table skips the device (issue #44)."""
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_NDP,
            name="Plan-ndp-gen-error",
        )
        collector = self._make_collector(plan)
        collector._current_device = self._create_device("ndp-gen-dev1")
        driver = self._driver_with_failing_table("get_ipv6_neighbors_table")

        with patch.object(collector, "_log_failure") as log_failure:
            collector.ndp(driver)

        log_failure.assert_called()
        self.assertEqual(MACAddress.objects.count(), 0)


class EnhancedJunosRpcTranslationTest(TestCase):
    """EnhancedJunOSDriver getters translate PyEZ errors to NAPALM exceptions."""

    @staticmethod
    def _make_driver():
        return EnhancedJunOSDriver("192.0.2.1", "user", "secret")

    def test_get_arp_table_translates_rpc_error(self):
        """A PyEZ RpcError during the ARP RPC becomes CommandErrorException (issue #44)."""
        driver = self._make_driver()
        with patch.object(junos_views, "junos_arp_table") as table_cls:
            table_cls.return_value.get.side_effect = RpcError()
            with self.assertRaises(CommandErrorException):
                list(driver.get_arp_table())

    def test_get_ipv6_neighbors_table_translates_connect_error(self):
        """A PyEZ ConnectError during the NDP RPC becomes ConnectionException (issue #44)."""
        driver = self._make_driver()
        with patch.object(junos_views, "junos_ipv6_neighbors_table") as table_cls:
            table_cls.return_value.get.side_effect = ConnectError(MagicMock())
            with self.assertRaises(ConnectionException):
                list(driver.get_ipv6_neighbors_table())


class NetworkInstancesUnsupportedTest(ArpNdpCollectorTestMixin, TestCase):
    """Drivers without get_network_instances must not abort ARP collection."""

    def test_arp_proceeds_when_get_network_instances_unsupported(self):
        """arp() completes without VRF context when get_network_instances raises.

        Regression test for issue #45: NAPALM's iosxr drivers do not
        implement get_network_instances, and the unguarded call let the
        base class NotImplementedError abort the whole run even though the
        getters ARP actually needs are implemented.
        """
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_ARP,
            name="Plan-arp-no-netinst",
        )
        device = self._create_device("arp-noinst-dev1")
        Interface.objects.create(device=device, name="GigabitEthernet0/0/0/1", type="1000base-t")
        Prefix.objects.create(prefix="10.3.0.0/24")
        collector = self._make_collector(plan)
        collector._current_device = device

        driver = MagicMock()
        driver.get_network_instances.side_effect = NotImplementedError
        driver.get_arp_table.return_value = [
            {
                "interface": "GigabitEthernet0/0/0/1",
                "mac": "AA:BB:CC:DD:EE:40",
                "ip": "10.3.0.50",
                "age": 5.0,
            },
        ]
        driver.get_interfaces_ip.return_value = {
            "GigabitEthernet0/0/0/1": {"ipv4": {"10.3.0.1": {"prefix_length": 24}}},
        }

        collector.arp(driver)

        self.assertTrue(MACAddress.objects.filter(mac_address="AA:BB:CC:DD:EE:40").exists())
        self.assertTrue(IPAddress.objects.filter(address="10.3.0.50/24").exists())


class VrfNameRoundTripTest(ArpNdpCollectorTestMixin, TestCase):
    """Recorded VRF values must round-trip through resolve_vrf on apply."""

    @staticmethod
    def _l3vrf_instance_for(vrf, interface_name):
        return {
            vrf.name: {
                "name": vrf.name,
                "type": "L3VRF",
                "state": {"route_distinguisher": str(vrf.rd)},
                "interfaces": {"interface": {interface_name: {}}},
            },
        }

    def test_detected_vrf_is_name_when_vrf_has_rd(self):
        """Detected entries store the VRF name, not str(VRF).

        Regression test for issue #52: str(VRF) is 'name (rd)' when a route
        distinguisher is set, so the applier's resolve_vrf lookup failed on
        detect-then-apply and the IP landed in the global table.
        """
        vrf = VRF.objects.create(name="VRF_RD", rd="65000:1")
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_ARP,
            name="Plan-arp-vrf-rd",
            detect_only=True,
        )
        device = self._create_device("arp-vrfrd-dev1")
        Interface.objects.create(device=device, name="Ethernet5", type="1000base-t")
        Prefix.objects.create(prefix="10.2.0.0/24", vrf=vrf)
        report = FactsReport.objects.create(collection_plan=plan)
        collector = self._make_collector(plan)
        collector._current_device = device
        collector._report = report

        driver = MagicMock()
        driver.get_arp_table.return_value = [
            {
                "interface": "Ethernet5",
                "mac": "AA:BB:CC:DD:EE:50",
                "ip": "10.2.0.50",
                "age": 3.0,
            },
        ]
        driver.get_interfaces_ip.return_value = {
            "Ethernet5": {"ipv4": {"10.2.0.1": {"prefix_length": 24}}},
        }
        driver.get_network_instances.return_value = self._l3vrf_instance_for(vrf, "Ethernet5")

        collector.arp(driver)

        entry = report.entries.first()
        self.assertIsNotNone(entry)
        self.assertEqual(entry.detected_values["vrf"], "VRF_RD")
        self.assertEqual(resolve_vrf(entry.detected_values["vrf"]), vrf)

    def test_stale_current_values_vrf_is_name_when_vrf_has_rd(self):
        """Stale entries store the VRF name in current_values, not str(VRF) (issue #52)."""
        vrf = VRF.objects.create(name="VRF_RD2", rd="65000:2")
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_ARP,
            name="Plan-arp-vrf-stale",
            detect_only=True,
        )
        device = self._create_device("arp-vrfstale-dev1")
        iface = Interface.objects.create(device=device, name="Ethernet6", type="1000base-t")
        Prefix.objects.create(prefix="10.4.0.0/24", vrf=vrf)

        stale_mac = MACAddress.objects.create(mac_address="AA:BB:CC:DD:EE:60")
        stale_mac.interfaces.add(iface)
        stale_ip = IPAddress.objects.create(address="10.4.0.99/24", vrf=vrf)
        stale_ip.tags.add(AUTO_D_TAG)
        stale_mac.ip_addresses.add(stale_ip)

        report = FactsReport.objects.create(collection_plan=plan)
        collector = self._make_collector(plan)
        collector._current_device = device
        collector._report = report

        driver = MagicMock()
        driver.get_arp_table.return_value = [
            {
                "interface": "Ethernet6",
                "mac": "AA:BB:CC:DD:EE:61",
                "ip": "10.4.0.50",
                "age": 3.0,
            },
        ]
        driver.get_interfaces_ip.return_value = {
            "Ethernet6": {"ipv4": {"10.4.0.1": {"prefix_length": 24}}},
        }
        driver.get_network_instances.return_value = self._l3vrf_instance_for(vrf, "Ethernet6")

        collector.arp(driver)

        stale_entry = report.entries.get(action=EntryActionChoices.ACTION_STALE)
        self.assertEqual(stale_entry.current_values["vrf"], "VRF_RD2")


class ArpVrfScopingTest(ArpNdpCollectorTestMixin, TestCase):
    """Neighbors are only filed in the routing table they were learned in."""

    def setUp(self):
        self.device = self._create_device("arp-scope-dev1")
        Interface.objects.create(device=self.device, name="Ethernet1", type="1000base-t")

    def _run_arp(self, instance_name=None, rows=(("Ethernet1", "10.7.0.50"),)):
        """Collect neighbors, with Ethernet1 in the global table or a named L3VRF."""
        plan = self._create_plan(collector_type=CollectionTypeChoices.TYPE_ARP)
        collector = self._make_collector(plan)
        collector._current_device = self.device
        collector._log_warning = MagicMock()

        driver = MagicMock()
        driver.get_arp_table.return_value = [
            {"interface": interface, "mac": "AA:BB:CC:DD:EE:70", "ip": ip, "age": 1.0} for interface, ip in rows
        ]
        driver.get_interfaces_ip.return_value = {"Ethernet1": {"ipv4": {"10.7.0.1": {"prefix_length": 24}}}}
        instances = self._default_instance_for("Ethernet1")
        if instance_name:
            instances["default"].update(name=instance_name, type="L3VRF")
        driver.get_network_instances.return_value = instances

        collector.arp(driver)
        return [call.args[0] for call in collector._log_warning.call_args_list]

    def test_unknown_vrf_is_reported_and_skipped(self):
        """An unresolvable device VRF is not the global table (issue #118)."""
        Prefix.objects.create(prefix="10.7.0.0/24")

        warnings = self._run_arp("CUSTOMER_X")

        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("Could not find a VRF named `CUSTOMER_X`", warnings[0])
        self.assertFalse(IPAddress.objects.exists())

    def test_unknown_vrf_is_reported_once_for_an_unsorted_table(self):
        """Drivers sort the table by address, so an interface's rows need not be adjacent (issue #118)."""
        Interface.objects.create(device=self.device, name="Ethernet2", type="1000base-t")

        warnings = self._run_arp(
            "CUSTOMER_X", rows=[("Ethernet1", "10.7.0.50"), ("Ethernet2", "10.7.1.50"), ("Ethernet1", "10.7.0.51")]
        )

        self.assertEqual(len([w for w in warnings if "CUSTOMER_X" in w]), 1, warnings)

    def test_duplicate_vrf_name_is_reported_and_skipped(self):
        """A VRF name NetBox holds twice cannot be resolved either (issue #118)."""
        Prefix.objects.create(prefix="10.7.0.0/24")
        VRF.objects.create(name="TWICE")
        VRF.objects.create(name="TWICE")

        warnings = self._run_arp("TWICE")

        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("Duplicate VRF `TWICE`", warnings[0])
        self.assertFalse(IPAddress.objects.exists())

    def test_global_neighbor_needs_a_global_prefix(self):
        """A prefix modeled only inside a VRF does not cover the global table (issue #117)."""
        Prefix.objects.create(prefix="10.7.0.0/24", vrf=VRF.objects.create(name="CUSTOMER_Y"))

        warnings = self._run_arp()

        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("Could not find a NetBox prefix for `10.7.0.50`", warnings[0])
        self.assertFalse(IPAddress.objects.exists())

    def test_resolver_scopes_lookups_and_keeps_the_unresolved_marker(self):
        """An unresolved VRF leaves netbox_vrf absent and matches nothing (issues #117, #118)."""
        vrf = VRF.objects.create(name="CUSTOMER_Z")
        in_global = Prefix.objects.create(prefix="10.7.0.0/24")
        in_vrf = Prefix.objects.create(prefix="10.7.0.0/24", vrf=vrf)
        interfaces = {name: {"ipv4": {"10.7.0.1": {"prefix_length": 24}}} for name in ("global", "vrf", "unknown")}

        resolved = dict(
            resolve_napalm_interfaces_ip_addresses(
                interfaces,
                {
                    "global": {"name": "default", "netbox_vrf": None},
                    "vrf": {"name": "CUSTOMER_Z", "netbox_vrf": vrf},
                    "unknown": {"name": "NOT_IN_NETBOX"},
                },
            )
        )

        data = {name: addresses["10.7.0.1"] for name, addresses in resolved.items()}
        self.assertEqual(list(data["global"]["netbox_prefixes"]), [in_global])
        self.assertEqual(list(data["vrf"]["netbox_prefixes"]), [in_vrf])
        self.assertEqual(list(data["unknown"]["netbox_prefixes"]), [])
        self.assertIsNone(data["global"]["netbox_vrf"])
        self.assertNotIn("netbox_vrf", data["unknown"])


class ArpStaleSweepTest(ArpNdpCollectorTestMixin, TestCase):
    """Which neighbor addresses an ARP run may call stale."""

    MAC = "AA:BB:CC:DD:EE:80"

    def setUp(self):
        self.device = self._create_device("arp-sweep-dev1")
        self.interface = Interface.objects.create(device=self.device, name="Ethernet1", type="1000base-t")
        Prefix.objects.create(prefix="10.8.0.0/24")
        self.mac = MACAddress.objects.create(mac_address=self.MAC)
        self.mac.interfaces.add(self.interface)

    def _known_ip(self, address, vrf=None):
        """An address an earlier run learned behind the MAC."""
        ip = IPAddress.objects.create(address=address, vrf=vrf)
        ip.tags.add(AUTO_D_TAG)
        self.mac.ip_addresses.add(ip)
        return ip

    def _run_arp(
        self,
        ip="10.8.0.50",
        skipped_row=None,
        instances=None,
        device=None,
        detect_only=True,
        grace=None,
        plan=None,
    ):
        """Collect one modeled neighbor, plus an optional (interface, ip) row; return the report."""
        plan = plan or self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_ARP,
            name=f"Plan-sweep-{FactsReport.objects.count()}",
            detect_only=detect_only,
            stale_grace_days=grace,
        )
        collector = self._make_collector(plan)
        collector._current_device = device or self.device
        collector._report = FactsReport.objects.create(collection_plan=plan)

        driver = MagicMock()
        rows = [("Ethernet1", ip), *([skipped_row] if skipped_row else [])]
        driver.get_arp_table.return_value = [
            {"interface": interface, "mac": self.MAC, "ip": address, "age": 1.0} for interface, address in rows
        ]
        driver.get_interfaces_ip.return_value = {
            "Ethernet1": {"ipv4": {"10.8.0.1": {"prefix_length": 24}}},
            "Ethernet2": {"ipv4": {"10.8.1.1": {"prefix_length": 24}}},
        }
        driver.get_network_instances.return_value = instances or self._default_instance_for("Ethernet1")
        collector.arp(driver)
        return collector._report

    def _stale(self, report):
        return list(report.entries.filter(action=EntryActionChoices.ACTION_STALE).values_list("object_id", flat=True))

    def test_only_addresses_missing_from_the_table_are_stale(self):
        """A stored mask that differs from the subnet's does not hide a sighting (issue #62)."""
        self._known_ip("10.8.0.50/25")
        gone = self._known_ip("10.8.0.99/24")

        self.assertEqual(self._stale(self._run_arp()), [gone.pk])

    def test_rows_skipped_for_modeling_reasons_still_count_as_seen(self):
        """An address in the table is not stale because NetBox lacks its context (issue #62)."""
        Interface.objects.create(device=self.device, name="Ethernet2", type="1000base-t")
        self._known_ip("10.8.1.50/24")

        for reason, interface in (("no prefix", "Ethernet2"), ("no interface", "Ethernet404")):
            with self.subTest(reason):
                report = self._run_arp(skipped_row=(interface, "10.8.1.50"))
                self.assertTrue(report.entries.exists())
                self.assertEqual(self._stale(report), [])

    def test_a_row_in_an_unresolved_vrf_speaks_for_every_routing_table(self):
        """With the VRF unknown, the stored address may be the one that was seen (issue #62)."""
        self._known_ip("10.8.0.50/24", vrf=VRF.objects.create(name="RENAMED_IN_NETBOX"))
        gone = self._known_ip("10.8.0.99/24")
        instances = self._default_instance_for("Ethernet1")
        instances["default"].update(name="CUSTOMER_X", type="L3VRF")

        self.assertEqual(self._stale(self._run_arp(instances=instances)), [gone.pk])

    def test_the_last_device_to_see_an_address_decides(self):
        """A MAC behind two devices does not make one answer for the other (issue #62)."""
        other = self._create_device("arp-sweep-dev2")
        self.mac.interfaces.add(Interface.objects.create(device=other, name="Ethernet1", type="1000base-t"))
        shared = self._known_ip("10.8.0.99/24")

        self._run_arp(ip="10.8.0.99", device=other)
        self.assertEqual(self._stale(self._run_arp()), [])

        self._run_arp(ip="10.8.0.99")
        self.assertEqual(self._stale(self._run_arp()), [shared.pk])

    def _assigned_stale_ip(self):
        """A stale address that also answers for a MAC of an unrelated device, and is assigned."""
        ip = self._known_ip("10.8.0.99/24")
        ip.assigned_object = self.interface
        ip.save()
        unrelated = MACAddress.objects.create(mac_address="AA:BB:CC:DD:EE:81")
        unrelated.ip_addresses.add(ip)
        return ip, unrelated

    def _assert_only_the_link_is_gone(self, ip, unrelated):
        """The address survives as it was, minus this device's MAC, and says why."""
        ip.refresh_from_db()
        self.assertEqual(ip.assigned_object, self.interface)
        self.assertEqual(list(ip.mac_addresses.all()), [unrelated])
        journal = JournalEntry.objects.get(
            assigned_object_type=ContentType.objects.get_for_model(ip), assigned_object_id=ip.pk
        )
        self.assertIn(self.MAC, journal.comments)
        self.assertIn(str(self.device), journal.comments)

    def test_an_applying_run_without_grace_leaves_the_link_for_review(self):
        """One table without an idle host is no reason to unlink it unasked (issue #61)."""
        ip, _ = self._assigned_stale_ip()

        report = self._run_arp(detect_only=False)

        entry = report.entries.get(action=EntryActionChoices.ACTION_STALE)
        self.assertEqual(entry.status, EntryStatusChoices.STATUS_PENDING)
        self.assertTrue(self.mac.ip_addresses.filter(pk=ip.pk).exists())

    def test_an_applying_run_unlinks_an_address_past_its_grace(self):
        """Once the grace period has run out, a direct run acts on the entry itself (issue #61)."""
        ip, unrelated = self._assigned_stale_ip()

        self.assertEqual(self._stale(self._run_arp(detect_only=False, grace=3)), [])
        self.assertTrue(self.mac.ip_addresses.filter(pk=ip.pk).exists())

        with patch.object(NapalmCollector, "_past_grace", side_effect=lambda device, model, absent: absent):
            report = self._run_arp(detect_only=False, grace=3)

        entry = report.entries.get(action=EntryActionChoices.ACTION_STALE)
        self.assertEqual(entry.status, EntryStatusChoices.STATUS_APPLIED)
        self._assert_only_the_link_is_gone(ip, unrelated)
        self.assertEqual(self._stale(self._run_arp()), [])

    def test_a_sighting_on_any_device_restarts_the_grace_period(self):
        """An absence one device started does not outlive a sighting on another (issue #61)."""
        other = self._create_device("arp-sweep-dev2")
        self.mac.interfaces.add(Interface.objects.create(device=other, name="Ethernet1", type="1000base-t"))
        ip = self._known_ip("10.8.0.99/24")
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_ARP, detect_only=False, stale_grace_days=3, name="Plan-shared"
        )

        self._run_arp(plan=plan)
        OrphanCandidate.objects.filter(plan=plan, object_id=ip.pk).update(
            first_missing=timezone.now() - timedelta(days=10)
        )
        self._run_arp(plan=plan, device=other, ip="10.8.0.99")
        report = self._run_arp(plan=plan, device=other)

        self.assertEqual(self._stale(report), [])
        self.assertTrue(self.mac.ip_addresses.filter(pk=ip.pk).exists())

    def test_applying_a_stale_entry_unlinks_the_address(self):
        """An applied stale entry has done what it says (issue #61)."""
        ip, unrelated = self._assigned_stale_ip()
        report = self._run_arp()
        entry = report.entries.get(action=EntryActionChoices.ACTION_STALE)
        self.assertTrue(self.mac.ip_addresses.filter(pk=ip.pk).exists())

        self.assertEqual(apply_entries(report, [entry.pk]), (1, 0))

        self._assert_only_the_link_is_gone(ip, unrelated)

    def test_applying_a_stale_entry_refuses_an_address_no_longer_owned(self):
        """Without the discovery tag the address is an operator's; the entry fails (issue #61)."""
        ip = self._known_ip("10.8.0.99/24")
        report = self._run_arp()
        entry = report.entries.get(action=EntryActionChoices.ACTION_STALE)
        ip.tags.clear()

        self.assertEqual(apply_entries(report, [entry.pk]), (0, 1))

        entry.refresh_from_db()
        self.assertIn("not automatically discovered", entry.error_message)
        self.assertTrue(self.mac.ip_addresses.filter(pk=ip.pk).exists())

    def test_applying_a_stale_entry_for_a_deleted_address_succeeds(self):
        """The absence the entry reports is already settled (issue #61)."""
        ip = self._known_ip("10.8.0.99/24")
        report = self._run_arp()
        entry = report.entries.get(action=EntryActionChoices.ACTION_STALE)
        ip.delete()

        self.assertEqual(apply_entries(report, [entry.pk]), (1, 0))


class ExecuteDispatchTest(ArpNdpCollectorTestMixin, TestCase):
    """execute() collector dispatch must not disguise collector-body errors."""

    def test_unknown_collector_type_raises_not_implemented(self):
        """An unknown collector type raises NotImplementedError (issue #43)."""
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_ARP,
            name="Plan-exec-unknown",
        )
        collector = self._make_collector(plan)
        collector._collector_type = "no_such_collector"
        collector._napalm_driver = MagicMock()
        collector._devices = []

        with self.assertRaises(NotImplementedError):
            collector.execute()

    def test_attribute_error_in_collector_body_is_reported_as_itself(self):
        """AttributeError inside a collector body stays an AttributeError.

        Regression test for issue #43: execute() converted every
        AttributeError raised while a collector ran into a misleading
        NotImplementedError.
        """
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_ARP,
            name="Plan-exec-attr-error",
        )
        device = self._create_device("exec-attr-dev1")
        iface = Interface.objects.create(device=device, name="mgmt0", type="1000base-t")
        ip = IPAddress.objects.create(address="192.0.2.10/24", assigned_object=iface)
        device.primary_ip4 = ip
        device.save()
        device.refresh_from_db()

        collector = self._make_collector(plan)
        collector._devices = [device]
        collector._napalm_driver = MagicMock()
        collector.arp = MagicMock(side_effect=AttributeError("real attribute bug"))

        with self.assertLogs("netbox_facts", level="ERROR"):
            collector.execute()

        outcome = collector._report.device_outcomes.get()
        self.assertEqual(outcome.message, "AttributeError: real attribute bug")
