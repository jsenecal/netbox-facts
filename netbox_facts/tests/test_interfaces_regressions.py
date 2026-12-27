"""Regression tests for the interfaces collector and its helpers."""

import re
from unittest.mock import MagicMock, patch

from dcim.models.device_components import Interface
from dcim.models.devices import Device, VirtualChassis
from django.test import TestCase, override_settings
from ipam.choices import IPAddressRoleChoices
from ipam.models.fhrp import FHRPGroup
from ipam.models.ip import IPAddress, Prefix
from ipam.models.vrfs import VRF
from napalm.base.exceptions import ConnectionException

from netbox_facts.choices import CollectionTypeChoices, EntryActionChoices, EntryKindChoices
from netbox_facts.constants import AUTO_D_TAG
from netbox_facts.helpers.applier import apply_entries
from netbox_facts.helpers.change_hash import compute_change_hash
from netbox_facts.helpers.current_state import snapshot_entry
from netbox_facts.helpers.interface_ips import assign_interface_ip, plan_interface_ip
from netbox_facts.helpers.netbox import get_or_create_interface, resolve_napalm_network_instances
from netbox_facts.models import CollectionPlan, FactsReport, FactsReportEntry
from netbox_facts.models.mac import MACAddress
from netbox_facts.tests.test_helpers import CollectorTestMixin


class InterfacesRegressionTestMixin(CollectorTestMixin):
    """CollectorTestMixin with a real catch-all interface regex."""

    def _make_collector(self, plan):
        collector = super()._make_collector(plan)
        collector._interfaces_re = re.compile(r".*")
        return collector

    def _collect(self, device, ifaces, ifaces_ip=None, *, detect_only=False, pattern=r".*"):
        """Run the collector once against a device; return the run's report.

        ifaces maps an interface name to what differs from a plain port.
        """
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            name=f"Plan-{CollectionPlan.objects.count()}",
            detect_only=detect_only,
        )
        report = FactsReport.objects.create(collection_plan=plan)
        collector = self._make_collector(plan)
        collector._interfaces_re = re.compile(pattern)
        collector._current_device = device
        collector._report = report

        port = {
            "is_up": True,
            "is_enabled": True,
            "description": "",
            "last_flapped": -1.0,
            "speed": 1000.0,
            "mtu": 1500,
            "mac_address": "",
        }
        driver = MagicMock()
        driver.get_interfaces.return_value = {name: port | data for name, data in ifaces.items()}
        driver.get_interfaces_ip.return_value = ifaces_ip or {}
        driver.get_network_instances.return_value = {}
        collector.interfaces(driver)
        return report


class JunosAbbreviatedDestinationTest(InterfacesRegressionTestMixin, TestCase):
    """Junos trims trailing zero octets from inet destinations."""

    def test_abbreviated_inet_destinations_keep_real_prefix_length(self):
        """Regression test for issue #56: '10/8' and '172.16/16' destinations
        must produce /8 and /16 addresses, never fall back to /32."""
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            name="Plan-dest-pad",
        )
        device = self._create_device("dest-pad-dev")
        Interface.objects.create(device=device, name="xe-0/0/0", type="other")
        collector = self._make_collector(plan)
        collector._current_device = device

        driver = MagicMock()
        driver.get_interfaces.return_value = {
            "xe-0/0/0": {
                "is_up": True,
                "is_enabled": True,
                "description": "",
                "last_flapped": -1.0,
                "speed": 10000.0,
                "mtu": 1500,
                "mac_address": "",
                "logical_interfaces": {
                    "xe-0/0/0.0": {
                        "vrf": "",
                        "families": {
                            "inet": {
                                "addresses": {
                                    "10/8": {"local": "10.0.0.1", "preferred": True},
                                    "172.16/16": {"local": "172.16.5.1", "preferred": True},
                                    "10.0.1/24": {"local": "10.0.1.5", "preferred": True},
                                },
                            },
                        },
                    },
                },
            },
        }

        collector.interfaces(driver)

        self.assertTrue(IPAddress.objects.filter(address="10.0.0.1/8").exists())
        self.assertTrue(IPAddress.objects.filter(address="172.16.5.1/16").exists())
        self.assertTrue(IPAddress.objects.filter(address="10.0.1.5/24").exists())
        self.assertFalse(IPAddress.objects.filter(address="10.0.0.1/32").exists())
        self.assertFalse(IPAddress.objects.filter(address="172.16.5.1/32").exists())
        self.assertTrue(Prefix.objects.filter(prefix="10.0.0.0/8").exists())
        self.assertTrue(Prefix.objects.filter(prefix="172.16.0.0/16").exists())
        self.assertTrue(Prefix.objects.filter(prefix="10.0.1.0/24").exists())


