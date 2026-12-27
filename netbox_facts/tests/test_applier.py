import unittest

from dcim.choices import DeviceStatusChoices
from dcim.models import (
    Cable,
    Device,
    DeviceRole,
    DeviceType,
    Manufacturer,
    Site,
)
from dcim.models.device_components import Interface, InventoryItem, ModuleBay
from dcim.models.modules import Module, ModuleType
from django.test import TestCase
from ipam.models.ip import IPAddress, Prefix
from ipam.models.vrfs import VRF

from netbox_facts.choices import (
    CollectionTypeChoices,
    EntryActionChoices,
    EntryStatusChoices,
    ReportStatusChoices,
)
from netbox_facts.constants import AUTO_D_TAG
from netbox_facts.helpers.applier import apply_entries, skip_entries
from netbox_facts.models import CollectionPlan, FactsReport, FactsReportEntry
from netbox_facts.models.mac import MACAddress

try:
    from netbox_routing.models import BGPPeer, BGPRouter, BGPScope

    HAS_NETBOX_ROUTING = True
except Exception:
    HAS_NETBOX_ROUTING = False


class ApplierTestMixin:
    """Shared setup for applier tests."""

    @classmethod
    def setUpTestData(cls):
        cls.site = Site.objects.create(name="Applier Site", slug="applier-site")
        cls.manufacturer = Manufacturer.objects.create(name="AppMfg", slug="appmfg")
        cls.device_type = DeviceType.objects.create(manufacturer=cls.manufacturer, model="AppModel", slug="appmodel")
        cls.role = DeviceRole.objects.create(name="AppRole", slug="approle")
        cls.device = Device.objects.create(
            name="applier-dev",
            site=cls.site,
            device_type=cls.device_type,
            role=cls.role,
            status=DeviceStatusChoices.STATUS_ACTIVE,
        )
        cls.plan = CollectionPlan.objects.create(
            name="Applier Plan",
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            napalm_driver="junos",
            device_status=[DeviceStatusChoices.STATUS_ACTIVE],
            detect_only=True,
        )


class ApplyInventoryEntryTest(ApplierTestMixin, TestCase):
    """Tests for applying inventory entries."""

    def test_apply_serial_change(self):
        """Applying a changed inventory entry should update the device serial."""
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_CHANGED,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr=f"Device {self.device.name}",
            detected_values={"serial_number": "APPLIED_SERIAL", "os_version": "21.2R3"},
            current_values={"serial_number": self.device.serial},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        entry.refresh_from_db()
        self.assertEqual(entry.status, EntryStatusChoices.STATUS_APPLIED)
        self.assertIsNotNone(entry.applied_at)

        self.device.refresh_from_db()
        self.assertEqual(self.device.serial, "APPLIED_SERIAL")


class ApplyInterfaceEntryTest(ApplierTestMixin, TestCase):
    """Tests for applying interface MAC entries."""

    def test_apply_creates_mac(self):
        """Applying a new interface entry should create a MACAddress."""
        Interface.objects.create(device=self.device, name="Ethernet1", type="1000base-t")
        report = FactsReport.objects.create(
            collection_plan=self.plan,
            status=ReportStatusChoices.STATUS_COMPLETED,
        )
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="Interface Ethernet1 MAC AA:BB:CC:DD:EE:77",
            detected_values={"interface": "Ethernet1", "mac_address": "AA:BB:CC:DD:EE:77"},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertTrue(MACAddress.objects.filter(mac_address="AA:BB:CC:DD:EE:77").exists())


class ApplyEthernetSwitchingEntryTest(ApplierTestMixin, TestCase):
    """Tests for applying ethernet switching entries."""

    def test_apply_creates_mac(self):
        Interface.objects.create(device=self.device, name="Ethernet1", type="1000base-t")
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_L2,
            device=self.device,
            object_repr="MACAddress AA:BB:CC:DD:EE:88 on Ethernet1",
            detected_values={"mac": "AA:BB:CC:DD:EE:88", "interface": "Ethernet1", "vlan": 100},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        mac = MACAddress.objects.get(mac_address="AA:BB:CC:DD:EE:88")
        self.assertEqual(mac.discovery_method, CollectionTypeChoices.TYPE_L2)


