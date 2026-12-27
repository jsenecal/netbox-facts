"""Regression tests for the routing objects a BGP collection proposes."""

import unittest
from unittest.mock import MagicMock, patch

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from ipam.models import ASN, RIR
from ipam.models.ip import IPAddress
from ipam.models.vrfs import VRF

from netbox_facts.choices import CollectionTypeChoices, EntryActionChoices, EntryKindChoices
from netbox_facts.constants import AUTO_D_TAG_SLUG
from netbox_facts.helpers.applier import (
    apply_entries,
    get_or_create_bgp_peer,
    get_or_create_bgp_router,
    get_or_create_bgp_scope,
)
from netbox_facts.models import FactsReport, FactsReportEntry
from netbox_facts.tests.test_neighbor_ip_regressions import NeighborIPTestMixin

NETBOX_ROUTING_ENABLED = apps.is_installed("netbox_routing")

if NETBOX_ROUTING_ENABLED:
    from netbox_routing.models import BGPPeer, BGPRouter, BGPScope


def _peer(address, local_as, up=True):
    return {"up": up, "local_as": local_as, "remote_address": address}


class BGPRoutingTestMixin(NeighborIPTestMixin):
    def setUp(self):
        self.device = self._create_device("bgp-routing-dev")
        RIR.objects.create(name="Routing RIR", slug="routing-rir")

    def _run_bgp(self, neighbors, **kwargs):
        driver = MagicMock()
        driver.get_bgp_neighbors_detail.return_value = neighbors
        return self._run(CollectionTypeChoices.TYPE_BGP, driver, **kwargs)

    def _create_router(self, as_number, **kwargs):
        return BGPRouter.objects.create(
            assigned_object_type=ContentType.objects.get_for_model(self.device),
            assigned_object_id=self.device.pk,
            asn=ASN.objects.create(asn=as_number, rir=RIR.objects.get()),
            **kwargs,
        )

    @staticmethod
    def _warnings(collector):
        return " ".join(call.args[0] for call in collector._log_warning.call_args_list)


class BGPLocalASRegressionTest(BGPRoutingTestMixin, TestCase):
    """The device AS is a valid AS most of its peers agree on (issue #99)."""

    def _local_as(self, neighbors):
        collector = self._run_bgp(neighbors)
        return collector, collector._bgp_routing_data["local_as"]

    def test_zero_and_a_minority_override_are_outvoted(self):
        """Neither a driver's 0 nor one peer's local-as override wins by coming first (issue #99)."""
        VRF.objects.create(name="CUST")
        _, local_as = self._local_as(
            {
                "CUST": {65100: [_peer(f"10.99.1.{n}", 64999) for n in range(1, 5)]},
                "global": {
                    65001: [_peer("10.99.0.1", 0), _peer("10.99.0.2", 0), _peer("10.99.0.3", 0)],
                    65002: [_peer("10.99.0.4", 65010)],
                    65003: [_peer("10.99.0.5", 65000), _peer("10.99.0.6", 65000)],
                },
            }
        )
        self.assertEqual(local_as, 65000)

    def test_vrf_peers_decide_only_without_a_global_answer(self):
        """A device with only VRF peers still gets its AS from them (issue #99)."""
        VRF.objects.create(name="CUST")
        _, local_as = self._local_as(
            {"global": {65001: [_peer("10.99.0.1", 0)]}, "CUST": {65100: [_peer("10.99.1.1", 65000)]}}
        )
        self.assertEqual(local_as, 65000)

    def test_a_tie_is_not_guessed(self):
        """Peers split evenly between two ASes leave the device AS unknown (issue #99)."""
        collector, local_as = self._local_as(
            {"global": {65001: [_peer("10.99.0.1", 65010)], 65002: [_peer("10.99.0.2", 65000)]}}
        )
        self.assertIsNone(local_as)
        self.assertIn("65000, 65010", self._warnings(collector))

    def test_invalid_remote_as_is_never_written(self):
        """A peer in AS 0 keeps its address but gets no ASN, on both apply paths (issue #99)."""
        for detect_only in (True, False):
            with self.subTest(detect_only=detect_only):
                collector = self._run_bgp({"global": {0: [_peer("10.99.0.1", 65000)]}}, detect_only=detect_only)
                if detect_only:
                    self.assertEqual(self._apply_all(collector._report)[1], 0)
                self.assertTrue(IPAddress.objects.filter(address="10.99.0.1/32").exists())
                self.assertFalse(ASN.objects.filter(asn=0).exists())

    @unittest.skipUnless(NETBOX_ROUTING_ENABLED, "netbox-routing plugin not enabled")
    def test_pending_router_entry_with_as_zero_fails(self):
        """An entry recorded before AS 0 was rejected cannot write it (issue #99)."""
        report = FactsReport.objects.create(collection_plan=self._create_plan(CollectionTypeChoices.TYPE_BGP))
        entry = FactsReportEntry.objects.create(
            report=report,
            action=EntryActionChoices.ACTION_NEW,
            collector_type=CollectionTypeChoices.TYPE_BGP,
            entry_kind=EntryKindChoices.KIND_BGP_ROUTER,
            device=self.device,
            detected_values={"local_as": 0},
        )

        self.assertEqual(self._apply_all(report), (0, 1))
        entry.refresh_from_db()
        self.assertIn("Invalid AS number", entry.error_message)
        self.assertFalse(ASN.objects.exists())

    @unittest.skipUnless(NETBOX_ROUTING_ENABLED, "netbox-routing plugin not enabled")
    def test_unnamed_router_in_another_as_is_reported_not_duplicated(self):
        """A router left under a wrong AS must not abort the run that finds the right one (issue #99)."""
        wrong = self._create_router(64999)

        collector = self._run_bgp({"global": {65001: [_peer("10.99.0.1", 65000)]}}, detect_only=False)

        self.assertEqual(BGPRouter.objects.get(), wrong)
        self.assertIn("already has an unnamed BGPRouter", self._warnings(collector))
        self.assertTrue(IPAddress.objects.filter(address="10.99.0.1/32").exists())