class InterfaceMacReassignmentTest(InterfacesRegressionTestMixin, TestCase):
    """A changed hardware MAC must not trip the device_interface OneToOne."""

    def test_collector_releases_old_mac_row(self):
        """Regression test for issue #55: when an interface's MAC changes,
        the collector must release the old MACAddress row instead of
        raising IntegrityError and aborting the run."""
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            name="Plan-mac-swap",
        )
        device = self._create_device("mac-swap-dev")
        iface = Interface.objects.create(device=device, name="Ethernet1", type="1000base-t")
        old_mac = MACAddress.objects.create(mac_address="AA:BB:CC:DD:EE:01", device_interface=iface)
        collector = self._make_collector(plan)
        collector._current_device = device

        driver = MagicMock()
        driver.get_interfaces.return_value = {
            "Ethernet1": {
                "is_up": True,
                "is_enabled": True,
                "description": "",
                "last_flapped": -1.0,
                "speed": 1000.0,
                "mtu": 1500,
                "mac_address": "AA:BB:CC:DD:EE:02",
            },
        }
        driver.get_interfaces_ip.return_value = {}
        driver.get_network_instances.return_value = {}

        collector.interfaces(driver)

        old_mac.refresh_from_db()
        self.assertIsNone(old_mac.device_interface)
        new_mac = MACAddress.objects.get(mac_address="AA:BB:CC:DD:EE:02")
        self.assertEqual(new_mac.device_interface, iface)

    def test_applier_releases_old_mac_row(self):
        """Regression test for issue #55: applying a MAC entry for an
        interface already held by another MACAddress row must release the
        old row instead of failing the entry."""
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            name="Plan-mac-swap-apply",
            detect_only=True,
        )
        device = self._create_device("mac-swap-apply-dev")
        iface = Interface.objects.create(device=device, name="Ethernet1", type="1000base-t")
        old_mac = MACAddress.objects.create(mac_address="AA:BB:CC:DD:EE:11", device_interface=iface)
        report = FactsReport.objects.create(collection_plan=plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=device,
            object_repr="MACAddress AA:BB:CC:DD:EE:12",
            detected_values={"interface": "Ethernet1", "mac_address": "AA:BB:CC:DD:EE:12"},
            current_values={},
        )

        applied, failed = apply_entries(report, [entry.pk])

        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)
        old_mac.refresh_from_db()
        self.assertIsNone(old_mac.device_interface)
        new_mac = MACAddress.objects.get(mac_address="AA:BB:CC:DD:EE:12")
        self.assertEqual(new_mac.device_interface, iface)


class DetectOnlyInterfaceCreationTest(InterfacesRegressionTestMixin, TestCase):
    """detect_only=True must never create Interface objects."""

    def _detect_only_setup(self, name):
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            name=f"DetectOnly-{name}",
            detect_only=True,
        )
        device = self._create_device(name)
        report = FactsReport.objects.create(collection_plan=plan)
        collector = self._make_collector(plan)
        collector._current_device = device
        collector._report = report
        return device, report, collector

    def test_detect_only_generic_path_creates_no_interfaces(self):
        """Regression test for issue #47: a detect-only run against a device
        with no pre-created interfaces must leave Interface.objects untouched
        and still record a pending entry for the missing interface."""
        device, report, collector = self._detect_only_setup("detect-noiface-dev")

        driver = MagicMock()
        driver.get_interfaces.return_value = {
            "Ethernet1": {
                "is_up": True,
                "is_enabled": True,
                "description": "",
                "last_flapped": -1.0,
                "speed": 1000.0,
                "mtu": 1500,
                "mac_address": "AA:BB:CC:DD:EE:41",
            },
        }
        driver.get_interfaces_ip.return_value = {
            "Ethernet1": {"ipv4": {"10.41.0.1": {"prefix_length": 24}}},
        }
        driver.get_network_instances.return_value = {}

        collector.interfaces(driver)

        self.assertEqual(Interface.objects.filter(device=device).count(), 0)
        self.assertFalse(MACAddress.objects.filter(mac_address="AA:BB:CC:DD:EE:41").exists())
        self.assertFalse(IPAddress.objects.filter(address="10.41.0.1/24").exists())
        entries = report.entries.filter(object_repr="Interface Ethernet1")
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries[0].action, EntryActionChoices.ACTION_NEW)
        self.assertEqual(entries[0].status, "pending")

    def test_detect_only_logical_path_creates_no_interfaces(self):
        """Regression test for issue #47: the Junos logical path must not
        create the physical interface, and must record it exactly once."""
        device, report, collector = self._detect_only_setup("detect-nolog-dev")

        driver = MagicMock()
        driver.get_interfaces.return_value = {
            "ge-0/0/1": {
                "is_up": True,
                "is_enabled": True,
                "description": "",
                "last_flapped": -1.0,
                "speed": 1000.0,
                "mtu": 1500,
                "mac_address": "AA:BB:CC:DD:EE:42",
                "logical_interfaces": {
                    "ge-0/0/1.0": {
                        "vrf": "",
                        "families": {
                            "inet": {
                                "addresses": {
                                    "10.42.0.0/24": {"local": "10.42.0.1", "preferred": True},
                                },
                            },
                        },
                    },
                },
            },
        }

        collector.interfaces(driver)

        self.assertEqual(Interface.objects.filter(device=device).count(), 0)
        self.assertFalse(IPAddress.objects.filter(address="10.42.0.1/24").exists())
        entries = report.entries.filter(object_repr="Interface ge-0/0/1")
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries[0].action, EntryActionChoices.ACTION_NEW)

    def test_detect_only_missing_logical_unit_not_created(self):
        """Regression test for issue #47: a missing logical unit under an
        existing physical interface must be recorded, not created."""
        device, report, collector = self._detect_only_setup("detect-nounit-dev")
        Interface.objects.create(device=device, name="ge-0/0/2", type="1000base-t")

        driver = MagicMock()
        driver.get_interfaces.return_value = {
            "ge-0/0/2": {
                "is_up": True,
                "is_enabled": True,
                "description": "",
                "last_flapped": -1.0,
                "speed": 1000.0,
                "mtu": 1500,
                "mac_address": "AA:BB:CC:DD:EE:43",
                "logical_interfaces": {
                    "ge-0/0/2.0": {
                        "vrf": "",
                        "families": {
                            "inet": {
                                "addresses": {
                                    "10.43.0.0/24": {"local": "10.43.0.1", "preferred": True},
                                },
                            },
                        },
                    },
                },
            },
        }

        collector.interfaces(driver)

        self.assertEqual(Interface.objects.filter(device=device).count(), 1)
        self.assertFalse(IPAddress.objects.filter(address="10.43.0.1/24").exists())
        entries = report.entries.filter(object_repr="Interface ge-0/0/2.0")
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries[0].action, EntryActionChoices.ACTION_NEW)

    def test_applier_creates_interface_from_pending_entry(self):
        """Regression test for issue #47: the applier must create the
        interface recorded by a detect-only run, even without a MAC."""
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            name="DetectOnly-apply-iface",
            detect_only=True,
        )
        device = self._create_device("detect-apply-iface-dev")
        report = FactsReport.objects.create(collection_plan=plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=device,
            object_repr="Interface lo0",
            detected_values={"interface": "lo0", "mac_address": ""},
            current_values={},
        )

        applied, failed = apply_entries(report, [entry.pk])

        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)
        self.assertTrue(Interface.objects.filter(device=device, name="lo0").exists())