class ApplyLLDPEntryTest(ApplierTestMixin, TestCase):
    """Tests for applying LLDP cable entries (issue #82)."""

    def setUp(self):
        self.peer = Device.objects.create(
            name="applier-peer",
            site=self.site,
            device_type=self.device_type,
            role=self.role,
            status=DeviceStatusChoices.STATUS_ACTIVE,
        )
        for device in (self.device, self.peer):
            for name in ("Ethernet1", "Ethernet2"):
                Interface.objects.create(device=device, name=name, type="1000base-t")
        self.report = FactsReport.objects.create(collection_plan=self.plan)

    def _entry(self, local, local_port, remote, remote_port):
        return FactsReportEntry.objects.create(
            report=self.report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_LLDP,
            device=local,
            object_repr=f"Cable {local_port} to {remote.name}:{remote_port}",
            detected_values={
                "local_interface": local_port,
                "remote_device": remote.name,
                "remote_interface": remote_port,
            },
        )

    def test_both_ends_of_one_link_apply_to_the_same_cable(self):
        entries = [
            self._entry(self.device, "Ethernet1", self.peer, "Ethernet1"),
            self._entry(self.peer, "Ethernet1", self.device, "Ethernet1"),
        ]

        self.assertEqual(apply_entries(self.report, [entry.pk for entry in entries]), (2, 0))

        cable = Cable.objects.get()
        for entry in entries:
            entry.refresh_from_db()
            self.assertEqual(entry.status, EntryStatusChoices.STATUS_APPLIED)
            self.assertEqual(entry.object, cable)

    def test_a_cable_to_another_port_still_fails(self):
        first = self._entry(self.device, "Ethernet1", self.peer, "Ethernet1")
        apply_entries(self.report, [first.pk])
        conflicts = [
            self._entry(self.device, "Ethernet1", self.peer, "Ethernet2"),
            self._entry(self.device, "Ethernet2", self.peer, "Ethernet1"),
        ]

        self.assertEqual(apply_entries(self.report, [entry.pk for entry in conflicts]), (0, 2))
        self.assertEqual(Cable.objects.count(), 1)


class ApplyFailureTest(ApplierTestMixin, TestCase):
    """Tests for apply failures."""

    def test_apply_lldp_missing_device_fails(self):
        """Applying an LLDP entry with non-existent remote device should fail."""
        Interface.objects.create(device=self.device, name="Ethernet1", type="1000base-t")
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_LLDP,
            device=self.device,
            object_repr="Cable Ethernet1 ↔ nonexistent:Ethernet1",
            detected_values={
                "local_interface": "Ethernet1",
                "remote_device": "nonexistent-device",
                "remote_interface": "Ethernet1",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 0)
        self.assertEqual(failed, 1)

        entry.refresh_from_db()
        self.assertEqual(entry.status, EntryStatusChoices.STATUS_FAILED)
        self.assertTrue(len(entry.error_message) > 0)


class SkipEntriesTest(ApplierTestMixin, TestCase):
    """Tests for skip_entries."""

    def test_skip_entries(self):
        report = FactsReport.objects.create(collection_plan=self.plan)
        e1 = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="Skip test 1",
        )
        e2 = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_CHANGED,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="Skip test 2",
        )

        count = skip_entries(report, [e1.pk, e2.pk])
        self.assertEqual(count, 2)

        e1.refresh_from_db()
        e2.refresh_from_db()
        self.assertEqual(e1.status, EntryStatusChoices.STATUS_SKIPPED)
        self.assertEqual(e2.status, EntryStatusChoices.STATUS_SKIPPED)

    def test_skip_only_pending(self):
        """Already-applied entries should not be skipped."""
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            status=EntryStatusChoices.STATUS_APPLIED,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="Applied entry",
        )

        count = skip_entries(report, [entry.pk])
        self.assertEqual(count, 0)

        entry.refresh_from_db()
        self.assertEqual(entry.status, EntryStatusChoices.STATUS_APPLIED)


class ReportStatusTransitionTest(ApplierTestMixin, TestCase):
    """Tests for report status transitions after apply/skip."""

    def test_all_applied_sets_applied(self):
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_CHANGED,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="Status test",
            detected_values={"serial_number": "NEW"},
            current_values={"serial_number": "OLD"},
        )

        apply_entries(report, [entry.pk])
        report.refresh_from_db()
        self.assertEqual(report.status, ReportStatusChoices.STATUS_APPLIED)

    def test_partial_apply_sets_partial(self):
        report = FactsReport.objects.create(collection_plan=self.plan)
        e1 = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_EVPN,
            device=self.device,
            object_repr="Partial 1",
            detected_values={"mac": "AA:BB:CC:DD:EE:66"},
        )
        e2 = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_EVPN,
            device=self.device,
            object_repr="Partial 2",
            detected_values={"mac": "AA:BB:CC:DD:EE:55"},
        )

        # Apply only one
        apply_entries(report, [e1.pk])
        report.refresh_from_db()
        self.assertEqual(report.status, ReportStatusChoices.STATUS_PARTIAL)

    def test_all_skipped_sets_completed(self):
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="Skip status test",
        )

        skip_entries(report, [entry.pk])
        report.refresh_from_db()
        self.assertEqual(report.status, ReportStatusChoices.STATUS_COMPLETED)


