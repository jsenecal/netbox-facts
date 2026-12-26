"""#113: a fact written during collection lands whole or not at all.

A run that applies as it collects makes several writes per fact and marks
the entry last. These tests break one of the later writes and check that the
earlier ones do not outlive it.
"""

import ipaddress
from unittest.mock import patch

from dcim.models.device_components import Interface, ModuleBay
from dcim.models.modules import Module, ModuleType
from django.test import TestCase
from ipam.models.ip import IPAddress, Prefix

from netbox_facts.helpers.collector import NapalmCollector
from netbox_facts.helpers.netbox import get_or_create_ip, get_or_create_mac, update_or_replace_module
from netbox_facts.models import FactsReport, MACAddress
from netbox_facts.tests.test_helpers import CollectorTestMixin


class WriteRefused(Exception):
    """Stands in for whatever breaks a write partway through a fact."""


class SharedWriteHelperAtomicityTest(CollectorTestMixin, TestCase):
    """The helpers every collector writes through undo their own first half."""

    def test_an_object_that_cannot_be_tagged_is_not_left_behind(self):
        """Untagged, it would pass for one an operator created by hand."""
        with patch("netbox_facts.helpers.netbox.get_discovery_tag", side_effect=WriteRefused):
            with self.assertRaises(WriteRefused):
                get_or_create_mac("AA:BB:CC:00:11:22")
            with self.assertRaises(WriteRefused):
                get_or_create_ip("192.0.2.1/32")

        self.assertFalse(MACAddress.objects.filter(mac_address="AA:BB:CC:00:11:22").exists())
        self.assertFalse(IPAddress.objects.filter(address="192.0.2.1/32").exists())

    def test_a_failed_module_replacement_keeps_the_old_module(self):
        """Replacing deletes first, so a failure after that must bring it back."""
        device = self._create_device("atomic-replace-dev")
        bay = ModuleBay.objects.create(device=device, name="FPC 0")
        old_type, new_type = (
            ModuleType.objects.create(manufacturer=self.manufacturer, model=model) for model in ("OLD", "NEW")
        )
        installed = Module.objects.create(device=device, module_bay=bay, module_type=old_type, serial="OLD_SN")

        with (
            patch("netbox_facts.helpers.netbox.create_module", side_effect=WriteRefused),
            self.assertRaises(WriteRefused),
        ):
            update_or_replace_module(device, bay, installed, new_type, "NEW_SN")

        self.assertEqual(Module.objects.get(module_bay=bay).serial, "OLD_SN")


class CollectedFactAtomicityTest(CollectorTestMixin, TestCase):
    """A fact whose entry cannot be marked applied leaves no writes behind."""

    def _collector_for(self, device):
        plan = self._create_plan(name=f"Plan-{device.name}", detect_only=False)
        collector = self._make_collector(plan)
        collector._current_device = device
        collector._report = FactsReport.objects.create(collection_plan=plan)
        return collector

    def test_ip_address(self):
        device = self._create_device("atomic-ip-dev")
        iface = Interface.objects.create(device=device, name="xe-0/0/0", type="other")
        collector = self._collector_for(device)

        with (
            patch.object(NapalmCollector, "_mark_entry_applied", side_effect=WriteRefused),
            self.assertRaises(WriteRefused),
        ):
            collector._record_ip_entry(
                device, iface, "198.51.100.1/24", ipaddress.ip_network("198.51.100.0/24"), netbox_vrf=None
            )

        self.assertFalse(IPAddress.objects.filter(address="198.51.100.1/24").exists())
        self.assertFalse(Prefix.objects.filter(prefix="198.51.100.0/24").exists())
        self.assertFalse(collector._report.entries.exists())

    def test_module(self):
        device = self._create_device("atomic-module-dev")
        ModuleBay.objects.create(device=device, name="FPC 0")
        ModuleType.objects.create(manufacturer=self.manufacturer, model="MPC", part_number="750-1")
        collector = self._collector_for(device)

        with (
            patch.object(NapalmCollector, "_mark_entry_applied", side_effect=WriteRefused),
            self.assertRaises(WriteRefused),
        ):
            collector._collect_chassis_module(
                device, self.manufacturer, "FPC 0", "FPC 0", None, "SN", "750-1", "", {}, set()
            )

        self.assertFalse(Module.objects.filter(device=device).exists())
        self.assertFalse(collector._report.entries.exists())