class StaleIpScopeTest(InterfacesRegressionTestMixin, TestCase):
    """The stale-IP sweep must only cover what this run could have seen."""

    def test_failed_ip_collection_skips_stale_sweep(self):
        """Regression test for issue #49: when get_interfaces_ip fails, the
        stale sweep must not run -- a transient RPC failure must not
        unassign every previously discovered IP on the device."""
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            name="Plan-stale-rpcfail",
        )
        device = self._create_device("stale-rpcfail-dev")
        iface = Interface.objects.create(device=device, name="Ethernet5", type="1000base-t")
        auto_ip = IPAddress.objects.create(address="10.51.0.1/24", assigned_object=iface)
        auto_ip.tags.add(AUTO_D_TAG)

        report = FactsReport.objects.create(collection_plan=plan)
        collector = self._make_collector(plan)
        collector._current_device = device
        collector._report = report

        driver = MagicMock()
        driver.get_interfaces.return_value = {
            "Ethernet5": {
                "is_up": True,
                "is_enabled": True,
                "description": "",
                "last_flapped": -1.0,
                "speed": 1000.0,
                "mtu": 1500,
                "mac_address": "AA:BB:CC:DD:EE:51",
            },
        }
        driver.get_interfaces_ip.side_effect = ConnectionException("timeout")

        collector.interfaces(driver)

        auto_ip.refresh_from_db()
        self.assertEqual(auto_ip.assigned_object, iface)
        self.assertEqual(report.entries.filter(action=EntryActionChoices.ACTION_STALE).count(), 0)

    def test_regex_excluded_interface_not_swept(self):
        """Regression test for issue #49: an AUTO_D IP on an interface
        excluded by the configured regex must not be flagged stale."""
        import re as _re

        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            name="Plan-stale-regex",
        )
        device = self._create_device("stale-regex-dev")
        mgmt = Interface.objects.create(device=device, name="Management1", type="1000base-t")
        auto_ip = IPAddress.objects.create(address="10.52.0.1/24", assigned_object=mgmt)
        auto_ip.tags.add(AUTO_D_TAG)

        report = FactsReport.objects.create(collection_plan=plan)
        collector = self._make_collector(plan)
        collector._interfaces_re = _re.compile(r"ge-.*")
        collector._current_device = device
        collector._report = report

        driver = MagicMock()
        driver.get_interfaces.return_value = {
            "ge-0/0/1": {
                "is_up": True,
                "is_enabled": True,
                "description": "",
                "last_flapped": -1.0,
                "speed": 1000.0,
                "mtu": 1500,
                "mac_address": "AA:BB:CC:DD:EE:52",
            },
        }
        driver.get_interfaces_ip.return_value = {}
        driver.get_network_instances.return_value = {}

        collector.interfaces(driver)

        auto_ip.refresh_from_db()
        self.assertEqual(auto_ip.assigned_object, mgmt)
        self.assertEqual(report.entries.filter(action=EntryActionChoices.ACTION_STALE).count(), 0)