class ApplyInterfaceLAGEntryTest(ApplierTestMixin, TestCase):
    """Tests for applying LAG membership entries."""

    def test_apply_lag_sets_parent(self):
        """Applying a LAG entry should set the interface's lag field."""
        ge_iface = Interface.objects.create(device=self.device, name="ge-0/0/0", type="1000base-t")
        ae_iface = Interface.objects.create(device=self.device, name="ae0", type="lag")
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="LAG ge-0/0/0 -> ae0",
            detected_values={"interface": "ge-0/0/0", "lag_parent": "ae0"},
            current_values={"lag_parent": None},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        ge_iface.refresh_from_db()
        self.assertEqual(ge_iface.lag, ae_iface)

    def test_apply_lag_missing_parent_creates_it(self):
        """Applying a LAG entry when ae parent doesn't exist should auto-create it."""
        Interface.objects.create(device=self.device, name="ge-0/0/1", type="1000base-t")
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="LAG ge-0/0/1 -> ae99",
            detected_values={"interface": "ge-0/0/1", "lag_parent": "ae99"},
            current_values={"lag_parent": None},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        # ae99 should have been auto-created as LAG type
        ae_iface = Interface.objects.get(device=self.device, name="ae99")
        self.assertEqual(ae_iface.type, "lag")
        self.assertTrue(ae_iface.tags.filter(name=AUTO_D_TAG).exists())

        # ge-0/0/1 should now point to ae99
        ge_iface = Interface.objects.get(device=self.device, name="ge-0/0/1")
        self.assertEqual(ge_iface.lag, ae_iface)