@unittest.skipUnless(NETBOX_ROUTING_ENABLED, "netbox-routing plugin not enabled")
class BGPRoutingEntriesRegressionTest(BGPRoutingTestMixin, TestCase):
    """Router, scope and peer entries describe what the run did or would do."""

    ROUTING_KINDS = [
        EntryKindChoices.KIND_BGP_ROUTER,
        EntryKindChoices.KIND_BGP_SCOPE,
        EntryKindChoices.KIND_BGP_PEER,
    ]

    def _run_one_peer(self, **kwargs):
        return self._run_bgp({"global": {65001: [_peer("10.96.0.1", 65000)]}}, **kwargs)._report

    def _routing_entries(self, report):
        return list(report.entries.filter(entry_kind__in=self.ROUTING_KINDS))

    def test_direct_apply_marks_routing_entries_applied(self):
        """Objects written by the run leave no pending entry behind (issue #96)."""
        report = self._run_one_peer(detect_only=False)

        self.assertFalse(report.entries.pending().exists())
        self.assertEqual(
            [entry.object for entry in self._routing_entries(report)],
            [BGPRouter.objects.get(), BGPScope.objects.get(), BGPPeer.objects.get()],
        )

    def test_detect_only_records_the_whole_chain_and_applies_in_order(self):
        """Scopes and peers are proposed before anything exists, then applied (issue #97)."""
        vrf = VRF.objects.create(name="CUST")
        neighbors = {
            "global": {65001: [_peer("10.97.0.1", 65000)]},
            "CUST": {65002: [_peer("10.97.1.1", 65000)]},
        }

        report = self._run_bgp(neighbors)._report

        entries = self._routing_entries(report)
        self.assertEqual(
            [entry.entry_kind for entry in entries],
            [
                EntryKindChoices.KIND_BGP_ROUTER,
                EntryKindChoices.KIND_BGP_SCOPE,
                EntryKindChoices.KIND_BGP_PEER,
                EntryKindChoices.KIND_BGP_SCOPE,
                EntryKindChoices.KIND_BGP_PEER,
            ],
        )
        self.assertEqual({entry.action for entry in entries}, {EntryActionChoices.ACTION_NEW})
        self.assertFalse(BGPRouter.objects.exists() or IPAddress.objects.exists() or ASN.objects.exists())

        self.assertEqual(self._apply_all(report), (7, 0))
        self.assertEqual(
            set(BGPPeer.objects.values_list("scope__router__asn__asn", "scope__vrf", "remote_as__asn")),
            {(65000, None, 65001), (65000, vrf.pk, 65002)},
        )
        self.assertEqual(IPAddress.objects.count(), 2)

    def test_detect_only_confirms_the_part_of_the_chain_that_exists(self):
        """Each level is judged by itself, not dropped with a missing one (issue #97)."""
        new, confirmed = EntryActionChoices.ACTION_NEW, EntryActionChoices.ACTION_CONFIRMED

        router = self._create_router(65000)
        self.assertEqual([e.action for e in self._routing_entries(self._run_one_peer())], [confirmed, new, new])

        scope = BGPScope.objects.create(router=router)
        self.assertEqual([e.action for e in self._routing_entries(self._run_one_peer())], [confirmed, confirmed, new])

        peer = BGPPeer.objects.create(scope=scope, peer=IPAddress.objects.create(address="10.96.0.1/30"))
        entries = self._routing_entries(self._run_one_peer())
        self.assertEqual([e.action for e in entries], [confirmed] * 3)
        self.assertEqual([e.object for e in entries], [router, scope, peer])

    def test_applying_only_the_peer_tags_the_scope_it_needs(self):
        """A scope created on behalf of its peer is marked as discovered too (issue #97)."""
        report = self._run_one_peer()

        peer_entry = report.entries.get(entry_kind=EntryKindChoices.KIND_BGP_PEER)
        self.assertEqual(apply_entries(report, [peer_entry.pk]), (1, 0))

        self.assertTrue(BGPScope.objects.get().tags.filter(slug=AUTO_D_TAG_SLUG).exists())

    def test_named_peer_beside_the_discovered_one_does_not_raise(self):
        """Two peers for one address, as netbox-routing before 1.0 allows, end no run (issue #102)."""
        # Newer releases are unique on (scope, peer); lift that so the rows
        # an older one accepts can be created here too.
        with connection.schema_editor() as editor:
            for constraint in BGPPeer._meta.constraints:
                if tuple(constraint.fields) == ("scope", "peer"):
                    editor.remove_constraint(BGPPeer, constraint)
        scope = BGPScope.objects.create(router=self._create_router(65000))
        address = IPAddress.objects.create(address="10.96.0.1/32")
        BGPPeer.objects.create(scope=scope, peer=address, name="transit")
        discovered = BGPPeer.objects.create(scope=scope, peer=address)

        for detect_only in (True, False):
            with self.subTest(detect_only=detect_only):
                report = self._run_one_peer(detect_only=detect_only)
                if detect_only:
                    self.assertEqual(self._apply_all(report)[1], 0)
                entry = report.entries.get(entry_kind=EntryKindChoices.KIND_BGP_PEER)
                self.assertEqual(entry.object, discovered)
                self.assertEqual(BGPPeer.objects.count(), 2)


@unittest.skipUnless(NETBOX_ROUTING_ENABLED, "netbox-routing plugin not enabled")
class BGPObjectAtomicityTest(BGPRoutingTestMixin, TestCase):
    """An object that cannot be tagged would pass for one an operator made."""

    def test_an_untaggable_object_is_not_left_behind(self):
        nb_ip = IPAddress.objects.create(address="10.99.0.1/32")
        other = self._create_device("bgp-untaggable-dev")
        router = self._create_router(65000)
        scope = BGPScope.objects.create(router=router, vrf=None)
        vrf = VRF.objects.create(name="CUST")

        with patch("netbox_facts.helpers.applier.get_discovery_tag", side_effect=RuntimeError):
            for create in (
                lambda: get_or_create_bgp_router(other, 65000),
                lambda: get_or_create_bgp_scope(router, vrf),
                lambda: get_or_create_bgp_peer(scope, nb_ip, router.asn),
            ):
                with self.assertRaises(RuntimeError):
                    create()

        self.assertEqual(list(BGPRouter.objects.all()), [router])
        self.assertEqual(list(BGPScope.objects.all()), [scope])
        self.assertFalse(BGPPeer.objects.exists())