class GenericPathVrfResolutionTest(InterfacesRegressionTestMixin, TestCase):
    """Unresolvable device VRFs must not collapse to the global table."""

    def _run_generic(self, name, instance_name, iface_name, ip_str):
        plan = self._create_plan(
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            name=f"Plan-{name}",
        )
        device = self._create_device(name)
        Interface.objects.create(device=device, name=iface_name, type="1000base-t")
        report = FactsReport.objects.create(collection_plan=plan)
        collector = self._make_collector(plan)
        collector._current_device = device
        collector._report = report

        driver = MagicMock()
        driver.get_interfaces.return_value = {
            iface_name: {
                "is_up": True,
                "is_enabled": True,
                "description": "",
                "last_flapped": -1.0,
                "speed": 1000.0,
                "mtu": 1500,
                "mac_address": "AA:BB:CC:DD:EE:61",
            },
        }
        driver.get_interfaces_ip.return_value = {
            iface_name: {"ipv4": {ip_str: {"prefix_length": 24}}},
        }
        driver.get_network_instances.return_value = {
            instance_name: {
                "name": instance_name,
                "type": "L3VRF",
                "state": {"route_distinguisher": "65000:61"},
                "interfaces": {"interface": {iface_name: {}}},
            },
        }

        collector.interfaces(driver)
        return device, report

    def test_unknown_vrf_ips_skipped_not_booked_globally(self):
        """Regression test for issue #57: IPs in a device VRF with no NetBox
        counterpart must be skipped with a missing-VRF entry, not created in
        the global table -- and must not steal an existing global IP."""
        other_device = self._create_device("unknown-vrf-other-dev")
        other_iface = Interface.objects.create(device=other_device, name="Ethernet1", type="1000base-t")
        global_ip = IPAddress.objects.create(address="10.61.0.1/24", assigned_object=other_iface)
        global_ip.tags.add(AUTO_D_TAG)

        device, report = self._run_generic("unknown-vrf-dev", "CUST_A", "Ethernet7", "10.61.0.1")

        global_ip.refresh_from_db()
        self.assertEqual(global_ip.assigned_object, other_iface)
        self.assertEqual(IPAddress.objects.filter(address="10.61.0.1/24").count(), 1)
        vrf_entries = report.entries.filter(object_repr="VRF CUST_A")
        self.assertEqual(vrf_entries.count(), 1)
        self.assertEqual(vrf_entries[0].action, EntryActionChoices.ACTION_NEW)
        self.assertEqual(vrf_entries[0].status, "pending")

    def test_duplicate_vrf_names_do_not_abort_run(self):
        """Regression test for issue #46: two NetBox VRFs sharing a name must
        not raise MultipleObjectsReturned out of the collector; the affected
        instance's IPs are skipped with a warning and no VRF entry."""
        VRF.objects.create(name="DUPVRF", rd="65000:1")
        VRF.objects.create(name="DUPVRF", rd="65000:2")

        device, report = self._run_generic("dup-vrf-dev", "DUPVRF", "Ethernet9", "10.62.0.1")

        self.assertFalse(IPAddress.objects.filter(address="10.62.0.1/24").exists())
        self.assertEqual(report.entries.filter(object_repr="VRF DUPVRF").count(), 0)

    def test_resolver_marks_duplicate_vrf(self):
        """Regression test for issue #46: resolve_napalm_network_instances
        must survive duplicate VRF names, leaving netbox_vrf unset and
        flagging the instance as a duplicate."""
        VRF.objects.create(name="DUPVRF2", rd="65000:3")
        VRF.objects.create(name="DUPVRF2", rd="65000:4")
        instances = {
            "DUPVRF2": {
                "instance_type": "L3VRF",
                "route_distinguisher": "65000:3",
                "interfaces": ["Ethernet1"],
            },
        }

        result = dict(resolve_napalm_network_instances(instances))

        self.assertNotIn("netbox_vrf", result["DUPVRF2"])
        self.assertTrue(result["DUPVRF2"].get("netbox_vrf_duplicate"))