class ApplyInterfaceIPEntryTest(ApplierTestMixin, TestCase):
    """Tests for applying IP address entries."""

    def test_apply_ip_creates_address_and_prefix(self):
        """Applying an IP entry should create IPAddress and Prefix."""
        li = Interface.objects.create(device=self.device, name="ge-0/0/2.0", type="virtual")
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="IPAddress 10.0.5.1/24 on ge-0/0/2.0",
            detected_values={
                "logical_interface": "ge-0/0/2.0",
                "ip_address": "10.0.5.1/24",
                "vrf": None,
                "prefix": "10.0.5.0/24",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        ip = IPAddress.objects.get(address="10.0.5.1/24")
        self.assertEqual(ip.assigned_object, li)
        self.assertTrue(Prefix.objects.filter(prefix="10.0.5.0/24").exists())
        nb_prefix = Prefix.objects.get(prefix="10.0.5.0/24")
        self.assertTrue(nb_prefix.tags.filter(name=AUTO_D_TAG).exists())

    def test_apply_ip_with_vrf(self):
        """Applying an IP entry with VRF should link both IP and prefix to VRF."""
        vrf = VRF.objects.create(name="APPLY_VRF")
        li = Interface.objects.create(device=self.device, name="ge-0/0/3.100", type="virtual")
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="IPAddress 172.16.5.1/30 on ge-0/0/3.100",
            detected_values={
                "logical_interface": "ge-0/0/3.100",
                "ip_address": "172.16.5.1/30",
                "vrf": "APPLY_VRF",
                "prefix": "172.16.5.0/30",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)

        ip = IPAddress.objects.get(address="172.16.5.1/30")
        self.assertEqual(ip.vrf, vrf)
        self.assertEqual(ip.assigned_object, li)
        prefix = Prefix.objects.get(prefix="172.16.5.0/30")
        self.assertEqual(prefix.vrf, vrf)

    def test_apply_ip_host_route_no_prefix(self):
        """Applying a /32 host route should not create a prefix."""
        Interface.objects.create(device=self.device, name="lo0.0", type="virtual")
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="IPAddress 192.0.2.1/32 on lo0.0",
            detected_values={
                "logical_interface": "lo0.0",
                "ip_address": "192.0.2.1/32",
                "vrf": None,
                "prefix": "192.0.2.1/32",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)

        self.assertTrue(IPAddress.objects.filter(address="192.0.2.1/32").exists())
        self.assertFalse(Prefix.objects.filter(prefix="192.0.2.1/32").exists())

    def test_apply_ip_existing_unassigned_sets_interface(self):
        """Applying IP entry when IP exists but has no assigned_object should assign it."""
        li = Interface.objects.create(device=self.device, name="ge-0/0/4.0", type="virtual")
        existing_ip = IPAddress.objects.create(address="10.0.6.1/24")
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="IPAddress 10.0.6.1/24 on ge-0/0/4.0",
            detected_values={
                "logical_interface": "ge-0/0/4.0",
                "ip_address": "10.0.6.1/24",
                "vrf": None,
                "prefix": "10.0.6.0/24",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)

        existing_ip.refresh_from_db()
        self.assertEqual(existing_ip.assigned_object, li)


class ApplyInterfaceAutoCreateTest(ApplierTestMixin, TestCase):
    """Tests for auto-creation of missing interfaces during apply."""

    def test_apply_mac_creates_missing_interface(self):
        """Applying a MAC entry should auto-create the missing interface."""
        # No interface pre-created in NetBox
        report = FactsReport.objects.create(
            collection_plan=self.plan,
            status=ReportStatusChoices.STATUS_COMPLETED,
        )
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="Interface ge-0/0/5 MAC AA:BB:CC:DD:EE:B1",
            detected_values={"interface": "ge-0/0/5", "mac_address": "AA:BB:CC:DD:EE:B1"},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        # Interface should have been auto-created with type 'other'
        nb_iface = Interface.objects.get(device=self.device, name="ge-0/0/5")
        self.assertEqual(nb_iface.type, "other")
        self.assertTrue(nb_iface.tags.filter(name=AUTO_D_TAG).exists())

        # MAC should be linked to the auto-created interface
        mac = MACAddress.objects.get(mac_address="AA:BB:CC:DD:EE:B1")
        self.assertEqual(mac.device_interface, nb_iface)

    def test_apply_ip_creates_missing_logical_interface(self):
        """Applying an IP entry should auto-create the missing logical interface."""
        # No interface pre-created in NetBox
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="IPAddress 10.0.7.1/24 on ge-0/0/6.0",
            detected_values={
                "logical_interface": "ge-0/0/6.0",
                "ip_address": "10.0.7.1/24",
                "vrf": None,
                "prefix": "10.0.7.0/24",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        # Logical interface should have been auto-created as virtual
        nb_li = Interface.objects.get(device=self.device, name="ge-0/0/6.0")
        self.assertEqual(nb_li.type, "virtual")
        self.assertTrue(nb_li.tags.filter(name=AUTO_D_TAG).exists())

        # IP should be assigned to the auto-created interface
        ip = IPAddress.objects.get(address="10.0.7.1/24")
        self.assertEqual(ip.assigned_object, nb_li)

    def test_apply_ip_auto_created_logical_has_parent(self):
        """Auto-created sub-interface should have parent set to existing physical."""
        phys = Interface.objects.create(device=self.device, name="ge-0/0/7", type="1000base-t")
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="IPAddress 10.0.8.1/24 on ge-0/0/7.0",
            detected_values={
                "logical_interface": "ge-0/0/7.0",
                "ip_address": "10.0.8.1/24",
                "vrf": None,
                "prefix": "10.0.8.0/24",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        nb_li = Interface.objects.get(device=self.device, name="ge-0/0/7.0")
        self.assertEqual(nb_li.parent, phys)

    def test_apply_mac_auto_created_no_parent_when_physical(self):
        """Auto-created physical interface should have no parent."""
        report = FactsReport.objects.create(
            collection_plan=self.plan,
            status=ReportStatusChoices.STATUS_COMPLETED,
        )
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="Interface ge-0/0/8 MAC AA:BB:CC:DD:EE:C1",
            detected_values={"interface": "ge-0/0/8", "mac_address": "AA:BB:CC:DD:EE:C1"},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)

        nb_iface = Interface.objects.get(device=self.device, name="ge-0/0/8")
        self.assertIsNone(nb_iface.parent)


class ApplyIPReassignTest(ApplierTestMixin, TestCase):
    """Tests for applier handling of auto-discovered IP reassignment and stale cleanup."""

    def test_apply_ip_reassigns_auto_discovered(self):
        """Applier should update assignment on an AUTO_D_TAG IP with CHANGED action."""
        old_li = Interface.objects.create(device=self.device, name="ge-0/0/9.0", type="virtual")
        new_li = Interface.objects.create(device=self.device, name="ge-0/0/9.1", type="virtual")

        ip = IPAddress.objects.create(address="10.0.9.1/24", assigned_object=old_li)
        ip.tags.add(AUTO_D_TAG)

        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_CHANGED,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr="IPAddress 10.0.9.1/24 on ge-0/0/9.1",
            detected_values={
                "logical_interface": "ge-0/0/9.1",
                "ip_address": "10.0.9.1/24",
                "vrf": None,
                "prefix": "10.0.9.0/24",
            },
            current_values={
                "assigned_object": str(old_li),
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        ip.refresh_from_db()
        self.assertEqual(ip.assigned_object, new_li)

    def test_apply_stale_entry_unassigns_ip(self):
        """Applier should unassign a stale AUTO_D_TAG IP."""
        li = Interface.objects.create(device=self.device, name="ge-0/0/10.0", type="virtual")

        ip = IPAddress.objects.create(address="10.0.10.1/24", assigned_object=li)
        ip.tags.add(AUTO_D_TAG)

        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_STALE,
            collector_type=CollectionTypeChoices.TYPE_INTERFACES,
            device=self.device,
            object_repr=f"IPAddress 10.0.10.1/24 on {li}",
            detected_values={},
            current_values={
                "ip_address": "10.0.10.1/24",
                "vrf": None,
                "assigned_object": str(li),
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        ip.refresh_from_db()
        self.assertIsNone(ip.assigned_object)


class ApplyInventoryItemTest(ApplierTestMixin, TestCase):
    """Tests for applying chassis InventoryItem entries."""

    def test_apply_new_inventory_item(self):
        """Applying a NEW InventoryItem entry should create the item."""
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="InventoryItem FPC 0",
            detected_values={
                "name": "FPC 0",
                "serial": "FPC_SN",
                "part_id": "750-12345",
                "description": "MPC 4e 3D",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        item = InventoryItem.objects.get(device=self.device, name="FPC 0")
        self.assertEqual(item.serial, "FPC_SN")
        self.assertEqual(item.part_id, "750-12345")
        self.assertTrue(item.discovered)
        self.assertTrue(item.tags.filter(name=AUTO_D_TAG).exists())

    def test_apply_changed_inventory_item(self):
        """Applying a CHANGED entry should update serial/part_id."""
        item = InventoryItem.objects.create(
            device=self.device,
            name="FPC 0",
            serial="OLD_SN",
            part_id="750-12345",
            description="MPC 4e 3D",
            discovered=True,
        )
        item.tags.add(AUTO_D_TAG)
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_CHANGED,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="InventoryItem FPC 0",
            detected_values={
                "name": "FPC 0",
                "serial": "NEW_SN",
                "part_id": "750-99999",
                "description": "MPC 4e 3D",
            },
            current_values={
                "serial": "OLD_SN",
                "part_id": "750-12345",
                "description": "MPC 4e 3D",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        item.refresh_from_db()
        self.assertEqual(item.serial, "NEW_SN")
        self.assertEqual(item.part_id, "750-99999")

    def test_apply_stale_inventory_item(self):
        """Applying a STALE entry should delete the discovered InventoryItem."""
        item = InventoryItem.objects.create(
            device=self.device,
            name="FPC 1",
            serial="GONE_SN",
            part_id="750-99999",
            description="Old card",
            discovered=True,
        )
        item.tags.add(AUTO_D_TAG)
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_STALE,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="InventoryItem FPC 1",
            detected_values={},
            current_values={
                "name": "FPC 1",
                "serial": "GONE_SN",
                "part_id": "750-99999",
                "description": "Old card",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        self.assertFalse(InventoryItem.objects.filter(device=self.device, name="FPC 1").exists())

    def test_apply_new_inventory_item_with_parent(self):
        """Applying a sub-module entry should set parent to existing InventoryItem."""
        fpc = InventoryItem.objects.create(
            device=self.device,
            name="FPC 0",
            serial="FPC_SN",
            part_id="750-12345",
            description="MPC 4e 3D",
            discovered=True,
        )
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="InventoryItem FPC 0/PIC 0",
            detected_values={
                "name": "FPC 0/PIC 0",
                "parent_name": "FPC 0",
                "serial": "PIC_SN",
                "part_id": "750-99999",
                "description": "4x10GE PIC",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        pic = InventoryItem.objects.get(device=self.device, name="FPC 0/PIC 0")
        self.assertEqual(pic.parent, fpc)


class ApplyModuleTest(ApplierTestMixin, TestCase):
    """Tests for applying Module entries."""

    def test_apply_new_module(self):
        """Applying a NEW Module entry should create a Module with adoption flags."""
        bay = ModuleBay.objects.create(device=self.device, name="FPC 0")
        mod_type = ModuleType.objects.create(
            manufacturer=self.manufacturer,
            model="MPC-MOD",
            part_number="750-12345",
        )
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="Module FPC 0",
            detected_values={
                "name": "FPC 0",
                "component_name": "FPC 0",
                "serial": "FPC0_SN",
                "part_id": "750-12345",
                "module_bay_id": bay.pk,
                "module_type_id": mod_type.pk,
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        mod = Module.objects.get(device=self.device, module_bay=bay)
        self.assertEqual(mod.serial, "FPC0_SN")
        self.assertEqual(mod.module_type, mod_type)
        self.assertTrue(mod.tags.filter(name=AUTO_D_TAG).exists())

    def test_apply_changed_module_serial(self):
        """Applying a CHANGED Module entry should update the serial."""
        bay = ModuleBay.objects.create(device=self.device, name="FPC 0")
        mod_type = ModuleType.objects.create(
            manufacturer=self.manufacturer,
            model="MPC-MOD",
            part_number="750-12345",
        )
        existing_mod = Module.objects.create(
            device=self.device,
            module_bay=bay,
            module_type=mod_type,
            serial="OLD_SN",
        )
        existing_mod.tags.add(AUTO_D_TAG)

        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_CHANGED,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="Module FPC 0",
            detected_values={
                "name": "FPC 0",
                "component_name": "FPC 0",
                "serial": "NEW_SN",
                "part_id": "750-12345",
                "module_bay_id": bay.pk,
                "module_type_id": mod_type.pk,
            },
            current_values={"serial": "OLD_SN"},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        existing_mod.refresh_from_db()
        self.assertEqual(existing_mod.serial, "NEW_SN")

    def test_apply_confirmed_module_marks_entry_applied(self):
        """Applying a CONFIRMED Module entry should keep the installed Module and mark the entry applied."""
        bay = ModuleBay.objects.create(device=self.device, name="FPC 0")
        mod_type = ModuleType.objects.create(
            manufacturer=self.manufacturer,
            model="MPC-MOD",
            part_number="750-12345",
        )
        installed_mod = Module.objects.create(
            device=self.device,
            module_bay=bay,
            module_type=mod_type,
            serial="SAME_SN",
        )
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_CONFIRMED,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="Module FPC 0",
            detected_values={
                "name": "FPC 0",
                "component_name": "FPC 0",
                "serial": "SAME_SN",
                "part_id": "750-12345",
                "module_bay_id": bay.pk,
                "module_type_id": mod_type.pk,
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        installed_mod.refresh_from_db()
        self.assertEqual(installed_mod.serial, "SAME_SN")
        self.assertEqual(Module.objects.filter(device=self.device, module_bay=bay).count(), 1)
        entry.refresh_from_db()
        self.assertEqual(entry.status, EntryStatusChoices.STATUS_APPLIED)
        self.assertEqual(entry.object_id, installed_mod.pk)

    def test_apply_confirmed_module_fails_when_bay_is_empty(self):
        """A CONFIRMED Module entry whose bay was emptied since detection should fail with the reason."""
        bay = ModuleBay.objects.create(device=self.device, name="FPC 0")
        mod_type = ModuleType.objects.create(
            manufacturer=self.manufacturer,
            model="MPC-GONE",
            part_number="750-12345",
        )
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_CONFIRMED,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="Module FPC 0",
            detected_values={
                "serial": "SAME_SN",
                "module_bay_id": bay.pk,
                "module_type_id": mod_type.pk,
            },
        )

        self.assertEqual(apply_entries(report, [entry.pk]), (0, 1))

        entry.refresh_from_db()
        self.assertEqual(entry.status, EntryStatusChoices.STATUS_FAILED)
        self.assertIn("No installed module in bay FPC 0", entry.error_message)

    def test_apply_stale_module(self):
        """Applying a STALE Module entry should delete the auto-discovered Module."""
        bay = ModuleBay.objects.create(device=self.device, name="FPC 1")
        mod_type = ModuleType.objects.create(
            manufacturer=self.manufacturer,
            model="MPC-MOD",
            part_number="750-99999",
        )
        stale_mod = Module.objects.create(
            device=self.device,
            module_bay=bay,
            module_type=mod_type,
            serial="GONE_SN",
        )
        stale_mod.tags.add(AUTO_D_TAG)

        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_STALE,
            collector_type=CollectionTypeChoices.TYPE_INVENTORY,
            device=self.device,
            object_repr="Module FPC 1",
            detected_values={},
            current_values={
                "module_bay_id": bay.pk,
                "module_type_id": mod_type.pk,
                "serial": "GONE_SN",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        self.assertFalse(Module.objects.filter(device=self.device, module_bay=bay).exists())


@unittest.skipUnless(HAS_NETBOX_ROUTING, "netbox-routing not installed")
class ApplyBGPRouterEntryTest(ApplierTestMixin, TestCase):
    """Tests for applying BGPRouter entries."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from ipam.models import RIR

        RIR.objects.get_or_create(name="IANA", defaults={"slug": "iana", "is_private": True})

    def test_apply_bgp_router_creates_router(self):
        """Applying a BGPRouter entry should create a BGPRouter with the correct ASN."""
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_BGP,
            device=self.device,
            object_repr=f"BGPRouter {self.device}",
            detected_values={"local_as": 65000},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        from django.contrib.contenttypes.models import ContentType
        from ipam.models import ASN

        device_ct = ContentType.objects.get_for_model(self.device)
        asn = ASN.objects.get(asn=65000)
        router = BGPRouter.objects.get(
            assigned_object_type=device_ct,
            assigned_object_id=self.device.pk,
            asn=asn,
        )
        self.assertTrue(router.tags.filter(name=AUTO_D_TAG).exists())

        entry.refresh_from_db()
        self.assertEqual(entry.status, EntryStatusChoices.STATUS_APPLIED)
        self.assertEqual(entry.object_id, router.pk)

    def test_apply_bgp_router_missing_local_as_fails(self):
        """BGPRouter entry without local_as should fail."""
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_BGP,
            device=self.device,
            object_repr=f"BGPRouter {self.device}",
            detected_values={},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 0)
        self.assertEqual(failed, 1)

        entry.refresh_from_db()
        self.assertEqual(entry.status, EntryStatusChoices.STATUS_FAILED)


@unittest.skipUnless(HAS_NETBOX_ROUTING, "netbox-routing not installed")
class ApplyBGPScopeEntryTest(ApplierTestMixin, TestCase):
    """Tests for applying BGPScope entries."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from ipam.models import RIR

        RIR.objects.get_or_create(name="IANA", defaults={"slug": "iana", "is_private": True})

    def test_apply_bgp_scope_global(self):
        """Applying a BGPScope entry with no VRF creates a global scope."""
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_BGP,
            device=self.device,
            object_repr=f"BGPScope {self.device} global",
            detected_values={"local_as": 65000, "vrf": None},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        scope = BGPScope.objects.get(router__assigned_object_id=self.device.pk, vrf=None)
        self.assertTrue(scope.tags.filter(name=AUTO_D_TAG).exists())

        entry.refresh_from_db()
        self.assertEqual(entry.object_id, scope.pk)

    def test_apply_bgp_scope_with_vrf(self):
        """Applying a BGPScope entry with a VRF creates a VRF-scoped scope."""
        vrf = VRF.objects.create(name="BGP_VRF")
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_BGP,
            device=self.device,
            object_repr=f"BGPScope {self.device} BGP_VRF",
            detected_values={"local_as": 65000, "vrf": "BGP_VRF"},
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        scope = BGPScope.objects.get(router__assigned_object_id=self.device.pk, vrf=vrf)
        self.assertTrue(scope.tags.filter(name=AUTO_D_TAG).exists())


@unittest.skipUnless(HAS_NETBOX_ROUTING, "netbox-routing not installed")
class ApplyBGPPeerRoutingEntryTest(ApplierTestMixin, TestCase):
    """Tests for applying BGPPeer (netbox-routing) entries."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from ipam.models import RIR

        RIR.objects.get_or_create(name="IANA", defaults={"slug": "iana", "is_private": True})

    def test_apply_bgp_peer_creates_full_chain(self):
        """Applying a BGPPeer entry should create Router, Scope, IP, and Peer."""
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_BGP,
            device=self.device,
            object_repr="BGPPeer 10.0.0.1 AS65001",
            detected_values={
                "remote_address": "10.0.0.1",
                "remote_as": 65001,
                "local_as": 65000,
                "vrf": None,
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        # Verify full chain
        from ipam.models import ASN

        ASN.objects.get(asn=65000)
        ASN.objects.get(asn=65001)

        router = BGPRouter.objects.get(assigned_object_id=self.device.pk)
        scope = BGPScope.objects.get(router=router, vrf=None)
        nb_ip = IPAddress.objects.get(address="10.0.0.1/32")
        peer = BGPPeer.objects.get(scope=scope, peer=nb_ip)
        self.assertTrue(peer.tags.filter(name=AUTO_D_TAG).exists())

        entry.refresh_from_db()
        self.assertEqual(entry.object_id, peer.pk)

    def test_apply_bgp_peer_with_vrf(self):
        """Applying a BGPPeer entry with VRF should scope everything correctly."""
        vrf = VRF.objects.create(name="PEER_VRF")
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_BGP,
            device=self.device,
            object_repr="BGPPeer 10.0.0.2 AS65002",
            detected_values={
                "remote_address": "10.0.0.2",
                "remote_as": 65002,
                "local_as": 65000,
                "vrf": "PEER_VRF",
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        scope = BGPScope.objects.get(router__assigned_object_id=self.device.pk, vrf=vrf)
        nb_ip = IPAddress.objects.get(address="10.0.0.2/32", vrf=vrf)
        peer = BGPPeer.objects.get(scope=scope, peer=nb_ip)
        self.assertTrue(peer.tags.filter(name=AUTO_D_TAG).exists())

    def test_apply_bgp_peer_ipv6(self):
        """Applying a BGPPeer entry with IPv6 should use /128 prefix length."""
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_BGP,
            device=self.device,
            object_repr="BGPPeer 2001:db8::1 AS65003",
            detected_values={
                "remote_address": "2001:db8::1",
                "remote_as": 65003,
                "local_as": 65000,
                "vrf": None,
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        nb_ip = IPAddress.objects.get(address="2001:db8::1/128")
        peer = BGPPeer.objects.get(peer=nb_ip)
        self.assertIsNotNone(peer)

    def test_apply_bgp_peer_no_remote_as(self):
        """Applying a BGPPeer entry with no remote_as should still succeed."""
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_BGP,
            device=self.device,
            object_repr="BGPPeer 10.0.0.5 (no remote AS)",
            detected_values={
                "remote_address": "10.0.0.5",
                "remote_as": None,
                "local_as": 65000,
                "vrf": None,
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        nb_ip = IPAddress.objects.get(address="10.0.0.5/32")
        peer = BGPPeer.objects.get(peer=nb_ip)
        self.assertIsNone(peer.remote_as)


class ApplyBGPDispatchTest(ApplierTestMixin, TestCase):
    """Tests for BGP entry dispatch logic (no netbox-routing dependency)."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from ipam.models import RIR

        RIR.objects.get_or_create(name="IANA", defaults={"slug": "iana", "is_private": True})

    def test_regular_bgp_peer_entry_not_dispatched_to_routing(self):
        """An entry with 'BGP peer' (lowercase) should use the regular IP handler."""
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_BGP,
            device=self.device,
            object_repr="BGP peer 10.0.0.3 AS65004",
            detected_values={
                "remote_address": "10.0.0.3",
                "remote_as": 65004,
            },
        )

        applied, failed = apply_entries(report, [entry.pk])
        self.assertEqual(applied, 1)
        self.assertEqual(failed, 0)

        # Should create an IP (regular BGP handler)
        nb_ip = IPAddress.objects.get(address="10.0.0.3/32")
        self.assertIsNotNone(nb_ip)

    def test_bgp_router_entry_dispatches_correctly(self):
        """Entry with 'BGPRouter' prefix should dispatch to routing handler, not IP logic."""
        report = FactsReport.objects.create(collection_plan=self.plan)
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_BGP,
            device=self.device,
            object_repr=f"BGPRouter {self.device}",
            detected_values={"local_as": 65000},
        )

        applied, failed = apply_entries(report, [entry.pk])
        # Either applied (if netbox_routing works) or failed (import error) — not silently skipped
        self.assertEqual(applied + failed, 1)
        # Importantly, no IPAddress should have been created by the regular BGP handler
        self.assertFalse(IPAddress.objects.filter(address__startswith="65000").exists())
