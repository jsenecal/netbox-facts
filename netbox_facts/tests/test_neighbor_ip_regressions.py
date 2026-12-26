"""Regression tests for matching BGP and OSPF neighbor addresses to IPAM."""

from unittest.mock import MagicMock

from dcim.models.device_components import Interface
from django.test import TestCase
from ipam.models.ip import IPAddress
from ipam.models.vrfs import VRF

from netbox_facts.choices import CollectionTypeChoices, EntryActionChoices, EntryStatusChoices
from netbox_facts.helpers.applier import apply_entries
from netbox_facts.models import CollectionPlan, FactsReport
from netbox_facts.tests.test_helpers import CollectorTestMixin


class NeighborIPTestMixin(CollectorTestMixin):
    """Run one BGP or OSPF collection against a reported collector."""

    def _run(self, collector_type, driver, detect_only=True):
        plan = self._create_plan(
            collector_type=collector_type,
            name=f"{self._testMethodName[:60]}-{CollectionPlan.objects.count()}",
            detect_only=detect_only,
        )
        collector = self._make_collector(plan)
        collector._current_device = self.device
        collector._report = FactsReport.objects.create(collection_plan=plan)
        collector._log_warning = MagicMock()
        getattr(collector, collector_type)(driver)
        return collector

    def _apply_all(self, report):
        return apply_entries(report, list(report.entries.values_list("pk", flat=True)))


class BGPNeighborIPRegressionTest(NeighborIPTestMixin, TestCase):
    """A BGP peer is matched by host, whatever mask IPAM documents (issue #98)."""

    def setUp(self):
        self.device = self._create_device("bgp-host-dev")

    def _run_bgp(self, vrf_name="global", address="10.98.0.1", **kwargs):
        driver = MagicMock()
        driver.get_bgp_neighbors_detail.return_value = {
            vrf_name: {65001: [{"up": True, "remote_as": 65001, "remote_address": address}]}
        }
        return self._run(CollectionTypeChoices.TYPE_BGP, driver, **kwargs)

    def test_peer_documented_with_interface_mask_is_reused(self):
        """Direct apply reuses the /30 instead of adding a /32 (issue #98)."""
        documented = IPAddress.objects.create(address="10.98.0.1/30")

        collector = self._run_bgp(detect_only=False)

        self.assertEqual(IPAddress.objects.get(), documented)
        entry = collector._report.entries.get()
        self.assertEqual(entry.action, EntryActionChoices.ACTION_CONFIRMED)
        self.assertEqual(entry.object, documented)

    def test_deferred_apply_reuses_interface_mask_in_vrf(self):
        """Applying a detected peer reuses its VRF's row, not another table's (issue #98)."""
        vrf = VRF.objects.create(name="CUST")
        IPAddress.objects.create(address="2001:db8::1/64")
        documented = IPAddress.objects.create(address="2001:db8::1/127", vrf=vrf)

        # The device may spell the address differently from IPAM.
        report = self._run_bgp(vrf_name="CUST", address="2001:DB8:0::1")._report

        self.assertEqual(report.entries.get().object, documented)
        self.assertEqual(self._apply_all(report), (1, 0))
        self.assertEqual(IPAddress.objects.count(), 2)
        self.assertEqual(report.entries.get().object, documented)

    def test_host_mask_wins_when_a_duplicate_already_exists(self):
        """A /32 left next to the /30 by an earlier run stays the match (issue #98)."""
        IPAddress.objects.create(address="10.98.0.1/30")
        host_row = IPAddress.objects.create(address="10.98.0.1/32")

        report = self._run_bgp(detect_only=False)._report

        self.assertEqual(report.entries.get().object, host_row)
        self.assertEqual(IPAddress.objects.count(), 2)

    def test_ambiguous_host_is_left_for_manual_cleanup(self):
        """Several rows for one host are neither picked from nor added to (issue #98)."""
        IPAddress.objects.create(address="10.98.0.1/30")
        IPAddress.objects.create(address="10.98.0.1/24")

        collector = self._run_bgp()

        entry = collector._report.entries.get()
        self.assertEqual(entry.action, EntryActionChoices.ACTION_CONFIRMED)
        self.assertIsNone(entry.object)
        self.assertIn("Duplicate IP", collector._log_warning.call_args_list[0].args[0])
        self.assertEqual(self._apply_all(collector._report), (0, 1))
        entry.refresh_from_db()
        self.assertEqual(entry.status, EntryStatusChoices.STATUS_FAILED)
        self.assertIn("manual cleanup", entry.error_message)
        self.assertEqual(IPAddress.objects.count(), 2)


class OSPFNeighborIPRegressionTest(NeighborIPTestMixin, TestCase):
    """OSPF neighbors match by host in the global table (issues #105, #106)."""

    def setUp(self):
        self.device = self._create_device("ospf-host-dev")

    def _run_ospf(self, **kwargs):
        driver = MagicMock()
        driver.cli.return_value = {
            "show ospf neighbor": "10.106.0.2       ge-0/0/0.0             Full      10.255.0.2       128    35\n"
        }
        return self._run(CollectionTypeChoices.TYPE_OSPF, driver, **kwargs)._report

    def test_neighbor_documented_only_in_a_vrf_is_new(self):
        """An address held only by a VRF is not the global neighbor (issue #105)."""
        in_vrf = IPAddress.objects.create(address="10.106.0.2/32", vrf=VRF.objects.create(name="CUST"))

        report = self._run_ospf()

        entry = report.entries.get()
        self.assertEqual(entry.action, EntryActionChoices.ACTION_NEW)
        self.assertIsNone(entry.object)
        self.assertEqual(self._apply_all(report), (1, 0))
        self.assertIsNone(IPAddress.objects.exclude(pk=in_vrf.pk).get().vrf)

    def test_neighbor_documented_with_interface_mask_is_reused(self):
        """The peer router's /30 is confirmed and nothing is created (issue #106)."""
        documented = IPAddress.objects.create(address="10.106.0.2/30")

        for detect_only in (True, False):
            with self.subTest(detect_only=detect_only):
                report = self._run_ospf(detect_only=detect_only)
                self.assertEqual(report.entries.get().action, EntryActionChoices.ACTION_CONFIRMED)
                if detect_only:
                    self.assertEqual(self._apply_all(report), (1, 0))
                self.assertEqual(IPAddress.objects.get(), documented)

    def test_new_neighbor_takes_the_connected_prefix_length(self):
        """Both apply paths create the neighbor with the local interface's mask (issue #106)."""
        interface = Interface.objects.create(device=self.device, name="ge-0/0/0.0", type="virtual")
        IPAddress.objects.create(address="10.106.9.1/24", assigned_object=interface)
        IPAddress.objects.create(address="10.106.0.1/30", assigned_object=interface)

        for detect_only in (True, False):
            with self.subTest(detect_only=detect_only):
                IPAddress.objects.filter(interface__isnull=True).delete()
                report = self._run_ospf(detect_only=detect_only)
                if detect_only:
                    self.assertEqual(self._apply_all(report), (1, 0))
                neighbor = IPAddress.objects.get(interface__isnull=True)
                self.assertEqual(str(neighbor.address), "10.106.0.2/30")