class GenericPathInterfaceFilterTest(InterfacesRegressionTestMixin, TestCase):
    """The generic IP path honors the configured interface regex."""

    def test_excluded_interface_is_not_collected(self):
        """Regression test for issue #72: an interface the regex excludes
        must gain neither an Interface row nor its addresses."""
        device = self._create_device("generic-regex-dev")

        self._collect(
            device,
            {"Ethernet1": {}, "Management1": {}},
            {
                "Ethernet1": {"ipv4": {"10.72.0.1": {"prefix_length": 24}}},
                "Management1": {"ipv4": {"10.72.1.1": {"prefix_length": 24}}},
            },
            pattern=r"Ethernet.*",
        )

        self.assertEqual(list(device.interfaces.values_list("name", flat=True)), ["Ethernet1"])
        self.assertEqual([str(ip) for ip in IPAddress.objects.all()], ["10.72.0.1/24"])


class LinkLocalAddressTest(InterfacesRegressionTestMixin, TestCase):
    """IPv6 link-local addresses stay out of IPAM, whatever path finds them."""

    def test_generic_path_skips_ipv6_link_local(self):
        """Regression test for issue #77: IOS reports link-locals as /10,
        which must create neither the address nor an fe80::/10 prefix."""
        device = self._create_device("ll-generic-dev")

        self._collect(
            device,
            {"Ethernet1": {}},
            {
                "Ethernet1": {
                    "ipv4": {"169.254.10.1": {"prefix_length": 30}},
                    "ipv6": {"fe80::1": {"prefix_length": 10}, "2001:db8:77::1": {"prefix_length": 64}},
                },
            },
        )

        self.assertCountEqual([str(ip) for ip in IPAddress.objects.all()], ["169.254.10.1/30", "2001:db8:77::1/64"])
        self.assertCountEqual([str(p) for p in Prefix.objects.all()], ["169.254.10.0/30", "2001:db8:77::/64"])

    def test_logical_path_skips_ipv6_link_local(self):
        """Regression test for issue #77: the Junos path must not file every
        unit's link-local under one shared fe80::/64 prefix."""
        device = self._create_device("ll-logical-dev")
        addresses = {
            "2001:db8:78::/64": {"local": "2001:db8:78::1", "preferred": True},
            "fe80::/64": {"local": "fe80::2", "preferred": True},
        }

        self._collect(
            device,
            {"ge-0/0/0": {"logical_interfaces": {"ge-0/0/0.0": {"families": {"inet6": {"addresses": addresses}}}}}},
        )

        self.assertEqual([str(ip) for ip in IPAddress.objects.all()], ["2001:db8:78::1/64"])
        self.assertEqual([str(p) for p in Prefix.objects.all()], ["2001:db8:78::/64"])

    def test_recorded_link_local_is_not_flagged_stale(self):
        """Regression test for issue #77: an fe80 record from an earlier run
        is no longer looked for, so its absence must prove nothing."""
        device = self._create_device("ll-stale-dev")
        iface = Interface.objects.create(device=device, name="Ethernet1", type="1000base-t")
        link_local = IPAddress.objects.create(address="fe80::1/10", assigned_object=iface)
        link_local.tags.add(AUTO_D_TAG)

        report = self._collect(device, {"Ethernet1": {}}, {"Ethernet1": {"ipv6": {"fe80::1": {"prefix_length": 10}}}})

        link_local.refresh_from_db()
        self.assertEqual(link_local.assigned_object, iface)
        self.assertFalse(report.entries.filter(action=EntryActionChoices.ACTION_STALE).exists())


class InterfaceCreationParityTest(InterfacesRegressionTestMixin, TestCase):
    """An interface gets the same attributes whoever ends up creating it."""

    PORT = {"description": "to core", "is_enabled": False, "mtu": 9000}

    def _assert_port_attributes(self, device, *names):
        for name in names:
            with self.subTest(interface=name):
                iface = Interface.objects.get(device=device, name=name)
                self.assertEqual((iface.description, iface.enabled, iface.mtu), ("to core", False, 9000))

    def test_applied_interfaces_keep_reported_attributes(self):
        """Regression test for issue #73: applying a detect-only report must
        create a shut-down port as disabled, with its MTU and description."""
        device = self._create_device("parity-apply-dev")
        Interface.objects.create(device=device, name="ge-0/0/1", type="1000base-t")
        unit = {**self.PORT, "families": {}}
        report = self._collect(
            device,
            {
                "ge-0/0/0": {**self.PORT, "mac_address": "AA:BB:CC:DD:73:01"},
                "ge-0/0/1": {"logical_interfaces": {"ge-0/0/1.0": unit}},
                "ae0": {**self.PORT, "logical_interfaces": {"ae0.0": unit}},
            },
            detect_only=True,
        )

        _, failed = apply_entries(report, list(report.entries.values_list("pk", flat=True)))

        self.assertEqual(failed, 0)
        self._assert_port_attributes(device, "ge-0/0/0", "ge-0/0/1.0", "ae0")

    def test_lag_parent_created_from_its_own_entry(self):
        """Regression test for issue #73: a LAG entry applied before the one
        reporting its bundle must not create a bundle without attributes."""
        device = self._create_device("parity-lag-dev")
        Interface.objects.create(device=device, name="ge-0/0/0", type="1000base-t")
        member = {"families": {"aenet": {"ae_bundle": "ae0.0"}}}
        report = self._collect(
            device,
            {
                "ge-0/0/0": {"logical_interfaces": {"ge-0/0/0.0": member}},
                "ae0": {**self.PORT, "mac_address": "AA:BB:CC:DD:73:02"},
            },
            detect_only=True,
        )

        apply_entries(report, [report.entries.get(entry_kind=EntryKindChoices.KIND_LAG).pk])

        self._assert_port_attributes(device, "ae0")

    def test_generic_ip_path_keeps_reported_attributes(self):
        """Regression test for issue #73: an interface first created by the
        generic IP path (a loopback without a MAC) is no less described."""
        device = self._create_device("parity-generic-dev")

        self._collect(
            device,
            {"Loopback0": self.PORT},
            {"Loopback0": {"ipv4": {"10.73.0.1": {"prefix_length": 32}}}},
        )

        self._assert_port_attributes(device, "Loopback0")

    def test_attributes_netbox_cannot_store_do_not_block_creation(self):
        """A description longer than NetBox's field is cut, and a negative MTU
        dropped, instead of the database rejecting the interface."""
        device = self._create_device("parity-limits-dev")

        iface, created = get_or_create_interface(device, "ge-0/0/0", {"description": "x" * 300, "mtu": -1})

        self.assertTrue(created)
        self.assertEqual(iface.description, "x" * 200)
        self.assertIsNone(iface.mtu)

    def test_description_does_not_change_a_skipped_change(self):
        """A missing interface a reviewer skipped stays skipped when somebody
        edits its description on the device."""
        values = {"interface": "ge-0/0/0", "mac_address": ""}

        self.assertEqual(
            compute_change_hash(EntryKindChoices.KIND_INTERFACE, "Interface ge-0/0/0", values),
            compute_change_hash(
                EntryKindChoices.KIND_INTERFACE, "Interface ge-0/0/0", {**values, "description": "to core"}
            ),
        )


class SharedAddressTest(InterfacesRegressionTestMixin, TestCase):
    """An address another device holds is never taken away from it."""

    ADDRESS = "10.76.0.1/32"

    def _port(self, device_name, name="lo0", **device_kwargs):
        device = self._create_device(device_name, **device_kwargs)
        return Interface.objects.create(device=device, name=name, type="virtual")

    def _hold(self, iface, tagged=True, **kwargs):
        nb_ip = IPAddress.objects.create(address=self.ADDRESS, assigned_object=iface, **kwargs)
        if tagged:
            nb_ip.tags.add(AUTO_D_TAG)
        return nb_ip

    def _collect_address(self, iface, **kwargs):
        """Collect a device reporting the address on one interface; return its entry."""
        address, length = self.ADDRESS.split("/")
        report = self._collect(
            iface.device,
            {iface.name: {}},
            {iface.name: {"ipv4": {address: {"prefix_length": int(length)}}}},
            **kwargs,
        )
        return report.entries.get(entry_kind=EntryKindChoices.KIND_IP_ADDRESS)

    def _assert_conflict(self, entry, nb_ip, holder):
        """The entry waits as a conflict and the address has not moved."""
        nb_ip.refresh_from_db()
        self.assertEqual(nb_ip.assigned_object, holder)
        self.assertEqual(IPAddress.objects.count(), 1)
        self.assertEqual((entry.action, entry.status), ("changed", "pending"))

    @override_settings(ENFORCE_GLOBAL_UNIQUE=True)
    def test_unique_address_on_two_devices_is_a_conflict(self):
        """Regression test for issue #76: where NetBox allows one record per
        address, the second device records a conflict naming the holder."""
        holder, other = self._port("shared-a"), self._port("shared-b")
        nb_ip = self._hold(holder)

        entry = self._collect_address(other)

        self._assert_conflict(entry, nb_ip, holder)
        self.assertEqual(entry.current_values["assigned_object"], "lo0 on shared-a")

    @override_settings(ENFORCE_GLOBAL_UNIQUE=True)
    def test_applying_a_conflict_fails_with_the_reason(self):
        """Regression test for issue #76: applying a reviewed report must not
        take the address either, and must tell the reviewer why."""
        holder, other = self._port("shared-a"), self._port("shared-b")
        nb_ip = self._hold(holder)
        entry = self._collect_address(other, detect_only=True)

        apply_entries(entry.report, [entry.pk])

        entry.refresh_from_db()
        nb_ip.refresh_from_db()
        self.assertEqual(nb_ip.assigned_object, holder)
        self.assertEqual(entry.status, "failed")
        self.assertIn("lo0 on shared-a", entry.error_message)

    @override_settings(ENFORCE_GLOBAL_UNIQUE=False)
    def test_address_coexists_where_duplicates_are_allowed(self):
        """Regression test for issue #76: each device gets its own record,
        and later runs of either device confirm it."""
        holder, other = self._port("shared-a"), self._port("shared-b")
        self._hold(holder)

        self.assertEqual(self._collect_address(other).action, "new")

        self.assertCountEqual([ip.assigned_object for ip in IPAddress.objects.all()], [holder, other])
        for iface in (holder, other):
            self.assertEqual(self._collect_address(iface).action, "confirmed")
        self.assertEqual(IPAddress.objects.count(), 2)

    @override_settings(ENFORCE_GLOBAL_UNIQUE=True)
    def test_shared_role_coexists_under_enforced_uniqueness(self):
        """Regression test for issue #76: an anycast address is exempt from
        uniqueness as long as every record carries such a role."""
        holder, other = self._port("shared-a"), self._port("shared-b")
        self._hold(holder, tagged=False, role=IPAddressRoleChoices.ROLE_ANYCAST)

        self._collect_address(other)

        created = IPAddress.objects.get(assigned_object_id=other.pk)
        self.assertEqual(created.role, IPAddressRoleChoices.ROLE_ANYCAST)
        created.full_clean()

    def test_address_of_a_redundancy_group_is_confirmed(self):
        """A virtual address documented on its FHRP group stays there."""
        port = self._port("shared-a")
        group = FHRPGroup.objects.create(protocol="vrrp3", group_id=1)
        nb_ip = self._hold(group)

        self.assertEqual(self._collect_address(port).action, "confirmed")

        nb_ip.refresh_from_db()
        self.assertEqual(nb_ip.assigned_object, group)
        self.assertEqual(IPAddress.objects.count(), 1)

    def test_primary_address_moves_within_its_device(self):
        """A device's own primary address follows it from port to port."""
        old = self._port("shared-a")
        new = Interface.objects.create(device=old.device, name="lo1", type="virtual")
        nb_ip = self._hold(old)
        Device.objects.filter(pk=old.device_id).update(primary_ip4=nb_ip)

        self.assertEqual(self._collect_address(new).action, "changed")

        nb_ip.refresh_from_db()
        self.assertEqual(nb_ip.assigned_object, new)

    def test_primary_address_does_not_change_chassis_member(self):
        """Regression test for issue #76: NetBox forbids moving a primary
        address to another device, virtual chassis members included."""
        chassis = VirtualChassis.objects.create(name="shared-vc")
        master = self._port("shared-a", virtual_chassis=chassis, vc_position=1)
        member = self._port("shared-b", name="lo1", virtual_chassis=chassis, vc_position=2)
        VirtualChassis.objects.filter(pk=chassis.pk).update(master=master.device)
        nb_ip = self._hold(member)
        Device.objects.filter(pk=member.device_id).update(primary_ip4=nb_ip)

        entry = self._collect_address(Interface.objects.get(pk=master.pk))

        self._assert_conflict(entry, nb_ip, member)

    def test_unassigned_management_address_of_another_device_is_kept(self):
        """Regression test for issue #76: an address no interface holds can
        still be the out-of-band address of another device."""
        owner, other = self._port("shared-a"), self._port("shared-b")
        nb_ip = self._hold(None)
        Device.objects.filter(pk=owner.device_id).update(oob_ip=nb_ip)

        entry = self._collect_address(other)

        self._assert_conflict(entry, nb_ip, None)

    def test_ambiguous_duplicates_are_left_for_cleanup(self):
        """Two unassigned records of one address give no reason to pick one."""
        port = self._port("shared-a")
        records = [self._hold(None), self._hold(None)]

        self.assertEqual(self._collect_address(port).status, "pending")

        for nb_ip in records:
            nb_ip.refresh_from_db()
            self.assertIsNone(nb_ip.assigned_object)

    def test_stale_entry_detaches_only_its_own_device(self):
        """Regression test for issue #76: with one record per device, applying
        a stale entry must leave the other device's record assigned."""
        holder, other = self._port("shared-a"), self._port("shared-b")
        kept, stale = self._hold(holder), self._hold(other)
        report = self._collect(other.device, {"lo0": {}}, detect_only=True)

        entry = report.entries.get(action=EntryActionChoices.ACTION_STALE)
        self.assertEqual(snapshot_entry(entry).instance, stale)

        _, failed = apply_entries(report, [entry.pk])

        self.assertEqual(failed, 0)
        kept.refresh_from_db()
        stale.refresh_from_db()
        self.assertEqual((kept.assigned_object, stale.assigned_object), (holder, None))

    @override_settings(ENFORCE_GLOBAL_UNIQUE=False)
    def test_rediff_settles_a_stale_entry_whose_record_is_gone(self):
        """Regression test for issue #76: another device's record of the
        address says nothing about a removal from this one."""
        holder, other = self._port("shared-a"), self._port("shared-b")
        self._hold(holder)
        stale = self._hold(other)
        report = self._collect(other.device, {"lo0": {}}, detect_only=True)
        entry = report.entries.get(action=EntryActionChoices.ACTION_STALE)
        stale.delete()

        state = snapshot_entry(entry)

        self.assertIsNone(state.instance)
        self.assertTrue(state.resolved)

    @override_settings(ENFORCE_GLOBAL_UNIQUE=False)
    def test_rediff_reads_the_record_of_its_own_device(self):
        """Regression test for issue #76: a rediff must recognize the record
        on the entry's interface although another device holds one too."""
        holder, other = self._port("shared-a"), self._port("shared-b")
        self._hold(holder)
        entry = self._collect_address(other, detect_only=True)
        own = self._hold(other)

        state = snapshot_entry(entry)

        self.assertEqual((state.instance, state.resolved), (own, True))


class InterfaceMacOwnershipTest(InterfacesRegressionTestMixin, TestCase):
    """A MAC entry tells whether the interface already holds the MAC."""

    MAC = "AA:BB:CC:DD:74:01"

    def setUp(self):
        self.device = self._create_device("mac-owner-dev")
        self.ports = [
            Interface.objects.create(device=self.device, name=f"Ethernet{index}", type="1000base-t")
            for index in range(1, 4)
        ]

    def _collect_macs(self, *names, **kwargs):
        """Collect a device whose named ports report the MAC; return the entries."""
        report = self._collect(self.device, {name: {"mac_address": self.MAC} for name in names}, **kwargs)
        return list(report.entries.filter(entry_kind=EntryKindChoices.KIND_INTERFACE_MAC))

    def _holder(self):
        return MACAddress.objects.get(mac_address=self.MAC).device_interface

    def test_mac_of_another_device_is_reported_as_changed(self):
        """Regression test for issue #74: a MAC moving between interfaces is a
        change that names the previous holder, not a confirmation."""
        other = Interface.objects.create(device=self._create_device("mac-old-dev"), name="Ethernet9", type="other")
        MACAddress.objects.create(mac_address=self.MAC, device_interface=other)

        (entry,) = self._collect_macs("Ethernet1")

        self.assertEqual(entry.action, EntryActionChoices.ACTION_CHANGED)
        self.assertEqual(entry.current_values, {"device_interface": "Ethernet9 on mac-old-dev"})
        self.assertEqual(self._holder(), self.ports[0])

    def test_unclaimed_mac_is_new_to_the_interface(self):
        """Regression test for issue #74: a MAC known from an ARP table alone
        does not confirm that the interface holds it."""
        MACAddress.objects.create(mac_address=self.MAC)

        self.assertEqual([entry.action for entry in self._collect_macs("Ethernet1")], ["new"])
        self.assertEqual([entry.action for entry in self._collect_macs("Ethernet1")], ["confirmed"])

    def test_shared_mac_settles_on_one_interface(self):
        """Regression test for issue #74: ports sharing one system MAC must
        not take it from each other and report a change on every run."""
        names = [port.name for port in self.ports]

        self.assertEqual([entry.action for entry in self._collect_macs(*names)], ["new", "confirmed", "confirmed"])
        self.assertEqual(self._holder(), self.ports[0])

        entries = self._collect_macs(*reversed(names))
        self.assertEqual({entry.action for entry in entries}, {"confirmed"})
        self.assertEqual(self._holder(), self.ports[0])

    def test_applying_shared_mac_entries_keeps_the_first_holder(self):
        """Regression test for issue #74: only an entry that showed the
        reviewer the previous holder may take the MAC from it."""
        names = [port.name for port in self.ports]
        entries = self._collect_macs(*names, detect_only=True)
        report = entries[0].report

        _, failed = apply_entries(report, [entry.pk for entry in entries])

        self.assertEqual((failed, self._holder()), (0, self.ports[0]))

    def test_applying_a_move_takes_the_mac(self):
        """An approved move is carried out, and a rediff then agrees."""
        MACAddress.objects.create(mac_address=self.MAC, device_interface=self.ports[2])
        (entry,) = self._collect_macs("Ethernet1", detect_only=True)
        self.assertEqual(snapshot_entry(entry).values["device_interface"], "Ethernet3")

        apply_entries(entry.report, [entry.pk])

        self.assertEqual(self._holder(), self.ports[0])
        self.assertTrue(snapshot_entry(entry).resolved)


class CreatedObjectAtomicityTest(InterfacesRegressionTestMixin, TestCase):
    """An object that cannot be tagged would pass for one an operator made."""

    def test_an_untaggable_object_is_not_left_behind(self):
        device = self._create_device("untaggable-dev")
        port = Interface.objects.create(device=device, name="lo0", type="virtual")
        plan = plan_interface_ip(device, port, "192.0.2.1/32", None)

        with patch("netbox_facts.helpers.netbox.get_discovery_tag", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                get_or_create_interface(device, "lo1")
        with patch("netbox_facts.helpers.interface_ips.get_discovery_tag", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                assign_interface_ip(plan, port, "192.0.2.1/32", None, "")

        self.assertFalse(Interface.objects.filter(device=device, name="lo1").exists())
        self.assertFalse(IPAddress.objects.exists())
