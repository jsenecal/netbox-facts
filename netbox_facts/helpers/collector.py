"""Runner class for collection jobs."""

from __future__ import annotations

import ipaddress
import logging
import re
from collections import Counter
from collections.abc import Generator
from datetime import timedelta
from functools import cached_property
from itertools import groupby
from time import monotonic
from types import GeneratorType
from typing import TYPE_CHECKING, Any

import django.core.exceptions
import django.db
from dcim.models.device_components import Interface, InventoryItem, ModuleBay
from dcim.models.devices import Device
from dcim.models.modules import Module, ModuleType
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import CharField, Func
from django.utils import timezone
from extras.choices import JournalEntryKindChoices
from extras.models.models import JournalEntry
from ipam.models.ip import IPAddress, Prefix
from ipam.models.vrfs import VRF
from napalm.base import NetworkDriver
from napalm.base.exceptions import (
    CommandErrorException,
    CommandTimeoutException,
    ConnectAuthError,
    ConnectionException,
    ModuleImportError,
    NapalmException,
)
from netaddr import EUI, AddrFormatError
from netbox.plugins.utils import get_plugin_config
from rq.timeouts import BaseTimeoutException

from netbox_facts.choices import (
    CollectionTypeChoices,
    DeviceOutcomeChoices,
    EntryActionChoices,
    EntryKindChoices,
    EntryStatusChoices,
    ReportStatusChoices,
    collector_supported_drivers,
    driver_supports_collector,
    entry_kind_token,
    normalize_driver_name,
)
from netbox_facts.constants import AUTO_D_TAG_SLUG
from netbox_facts.events import enqueue_report_ready
from netbox_facts.exceptions import CollectionError
from netbox_facts.helpers.applier import update_report_status
from netbox_facts.helpers.change_hash import compute_change_hash
from netbox_facts.helpers.current_state import mac_sighting_values, mac_sightings
from netbox_facts.helpers.interface_ips import assign_interface_ip, assignment_label, plan_interface_ip
from netbox_facts.helpers.napalm import (
    get_network_instances_by_interface,
    parse_network_instances,
    resolve_napalm_credentials,
    strip_napalm_credentials,
)
from netbox_facts.helpers.netbox import (
    INTERFACE_ATTRIBUTES,
    claim_device_interface,
    connected_prefix_length,
    create_inventory_item,
    create_module,
    duplicate_object_warning,
    find_host_ip,
    get_absolute_url_markdown,
    get_connection_ips,
    get_discovery_tag,
    get_or_create_host_ip,
    get_or_create_interface,
    get_or_create_ip,
    get_or_create_mac,
    has_unowned_descendants,
    owned_inventory_items,
    resolve_device_by_name,
    resolve_napalm_interfaces_ip_addresses,
    resolve_napalm_network_instances,
    resolve_vrf,
    unlink_stale_neighbor_ip,
    update_or_replace_module,
)
from netbox_facts.helpers.orphans import (
    forget_absences,
    forget_sighted,
    mark_orphaned,
    record_absence,
    release_orphan_candidates,
)
from netbox_facts.models.mac import MACAddress
from netbox_facts.models.outcomes import (
    OUTCOME_MESSAGE_LENGTH,
    FactsReportDeviceOutcome,
)
from netbox_facts.napalm.junos import EnhancedJunOSDriver

if TYPE_CHECKING:
    from netbox_facts.models.collection_plan import CollectionPlan
    from netbox_facts.models.facts_report import FactsReport, FactsReportEntry


try:
    import netbox_routing  # noqa: F401

    HAS_NETBOX_ROUTING = True
except ImportError:
    HAS_NETBOX_ROUTING = False

logger = logging.getLogger("netbox_facts")

#: How much of a failure a finalized report keeps. The field itself is
#: unbounded text; the cap is here so that a traceback-sized exception string
#: cannot become the report.
REPORT_ERROR_LENGTH = 2000


class DeviceSkipReasons:
    """Why a run passed over a device, and how the run summary names it.

    A skipped device costs the run nothing but a log line, so the tally is
    what tells a reviewer that a plan quietly collected from half its
    scope. LABELS is ordered as the summary lists the reasons: first what
    could not be resolved before dialing, then what the device itself did
    not answer. OUTCOMES names the durable form each reason is recorded in
    on the report, so the line a run logs and the row it stores cannot come
    to classify the same event differently.
    """

    NO_DRIVER = "no_driver"
    UNKNOWN_DRIVER = "unknown_driver"
    INCOMPATIBLE_DRIVER = "incompatible_driver"
    NO_IP = "no_ip"
    UNREACHABLE = "unreachable"
    AUTH_FAILED = "auth_failed"
    ERROR = "error"

    LABELS = {
        NO_DRIVER: "no NAPALM driver from platform",
        UNKNOWN_DRIVER: "NAPALM driver not installed",
        INCOMPATIBLE_DRIVER: "driver unsupported by this collector",
        NO_IP: "no usable IP address",
        UNREACHABLE: "unreachable",
        AUTH_FAILED: "authentication failed",
        ERROR: "unexpected error",
    }

    OUTCOMES = {
        NO_DRIVER: DeviceOutcomeChoices.OUTCOME_SKIPPED_NO_DRIVER,
        UNKNOWN_DRIVER: DeviceOutcomeChoices.OUTCOME_DRIVER_ERROR,
        INCOMPATIBLE_DRIVER: DeviceOutcomeChoices.OUTCOME_SKIPPED_INCOMPATIBLE,
        NO_IP: DeviceOutcomeChoices.OUTCOME_SKIPPED_NO_IP,
        UNREACHABLE: DeviceOutcomeChoices.OUTCOME_UNREACHABLE,
        AUTH_FAILED: DeviceOutcomeChoices.OUTCOME_AUTH_FAILED,
        ERROR: DeviceOutcomeChoices.OUTCOME_ERROR,
    }


class NapalmCollector:
    """Class to run collection jobs."""

    # TODO Implement live status updates
    # https://github.com/netbox-community/netbox/compare/develop...JCWasmx86:netbox:progress_in_scripts

    #: How many changes this run did not record because a reviewer had
    #: already skipped them. Declared on the class so a collector built
    #: without __init__ (the test helpers do) still counts from zero.
    _suppressed_changes: int = 0

    #: Per-device skip memory, loaded lazily. None rather than an empty
    #: dict so the class default cannot be shared between collectors.
    _skip_memory: dict[int, set[tuple[str, str]]] | None = None

    #: How many missing objects this run marked orphaned instead of
    #: proposing their removal. Declared on the class for the same reason
    #: as the suppression count above.
    _objects_in_grace: int = 0

    def __init__(self, plan) -> None:
        self.plan: CollectionPlan = plan
        self._collector_type = plan.collector_type
        merged_napalm_args = plan.get_napalm_args()
        self._napalm_driver: type[NetworkDriver] | None = None
        # Per-plan credentials override the plugin-level defaults. The check
        # that runs before a plan is enqueued resolves them through the same
        # helper, so a plan it lets through is one this connects as.
        self._napalm_username, self._napalm_password = resolve_napalm_credentials(merged_napalm_args)
        self._napalm_args = strip_napalm_credentials(merged_napalm_args)
        self._interfaces_re = re.compile(get_plugin_config("netbox_facts", "valid_interfaces_re"))
        # Inject NAPALM connection timeout into optional_args
        napalm_timeout = get_plugin_config("netbox_facts", "napalm_timeout", 60)
        if napalm_timeout and "timeout" not in self._napalm_args:
            self._napalm_args["timeout"] = napalm_timeout
        self._devices = Device.objects.none()
        self._current_device: Device | None = None
        self._log_prefix = ""
        self._now = timezone.now()
        self._report: FactsReport | None = None
        self._detect_only: bool = getattr(plan, "detect_only", False)
        self._seen_ips: set = set()
        self._missing_ifaces: set = set()
        self._skipped_ip_ifaces: set = set()
        self._skipped_devices: dict[str, int] = {}
        self._device_count = 0
        self._current_driver_name = ""
        self._device_outcomes: list[FactsReportDeviceOutcome] = []
        self._device_skip_reason: str | None = None
        self._device_skip_detail: str = ""
        self._dial_started: float | None = None
        self._suppressed_changes = 0
        self._skip_memory = {}
        self._objects_in_grace = 0

        # Load the plan's driver override once, if it names one. A plan that
        # names none resolves a driver per device from the device's platform,
        # which only the per-device loop can do.
        try:
            self._napalm_driver = plan.get_napalm_driver()
        except (ModuleImportError, ModuleNotFoundError) as exc:
            raise CollectionError(f"There was an error initializing the napalm driver: {exc}") from exc

        # Get the devices to collect from
        self._devices = plan.get_devices_queryset()

    def _should_apply(self) -> bool:
        """Return True if mutations should be performed (detect_only is False)."""
        return not self._detect_only

    @staticmethod
    def _entry_label(kind, *parts):
        """Build an entry's display label, led by the kind's type token.

        The token comes from the shared kind table, so a label and the
        one-line title that strips the token back off cannot drift apart.
        The first part is the subject: a model instance renders as a
        markdown link (pass str(obj) for a plain name), anything else as
        its string form. Further parts are context -- a second object the
        subject hangs off -- and carry their own NetBox model name, joined
        with " on ". Suffixes that are not context ("AS65000", "(RID: x)")
        stay with the caller.
        """
        rendered = []
        for index, part in enumerate(parts):
            if hasattr(part, "get_absolute_url"):
                link = get_absolute_url_markdown(part)
                rendered.append(link if index == 0 else f"{type(part).__name__} {link}")
            else:
                rendered.append(str(part))
        subject = " ".join(text for text in (entry_kind_token(kind), *rendered[:1]) if text)
        return " on ".join([subject, *rendered[1:]])

    def _skipped_change_hashes(self, device) -> set[tuple[str, str]]:
        """Return the (kind, hash) pairs this plan's reviewers have skipped.

        Read once per device and kept for the rest of the run: the memory
        is a record of decisions made before it started, so nothing this
        run writes can change it. Entries recorded before the hash field
        existed carry a blank one and are left out -- a change with no
        identity can speak for no later change.
        """
        from netbox_facts.models.facts_report import FactsReportEntry

        if self._skip_memory is None:
            self._skip_memory = {}
        if device.pk not in self._skip_memory:
            self._skip_memory[device.pk] = set(
                FactsReportEntry.objects.skipped()
                .filter(report__collection_plan=self.plan, device=device)
                .exclude(change_hash="")
                .values_list("entry_kind", "change_hash")
            )
        return self._skip_memory[device.pk]

    def _is_skipped_change(self, device, entry_kind: str, change_hash: str) -> bool:
        """Return True when a reviewer has already declined this change.

        Only a detect-only run consults the memory. A run that writes to
        NetBox as it collects is not a review: suppressing its entries
        would apply a change and keep no record of having done so.
        """
        if self._should_apply():
            return False
        return (entry_kind, change_hash) in self._skipped_change_hashes(device)

    @cached_property
    def _stale_grace_days(self) -> int:
        """How many days this run holds a missing object before removing it.

        Resolved once and kept: the plan cannot change under a run, while
        the gates below ask per absent object, and a plan leaving the
        period to the plugin configuration would otherwise re-read the
        settings on every one of them. Cached on the instance rather than
        set in __init__ because the test helpers build a collector without
        running it.
        """
        return self.plan.get_stale_grace_days()

    @property
    def _grace_is_active(self) -> bool:
        """True when this run marks missing objects instead of removing them.

        The one place the period is read as a decision, so the three gates
        below cannot come to disagree about what a period of 0 -- the
        shipped default -- means.
        """
        return self._stale_grace_days > 0

    def _past_grace(self, device, model, absent):
        """Return the absent objects whose grace period has run out.

        Every stale sweep hands its absent objects here and iterates what
        comes back, so one place owns the whole of the bookkeeping: each
        absence is recorded and marked, the objects still within their
        period are held back, and the rows for objects of that model the
        sweep did not call absent -- the ones it found again -- are
        forgotten.

        Taking the objects rather than having each sweep record them is
        what keeps the two halves in step. A sweep that collected the
        absent ids itself had to collect each one before deciding whether
        to hold it, and a copy that got that order wrong would leave a
        held object out of the list and so delete, in the very same run,
        the row it had just written.

        With no grace period this hands every absent object straight
        back, which is what the sweeps did before the period existed.
        """
        absent = list(absent)
        if not self._grace_is_active:
            return absent

        due = [obj for obj in absent if not self._hold_stale_in_grace(device, obj)]
        forget_absences(self.plan, device, model, [obj.pk for obj in absent])
        return due

    def _hold_stale_in_grace(self, device, obj) -> bool:
        """Return True when one missing object's grace period has not run out.

        The first run that cannot find an object records the absence and
        marks the object orphaned; each later run confirms it. Only once
        the object has been missing for the whole period does the sweep
        carry on into the behavior it has always had.

        The mark is applied on the way past as well as on the way in: an
        object whose period has run out is still orphaned until the
        removal is actually applied, which in a detect-only run is a
        reviewer's decision made some time later.
        """
        first_missing = record_absence(self.plan, device, obj, self._now)
        mark_orphaned(obj)

        if self._now - first_missing >= timedelta(days=self._stale_grace_days):
            return False

        self._objects_in_grace += 1
        self._log_info(f"{obj} not seen; marked orphaned (missing since {first_missing.date()}).")
        return True

    def _release_stale_grace(self, obj) -> None:
        """Settle the absence of an object this run is about to remove.

        Called before the removal rather than after it: taking the
        visibility tag off needs the object to still be there, and a
        deleted instance no longer knows its own primary key. The object
        is handed over rather than looked up again, since the sweep is
        holding it.
        """
        if not self._grace_is_active:
            return
        release_orphan_candidates(ContentType.objects.get_for_model(obj).pk, obj.pk, obj=obj)

    def _record_entry(
        self,
        action: str,
        collector_type: str,
        device: Device,
        detected_values: dict,
        entry_kind: str,
        current_values: dict | None = None,
        object_instance=None,
        object_repr: str = "",
    ) -> FactsReportEntry | None:
        """Create a FactsReportEntry. Returns the entry or None if no report.

        entry_kind names what the entry concerns and is what the applier
        dispatches on, so every caller states it explicitly rather than
        leaving it to be guessed from the display label.

        Each entry is stamped with the content hash of the change it
        proposes, and a change a reviewer has already skipped is not
        recorded again: None comes back and the run counts the
        suppression, so the review queue stops repeating a decision that
        has already been made.
        """
        if self._report is None:
            return None

        from netbox_facts.models.facts_report import FactsReportEntry

        change_hash = compute_change_hash(entry_kind, object_repr, detected_values)
        if self._is_skipped_change(device, entry_kind, change_hash):
            self._suppressed_changes += 1
            return None

        ct = None
        obj_id = None
        if object_instance is not None and hasattr(object_instance, "pk") and object_instance.pk:
            ct = ContentType.objects.get_for_model(object_instance)
            obj_id = object_instance.pk

        entry = FactsReportEntry.objects.create(
            report=self._report,
            action=action,
            status=EntryStatusChoices.STATUS_PENDING,
            collector_type=collector_type,
            entry_kind=entry_kind,
            device=device,
            object_type=ct,
            object_id=obj_id,
            object_repr=object_repr,
            detected_values=detected_values,
            current_values=current_values or {},
            change_hash=change_hash,
        )
        return entry

    def _mark_entry_applied(self, entry, object_instance=None, object_repr=None):
        """Mark an entry as applied, optionally updating its GenericFK and repr."""
        if entry is None:
            return
        entry.status = EntryStatusChoices.STATUS_APPLIED
        entry.applied_at = timezone.now()
        update_fields = ["status", "applied_at"]
        if object_instance is not None and hasattr(object_instance, "pk") and object_instance.pk:
            entry.object_type = ContentType.objects.get_for_model(object_instance)
            entry.object_id = object_instance.pk
            update_fields.extend(["object_type", "object_id"])
        if object_repr is not None:
            entry.object_repr = object_repr
            update_fields.append("object_repr")
        entry.save(update_fields=update_fields)

    def _get_network_instances(self, driver: NetworkDriver) -> Generator[tuple[str, dict], None, None]:
        """Get network instances organized by interface from a device.

        Drivers without get_network_instances support (e.g. iosxr) yield an
        empty mapping so the collectors that rely on this data proceed
        without VRF context instead of aborting the run.
        """
        instances = self._napalm_rpc(driver.get_network_instances, "network instances")
        if instances is None:
            instances = {}
        return get_network_instances_by_interface(resolve_napalm_network_instances(parse_network_instances(instances)))

    def _ip_neighbors(
        self,
        driver: NetworkDriver | EnhancedJunOSDriver,
        table: Generator[dict[str, Any], None, None],
    ):
        """Manage IPv4 and IPv6 neighbors from a device."""
        # Shuffles the network instances into a dict with interface names as keys
        network_instances = dict(self._get_network_instances(driver))

        interfaces_ip = dict(resolve_napalm_interfaces_ip_addresses(driver.get_interfaces_ip(), network_instances))
        # Drivers may list neighbors by address; groupby() below needs each
        # interface's rows together.
        table_as_list = sorted(table, key=lambda row: str(row["interface"]))

        # Pre-fetch existing MACs in bulk to avoid N+1 queries
        all_macs = {entry["mac"] for entry in table_as_list if entry["mac"] and entry.get("state", "") != "unreachable"}
        existing_macs_by_addr = {}
        if all_macs:
            for mac_obj in MACAddress.objects.filter(mac_address__in=all_macs):
                key = str(mac_obj.mac_address).replace(":", "").upper()
                existing_macs_by_addr[key] = mac_obj

        # Pre-fetch existing IPs in bulk to avoid N+1 queries
        all_raw_ips = list(
            {
                entry["ip"]
                for entry in table_as_list
                if entry["ip"] and entry["mac"] and entry.get("state", "") != "unreachable"
            }
        )
        existing_ips_map = {}  # (cidr_str, vrf_id) -> IPAddress
        if all_raw_ips:
            for ip_obj in (
                IPAddress.objects.annotate(
                    _host=Func(
                        "address",
                        function="HOST",
                        output_field=CharField(),
                    )
                )
                .filter(_host__in=all_raw_ips)
                .select_related("vrf")
            ):
                key = (str(ip_obj.address), ip_obj.vrf_id)
                existing_ips_map[key] = ip_obj

        # Every live row counts as a sighting, including those the modeling
        # checks below skip: a gap in NetBox does not make a neighbor absent.
        seen_ips = set()  # (host, vrf_id) of rows whose routing table is known
        seen_hosts_any_vrf = set()  # hosts of rows whose routing table is not
        for row in table_as_list:
            if not row["ip"] or not row["mac"] or row.get("state", "") == "unreachable":
                continue
            host = ipaddress.ip_address(str(row["ip"]))
            row_instance = network_instances.get(row["interface"], {})
            if "netbox_vrf" in row_instance:
                row_vrf = row_instance["netbox_vrf"]
                seen_ips.add((host, row_vrf.pk if row_vrf else None))
            else:
                seen_hosts_any_vrf.add(host)

        for interface_name, arp_data in groupby(table_as_list, key=lambda x: x["interface"]):
            # Skip interfaces that don't match the configured regex
            if not self._interfaces_re.match(interface_name):
                continue

            # Get the matching interface from NetBox or skip this interface if it doesn't exist
            try:
                netbox_interface = self._current_device.vc_interfaces().get(  # pylint: disable=no-member # type: ignore
                    name=interface_name
                )
            except Interface.DoesNotExist:  # pylint: disable=no-member
                arp_data = list(arp_data)
                message = f"Could not find interface `{interface_name}` in NetBox for "

                if len(arp_data) > 5:
                    message += f"{len(list(arp_data))} ARP entries"

                else:
                    message += ", ".join(f"`{arp_entry['ip']} ({arp_entry['mac']})`" for arp_entry in arp_data)
                self._log_warning(message)
                continue

            # An absent netbox_vrf key means the device VRF exists but could
            # not be resolved in NetBox. Filing its neighbors in the global
            # table would be wrong, so the whole interface is skipped.
            ni_data = network_instances.get(interface_name, {})
            if ni_data and "netbox_vrf" not in ni_data:
                if ni_data.get("netbox_vrf_duplicate"):
                    reason = duplicate_object_warning("VRF", ni_data["name"])
                else:
                    reason = f"Could not find a VRF named `{ni_data['name']}` in NetBox."
                self._log_warning(f"{reason} Skipping neighbors on interface `{interface_name}`.")
                continue

            # Get the IP information for this interface
            interface_ip_data = interfaces_ip.get(interface_name, {})

            # Iterate over ARP entries for this interface
            for arp_entry in arp_data:
                if arp_entry["mac"] == "":
                    # Skip incomplete ARP entries
                    continue
                if arp_entry.get("state", "") == "unreachable":
                    # Skip unreachable ARP entries
                    continue

                # Build a proper ip_interface_object from the IP and prefix length.
                # Standard NAPALM drivers return ip values as str while the
                # enhanced Junos driver yields ipaddress objects; normalize once
                # so the network membership test works for both shapes.
                ip_interface_object = None
                routing_instance = None
                netbox_prefix_qs = Prefix.objects.none()
                arp_ip = ipaddress.ip_address(str(arp_entry["ip"]))
                for data in interface_ip_data.values():
                    if arp_ip in data["ip_interface_object"].network:
                        ip_interface_object = ipaddress.ip_interface(f"{arp_ip}/{data['prefix_length']}")
                        routing_instance = data.get("netbox_vrf")
                        netbox_prefix_qs = data.get("netbox_prefixes")
                        break
                if ip_interface_object is None:
                    self._log_warning(
                        f"Could not determine prefix length for `{arp_entry['ip']}` "
                        f"on interface `{interface_name}`. Skipping."
                    )
                    continue

                if not netbox_prefix_qs.exists():
                    message = (
                        f"Could not find a NetBox prefix for `{arp_entry['ip']}` " + f"on interface `{interface_name}`"
                    )
                    self._log_warning(
                        message + "." if routing_instance is None else message + f" in VRF `{routing_instance}`."
                    )
                    continue

                # Determine action for MAC (using pre-fetched bulk data)
                mac_cache_key = arp_entry["mac"].replace(":", "").upper()
                existing_mac = existing_macs_by_addr.get(mac_cache_key)
                mac_action = EntryActionChoices.ACTION_CONFIRMED if existing_mac else EntryActionChoices.ACTION_NEW

                # Determine action for IP (using pre-fetched bulk data)
                ip_cache_key = (
                    str(ip_interface_object),
                    routing_instance.pk if routing_instance else None,
                )
                existing_ip = existing_ips_map.get(ip_cache_key)
                ip_action = EntryActionChoices.ACTION_CONFIRMED if existing_ip else EntryActionChoices.ACTION_NEW

                # Store the VRF name (never str(VRF), which appends the route
                # distinguisher) so the applier's name lookup round-trips.
                vrf_name = routing_instance.name if routing_instance else None
                detected = {
                    "mac": arp_entry["mac"],
                    "ip": str(ip_interface_object),
                    "interface": interface_name,
                    "vrf": vrf_name,
                }

                # Record MAC entry
                mac_entry = self._record_entry(
                    action=mac_action,
                    collector_type=self._collector_type,
                    device=self._current_device,
                    detected_values=detected,
                    object_instance=existing_mac,
                    entry_kind=EntryKindChoices.KIND_MAC_ADDRESS,
                    object_repr=self._entry_label(EntryKindChoices.KIND_MAC_ADDRESS, arp_entry["mac"]),
                )

                # Record IP entry
                ip_entry = self._record_entry(
                    action=ip_action,
                    collector_type=self._collector_type,
                    device=self._current_device,
                    detected_values=detected,
                    object_instance=existing_ip,
                    entry_kind=EntryKindChoices.KIND_IP_ADDRESS,
                    object_repr=self._entry_label(EntryKindChoices.KIND_IP_ADDRESS, existing_ip or ip_interface_object),
                )

                if self._should_apply():
                    try:
                        netbox_mac, created = get_or_create_mac(arp_entry["mac"])
                    except MACAddress.MultipleObjectsReturned:
                        self._log_warning(duplicate_object_warning("MAC", arp_entry["mac"]))
                        continue
                    if created:
                        self._log_success(
                            f"Succesfully created MAC address {get_absolute_url_markdown(netbox_mac, bold=True)}."
                        )
                    else:
                        self._log_info(
                            f"Found existing MAC address {get_absolute_url_markdown(netbox_mac, bold=True)}."
                        )

                    netbox_mac.interfaces.add(netbox_interface)

                    # Get or create an IPAddress for this entry
                    try:
                        netbox_address, created = get_or_create_ip(
                            str(ip_interface_object),
                            vrf=routing_instance,
                            description=f"Automatically discovered on {self._now}",
                        )
                    except IPAddress.MultipleObjectsReturned:
                        self._log_warning(duplicate_object_warning("IP", ip_interface_object))
                        continue
                    if created:
                        JournalEntry.objects.create(
                            created=self._now,
                            assigned_object=netbox_address,
                            kind=JournalEntryKindChoices.KIND_INFO,
                            comments=(
                                f"Discovered by {self._current_device} with MAC"
                                + f" {get_absolute_url_markdown(netbox_mac, bold=True)}"
                                + f" on interface {get_absolute_url_markdown(netbox_interface, bold=True)} via"
                                + f" {self.plan.get_collector_type_display()} collection."  # type: ignore
                            ),
                        )
                        self._log_success(
                            f"Succesfully created IP address {get_absolute_url_markdown(netbox_address, bold=True)}."
                        )
                    else:
                        self._log_info(
                            f"Found existing IP address {get_absolute_url_markdown(netbox_address, bold=True)}."
                        )

                    # Add the IPAddress to the MACAddress
                    netbox_mac.ip_addresses.add(netbox_address)

                    # Update the last seen timestamp
                    netbox_mac.last_seen = self._now
                    netbox_mac.save()
                    self._log_success(
                        f"Succesfully updated {get_absolute_url_markdown(netbox_mac, bold=True)} found on "
                        + f"{get_absolute_url_markdown(netbox_interface, bold=True)} with IP address"
                        + get_absolute_url_markdown(netbox_address, bold=True)
                        + "."
                    )

                    # Mark entries as applied with correct object references
                    self._mark_entry_applied(
                        mac_entry,
                        netbox_mac,
                        object_repr=self._entry_label(EntryKindChoices.KIND_MAC_ADDRESS, netbox_mac),
                    )
                    self._mark_entry_applied(
                        ip_entry,
                        netbox_address,
                        object_repr=self._entry_label(EntryKindChoices.KIND_IP_ADDRESS, netbox_address),
                    )
        # Detect stale IPs: previously discovered IPs on this device
        # that are no longer present in the current ARP/NDP table.
        # Filter by IP family so ARP only flags v4, NDP only flags v6.
        if self._current_device and (seen_ips or seen_hosts_any_vrf):
            ip_family = 6 if self._collector_type == CollectionTypeChoices.TYPE_NDP else 4
            device_macs = MACAddress.objects.filter(interfaces__in=self._current_device.vc_interfaces()).distinct()
            known_ips = (
                IPAddress.objects.filter(mac_addresses__in=device_macs)
                .filter(tags__slug=AUTO_D_TAG_SLUG, address__family=ip_family)
                .select_related("vrf")
                .distinct()
            )
            absent_ips = []
            sighted_ids = []
            for ip_obj in known_ips:
                # Compared by host: the stored mask may differ from the subnet's.
                host = ipaddress.ip_address(str(ip_obj.address.ip))
                if host not in seen_hosts_any_vrf and (host, ip_obj.vrf_id) not in seen_ips:
                    absent_ips.append(ip_obj)
                else:
                    sighted_ids.append(ip_obj.pk)
            if self._grace_is_active:
                forget_sighted(self.plan, IPAddress, sighted_ids)
            absent_ips = self._drop_ips_last_seen_elsewhere(absent_ips)
            for ip_obj in self._past_grace(self._current_device, IPAddress, absent_ips):
                stale_entry = self._record_entry(
                    action=EntryActionChoices.ACTION_STALE,
                    collector_type=self._collector_type,
                    device=self._current_device,
                    detected_values={},
                    current_values={
                        "ip": str(ip_obj.address),
                        "vrf": ip_obj.vrf.name if ip_obj.vrf else None,
                    },
                    object_instance=ip_obj,
                    entry_kind=EntryKindChoices.KIND_IP_ADDRESS,
                    object_repr=self._entry_label(EntryKindChoices.KIND_IP_ADDRESS, ip_obj),
                )
                self._log_info(f"IP {ip_obj.address} not seen in current table — flagged as stale.")
                # Idle hosts age out of neighbor tables, so a single absence is
                # left for review: only a grace period makes it conclusive.
                if self._should_apply() and self._grace_is_active:
                    self._release_stale_grace(ip_obj)
                    unlink_stale_neighbor_ip(
                        self._current_device, ip_obj, self.plan.get_collector_type_display(), self._now
                    )
                    self._mark_entry_applied(stale_entry, ip_obj)

    def _drop_ips_last_seen_elsewhere(self, ips):
        """Leave out the addresses another device was the last to report.

        A MAC can be known on several devices (a router pair, or a switch
        that merely forwards its frames), and its addresses are reachable
        through all of them. Only the device that last had an address in
        its own table can tell that it is gone. An address with no recorded
        sighting left is kept.
        """
        from netbox_facts.models.facts_report import FactsReportEntry

        last_seen_by = dict(
            FactsReportEntry.objects.filter(
                object_type=ContentType.objects.get_for_model(IPAddress),
                object_id__in=[ip.pk for ip in ips],
                collector_type=self._collector_type,
            )
            .exclude(action=EntryActionChoices.ACTION_STALE)
            .order_by("object_id", "-pk")
            .distinct("object_id")
            .values_list("object_id", "device_id")
        )
        return [ip for ip in ips if last_seen_by.get(ip.pk, self._current_device.pk) == self._current_device.pk]

    def arp(self, driver: NetworkDriver | EnhancedJunOSDriver):
        """Collect ARP table data from a device."""
        arp_table = self._napalm_rpc(driver.get_arp_table, "ARP data")
        if arp_table is None:
            return

        self._ip_neighbors(driver, arp_table)  # type: ignore
        self._log_success("ARP collection completed")

    def ndp(self, driver: NetworkDriver | EnhancedJunOSDriver):
        """Collect NDP data from devices."""
        ndp_table = self._napalm_rpc(driver.get_ipv6_neighbors_table, "NDP data")
        if ndp_table is None:
            return

        self._ip_neighbors(driver, ndp_table)  # type: ignore
        self._log_success("IPv6 Neighbor Discovery collection completed")

    def inventory(self, driver: NetworkDriver):
        """Collect inventory data from a device using get_facts()."""
        facts = self._napalm_rpc(driver.get_facts, "inventory data")
        if facts is None:
            return
        device = self._current_device
        changes = []
        serial_changed = False

        new_serial = facts.get("serial_number", "")
        detected = {
            "serial_number": new_serial,
            "os_version": facts.get("os_version", ""),
            "hostname": facts.get("hostname", ""),
            "fqdn": facts.get("fqdn", ""),
        }
        current = {
            "serial_number": device.serial,
        }

        if new_serial and device.serial != new_serial:
            action = EntryActionChoices.ACTION_CHANGED
            changes.append(f"Serial: `{device.serial}` → `{new_serial}`")
            serial_changed = True
        elif new_serial:
            action = EntryActionChoices.ACTION_CONFIRMED
        else:
            action = EntryActionChoices.ACTION_CONFIRMED

        inv_entry = self._record_entry(
            action=action,
            collector_type=self._collector_type,
            device=device,
            detected_values=detected,
            current_values=current,
            object_instance=device,
            entry_kind=EntryKindChoices.KIND_DEVICE,
            object_repr=self._entry_label(EntryKindChoices.KIND_DEVICE, device),
        )

        if self._should_apply():
            if serial_changed:
                Device.objects.filter(pk=device.pk).update(serial=new_serial)
            self._mark_entry_applied(inv_entry, device)

        os_version = facts.get("os_version", "")
        if os_version:
            changes.append(f"OS version: `{os_version}`")

        hostname = facts.get("hostname", "")
        fqdn = facts.get("fqdn", "")
        if hostname:
            changes.append(f"Hostname: `{hostname}`" + (f" (FQDN: `{fqdn}`)" if fqdn else ""))

        if serial_changed and self._should_apply():
            JournalEntry.objects.create(
                created=self._now,
                assigned_object=device,
                kind=JournalEntryKindChoices.KIND_INFO,
                comments="Inventory facts collected:\n" + "\n".join(f"- {c}" for c in changes),
            )

        # Chassis module inventory (Junos-specific)
        if hasattr(driver, "get_chassis_inventory"):
            self._collect_chassis_inventory(driver, device)

        self._log_success("Inventory collection completed")

    def _collect_chassis_inventory(self, driver, device):
        """Collect chassis hardware modules and reconcile with InventoryItems and Modules."""
        modules = self._napalm_rpc(driver.get_chassis_inventory, "chassis inventory")
        if modules is None:
            return
        modules = list(modules)

        manufacturer = device.device_type.manufacturer

        # Pre-fetch the device's InventoryItems by name. Names are only unique
        # per parent, so an item the plugin owns wins over a namesake.
        owned_ids = set(owned_inventory_items(device).values_list("pk", flat=True))
        existing_items = {
            item.name: item
            for item in sorted(InventoryItem.objects.filter(device=device), key=lambda i: i.pk in owned_ids)
        }
        # Track newly created items so children can find their parent
        created_items = {}
        seen_names = set()
        # Rows that get no InventoryItem, mapped to their own parent, so their
        # children can hang under the nearest ancestor that does get one.
        skipped_parents = {}

        # Track Modules by name for sub-module parent bay lookups
        modules_by_name = {}
        seen_module_bay_ids = set()
        # Components whose ModuleBay could not be resolved; any such
        # component makes the stale-module sweep unsafe for this device.
        unresolved_bay_components = []

        for mod in modules:
            name = mod["name"]
            component_name = mod.get("component_name") or name
            parent_name = mod.get("parent_name")
            part_id = mod.get("part_id") or ""
            serial = mod.get("serial") or ""
            description = mod.get("description") or ""

            # Skip BUILTIN modules and modules with no part_id, plus Routing
            # Engine modules, whose serial is handled by get_facts
            if part_id == "BUILTIN" or not part_id or name.startswith("Routing Engine"):
                skipped_parents[name] = parent_name
                continue

            seen_names.add(name)
            existing = existing_items.get(name)

            item_parent_name = parent_name
            while item_parent_name in skipped_parents:
                item_parent_name = skipped_parents[item_parent_name]

            detected = {
                "name": name,
                "parent_name": item_parent_name,
                "serial": serial,
                "part_id": part_id,
                "description": description,
            }

            if existing is None:
                action = EntryActionChoices.ACTION_NEW
                current = {}
            elif existing.serial != serial or existing.part_id != part_id or existing.description != description:
                action = EntryActionChoices.ACTION_CHANGED
                current = {
                    "serial": existing.serial,
                    "part_id": existing.part_id,
                    "description": existing.description,
                }
            else:
                action = EntryActionChoices.ACTION_CONFIRMED
                current = {
                    "serial": existing.serial,
                    "part_id": existing.part_id,
                    "description": existing.description,
                }

            if action == EntryActionChoices.ACTION_CHANGED and existing.pk not in owned_ids:
                self._log_warning(f"InventoryItem {name} is not managed by this plugin; leaving it unchanged")
            else:
                object_repr = self._entry_label(EntryKindChoices.KIND_INVENTORY_ITEM, name)
                entry = self._record_entry(
                    action=action,
                    collector_type=self._collector_type,
                    device=device,
                    detected_values=detected,
                    current_values=current,
                    object_instance=existing,
                    entry_kind=EntryKindChoices.KIND_INVENTORY_ITEM,
                    object_repr=object_repr,
                )

                if self._should_apply():
                    # Resolve parent from already-created or pre-existing items
                    parent_item = None
                    if item_parent_name:
                        parent_item = created_items.get(item_parent_name) or existing_items.get(item_parent_name)

                    if action == EntryActionChoices.ACTION_NEW:
                        item = create_inventory_item(device, name, parent_item, serial, part_id, description)
                        created_items[name] = item
                        self._mark_entry_applied(
                            entry, item, object_repr=self._entry_label(EntryKindChoices.KIND_INVENTORY_ITEM, item)
                        )
                    elif action == EntryActionChoices.ACTION_CHANGED:
                        existing.serial = serial
                        existing.part_id = part_id
                        existing.description = description
                        existing.save(update_fields=["serial", "part_id", "description"])
                        self._mark_entry_applied(
                            entry,
                            existing,
                            object_repr=self._entry_label(EntryKindChoices.KIND_INVENTORY_ITEM, existing),
                        )
                    else:
                        self._mark_entry_applied(entry, existing)

            # --- Module creation logic ---
            bay_resolved = self._collect_chassis_module(
                device,
                manufacturer,
                name,
                component_name,
                parent_name,
                serial,
                part_id,
                description,
                modules_by_name,
                seen_module_bay_ids,
            )
            if not bay_resolved:
                unresolved_bay_components.append(component_name)

        # Detect stale discovered items (hardware no longer present)
        stale_items = []
        for item in owned_inventory_items(device).exclude(name__in=seen_names):
            if has_unowned_descendants(item):
                self._log_warning(
                    f"Keeping stale InventoryItem {item.name}: it has child items this plugin does not manage"
                )
            else:
                stale_items.append(item)

        for stale_item in self._past_grace(device, InventoryItem, stale_items):
            stale_entry = self._record_entry(
                action=EntryActionChoices.ACTION_STALE,
                collector_type=self._collector_type,
                device=device,
                detected_values={},
                current_values={
                    "name": stale_item.name,
                    "serial": stale_item.serial,
                    "part_id": stale_item.part_id,
                    "description": stale_item.description,
                },
                object_instance=stale_item,
                entry_kind=EntryKindChoices.KIND_INVENTORY_ITEM,
                object_repr=self._entry_label(EntryKindChoices.KIND_INVENTORY_ITEM, stale_item.name),
            )
            if self._should_apply():
                self._release_stale_grace(stale_item)
                stale_item.delete()
                self._mark_entry_applied(stale_entry, device)

        # Detect stale auto-discovered Modules. When any reported component's
        # bay could not be resolved, the set of seen bays is incomplete and a
        # sweep could delete Modules for hardware that is still installed, so
        # skip it entirely for this device.
        if unresolved_bay_components:
            self._log_warning(
                "Skipping stale module detection: could not resolve module bays for "
                + ", ".join(unresolved_bay_components)
            )
            return

        stale_modules = Module.objects.filter(
            device=device,
            tags__slug=AUTO_D_TAG_SLUG,
        ).exclude(module_bay_id__in=seen_module_bay_ids)

        for stale_mod in self._past_grace(device, Module, stale_modules):
            bay_name = stale_mod.module_bay.name
            stale_entry = self._record_entry(
                action=EntryActionChoices.ACTION_STALE,
                collector_type=self._collector_type,
                device=device,
                detected_values={},
                current_values={
                    "module_bay_id": stale_mod.module_bay_id,
                    "module_type_id": stale_mod.module_type_id,
                    "serial": stale_mod.serial,
                },
                object_instance=stale_mod,
                entry_kind=EntryKindChoices.KIND_MODULE,
                object_repr=self._entry_label(EntryKindChoices.KIND_MODULE, bay_name),
            )
            if self._should_apply():
                self._release_stale_grace(stale_mod)
                stale_mod.delete()
                self._mark_entry_applied(stale_entry, device)

    @transaction.atomic
    def _collect_chassis_module(
        self,
        device,
        manufacturer,
        name,
        component_name,
        parent_name,
        serial,
        part_id,
        description,
        modules_by_name,
        seen_module_bay_ids,
    ):
        """Try to create/confirm a Module for a chassis hardware module.

        Called after the InventoryItem entry for each module. Only creates a
        Module when a matching ModuleBay and ModuleType exist in NetBox.

        Returns True when the ModuleBay was resolved (even if the ModuleType
        was not), False when no ModuleBay could be found for the component.
        The caller uses this to decide whether the stale-module sweep is safe.

        One transaction per component, so the Module and the entry saying it
        was applied are written together or not at all.
        """
        # Resolve parent Module for sub-module bay lookups
        parent_module = None
        if parent_name:
            parent_module = modules_by_name.get(parent_name)
            if parent_module is None:
                # Try DB lookup for previously created modules, walking down
                # from the chassis: a nested bay belongs to its parent's Module.
                for segment in parent_name.split("/"):
                    parent_bay = ModuleBay.objects.filter(device=device, name=segment, module=parent_module).first()
                    parent_module = getattr(parent_bay, "installed_module", None)
                    if parent_module is None:
                        break

        # Find ModuleBay
        bay = ModuleBay.objects.filter(
            device=device,
            name=component_name,
            module=parent_module,
        ).first()

        if bay is None:
            self._log_warning(f"No ModuleBay found for {component_name}")
            return False

        # The hardware is demonstrably present in this bay; record it as seen
        # before any further resolution so a lookup failure below can never
        # make the stale-module sweep treat the bay as empty.
        seen_module_bay_ids.add(bay.pk)

        # Find ModuleType — part_number takes precedence over model
        module_type = ModuleType.objects.filter(
            manufacturer=manufacturer,
            part_number=part_id,
        ).first()
        if module_type is None:
            module_type = ModuleType.objects.filter(
                manufacturer=manufacturer,
                model=part_id,
            ).first()

        if module_type is None:
            self._log_warning(f"No ModuleType found for part {part_id}")
            return True

        # Check existing module in bay
        installed = getattr(bay, "installed_module", None)

        if installed is None:
            action = EntryActionChoices.ACTION_NEW
            current = {}
        elif installed.serial == serial and installed.module_type_id == module_type.pk:
            action = EntryActionChoices.ACTION_CONFIRMED
            current = {"serial": installed.serial, "module_type_id": installed.module_type_id}
        else:
            action = EntryActionChoices.ACTION_CHANGED
            current = {"serial": installed.serial, "module_type_id": installed.module_type_id}

        mod_detected = {
            "name": name,
            "component_name": component_name,
            "parent_name": parent_name,
            "serial": serial,
            "part_id": part_id,
            "description": description,
            "module_bay_id": bay.pk,
            "module_type_id": module_type.pk,
        }

        mod_entry = self._record_entry(
            action=action,
            collector_type=self._collector_type,
            device=device,
            detected_values=mod_detected,
            current_values=current,
            object_instance=installed,
            entry_kind=EntryKindChoices.KIND_MODULE,
            object_repr=self._entry_label(EntryKindChoices.KIND_MODULE, component_name),
        )

        if self._should_apply():
            if action == EntryActionChoices.ACTION_NEW:
                mod_obj = create_module(device, bay, module_type, serial)
                modules_by_name[name] = mod_obj
                self._mark_entry_applied(
                    mod_entry, mod_obj, object_repr=self._entry_label(EntryKindChoices.KIND_MODULE, mod_obj)
                )
            elif action == EntryActionChoices.ACTION_CHANGED:
                installed = update_or_replace_module(device, bay, installed, module_type, serial)
                modules_by_name[name] = installed
                self._mark_entry_applied(
                    mod_entry, installed, object_repr=self._entry_label(EntryKindChoices.KIND_MODULE, installed)
                )
            else:
                modules_by_name[name] = installed
                self._mark_entry_applied(mod_entry, installed)
        else:
            # Track for stale detection even in detect-only mode
            if installed is not None:
                modules_by_name[name] = installed

        return True

    @staticmethod
    def _pad_inet_destination(dest):
        """Restore trailing zero octets Junos trims from inet destinations.

        Junos abbreviates ifa-destination by dropping trailing zero octets
        ("10/8", "172.16/16", "10.0.0/24"). Pad the network part back to
        four octets so ip_network() can parse it with the real prefix
        length. Anything that is not a shortened dotted-decimal form is
        returned unchanged.
        """
        if "/" not in dest:
            return dest
        net_part, prefix_len = dest.split("/", 1)
        octets = net_part.split(".")
        if len(octets) >= 4 or not all(octet.isdigit() for octet in octets):
            return dest
        return ".".join(octets + ["0"] * (4 - len(octets))) + "/" + prefix_len

    @staticmethod
    def _is_ipv6_link_local(cidr):
        """True for an fe80::/10 address, which means nothing beyond its link.

        IPv4 link-local addresses are left alone: 169.254/16 is commonly
        configured on purpose, for tunnels and cloud interconnects.
        """
        address = ipaddress.ip_interface(cidr)
        return address.version == 6 and address.is_link_local

    def _get_or_create_interface(self, device, name, iface_data=None):
        """Look up an interface on a device, creating it if missing.

        In detect-only mode nothing is created: a missing interface
        returns None so the caller can record a pending entry instead.
        """
        if not self._should_apply():
            try:
                return device.vc_interfaces().get(name=name)
            except Interface.DoesNotExist:
                return None
        nb_iface, created = get_or_create_interface(device, name, iface_data)
        if created:
            self._log_success(f"Auto-created interface `{name}` (type={nb_iface.type}) on {device}.")
        return nb_iface

    def _record_missing_interface(self, device, name, iface_data, detected_values=None):
        """Record a pending NEW entry for an interface absent from NetBox.

        Used in detect-only mode, where interfaces are never created; the
        applier creates the interface when the entry is applied, from the
        attributes stored here. Each interface is recorded at most once per
        device run.
        """
        if name in self._missing_ifaces:
            return
        self._missing_ifaces.add(name)
        attributes = {key: iface_data[key] for key in INTERFACE_ATTRIBUTES if key in iface_data}
        self._record_entry(
            action=EntryActionChoices.ACTION_NEW,
            collector_type=self._collector_type,
            device=device,
            detected_values={**(detected_values or {"interface": name}), **attributes},
            entry_kind=EntryKindChoices.KIND_INTERFACE,
            object_repr=self._entry_label(EntryKindChoices.KIND_INTERFACE, name),
        )

    def _record_missing_vrf(self, device, vrf_name, iface_name):
        """Warn about a device VRF absent from NetBox and record a pending entry.

        The entry payload (the detected name, under the VRF kind) is the
        contract the applier's VRF handler consumes to create the VRF on
        apply. The interface's IPs are skipped, so it is also excluded
        from the stale sweep.
        """
        self._log_warning(f"VRF `{vrf_name}` not found in NetBox. Skipping IPs on `{iface_name}`.")
        self._record_entry(
            action=EntryActionChoices.ACTION_NEW,
            collector_type=self._collector_type,
            device=device,
            detected_values={"name": vrf_name},
            entry_kind=EntryKindChoices.KIND_VRF,
            object_repr=self._entry_label(EntryKindChoices.KIND_VRF, vrf_name),
        )
        self._skipped_ip_ifaces.add(iface_name)

    def interfaces(self, driver: NetworkDriver):
        """Collect interface data from a device using get_interfaces()."""
        self._seen_ips = set()
        self._missing_ifaces = set()
        self._skipped_ip_ifaces = set()
        # Always fetch all interfaces and filter client-side with the Python
        # regex.  Passing the regex pattern to the Junos RPC as interface_name
        # causes mismatches because Junos treats '.' as a literal dot while
        # Python regex treats it as "any character".
        try:
            ifaces = driver.get_interfaces()
        except (CommandErrorException, CommandTimeoutException, ConnectionException) as exc:
            self._log_failure(f"Failed to retrieve interface data: {exc}")
            return
        device = self._current_device

        for iface_name, iface_data in ifaces.items():
            # Skip interfaces that don't match the configured regex
            if not self._interfaces_re.match(iface_name):
                continue

            mac_addr = iface_data.get("mac_address") or ""
            if mac_addr.lower() in ("none", "n/a"):
                mac_addr = ""

            if not mac_addr:
                # Only collect MAC-less interfaces that carry logical
                # sub-interfaces (e.g. lo0, irb, ae with no MAC).  This
                # avoids creating system pseudo-interfaces like .local.
                if not iface_data.get("logical_interfaces"):
                    continue
                detected = {
                    "interface": iface_name,
                    "mac_address": "",
                    "is_enabled": iface_data.get("is_enabled"),
                    "speed": iface_data.get("speed"),
                    "mtu": iface_data.get("mtu"),
                    "is_up": iface_data.get("is_up"),
                }
                nb_iface = self._get_or_create_interface(device, iface_name, iface_data)
                if nb_iface is None:
                    self._record_missing_interface(device, iface_name, iface_data, detected)
                    continue
                self._record_entry(
                    action=EntryActionChoices.ACTION_CONFIRMED,
                    collector_type=self._collector_type,
                    device=device,
                    detected_values=detected,
                    object_instance=nb_iface,
                    entry_kind=EntryKindChoices.KIND_INTERFACE,
                    object_repr=self._entry_label(EntryKindChoices.KIND_INTERFACE, nb_iface),
                )
                continue

            detected = {
                "interface": iface_name,
                "mac_address": mac_addr,
                "is_enabled": iface_data.get("is_enabled"),
                "speed": iface_data.get("speed"),
                "mtu": iface_data.get("mtu"),
                "is_up": iface_data.get("is_up"),
            }

            nb_iface = self._get_or_create_interface(device, iface_name, iface_data)
            if nb_iface is None:
                self._record_missing_interface(device, iface_name, iface_data, detected)
                continue

            # Validate MAC address format before querying
            try:
                existing_mac = MACAddress.objects.filter(mac_address=mac_addr).first()
            except (django.core.exceptions.ValidationError, ValueError):
                self._log_warning(f"Invalid MAC address `{mac_addr}` on interface `{iface_name}`. Skipping.")
                continue

            holder = existing_mac.device_interface if existing_mac else None
            if holder is None:
                action = EntryActionChoices.ACTION_NEW
            elif holder == nb_iface or self._still_reports_mac(device, holder, existing_mac, ifaces):
                action = EntryActionChoices.ACTION_CONFIRMED
            else:
                action = EntryActionChoices.ACTION_CHANGED

            # The label leads with whichever object the entry points at: the
            # MAC once NetBox knows it, the interface carrying it otherwise.
            subject = existing_mac or nb_iface
            subject_kind = EntryKindChoices.KIND_MAC_ADDRESS if existing_mac else EntryKindChoices.KIND_INTERFACE

            iface_entry = self._record_entry(
                action=action,
                collector_type=self._collector_type,
                device=device,
                detected_values=detected,
                current_values={"device_interface": assignment_label(holder, device)} if existing_mac else None,
                object_instance=subject,
                entry_kind=EntryKindChoices.KIND_INTERFACE_MAC,
                object_repr=f"{self._entry_label(subject_kind, subject)} MAC {mac_addr}",
            )

            if self._should_apply():
                try:
                    netbox_mac, created = get_or_create_mac(mac_addr)
                except MACAddress.MultipleObjectsReturned:
                    self._log_warning(duplicate_object_warning("MAC", mac_addr))
                    continue
                except (django.core.exceptions.ValidationError, ValueError) as exc:
                    self._log_warning(f"Could not create MAC `{mac_addr}` for `{iface_name}`: {exc}")
                    continue

                if created:
                    self._log_success(f"Created MAC address {get_absolute_url_markdown(netbox_mac, bold=True)}.")

                if action != EntryActionChoices.ACTION_CONFIRMED:
                    claim_device_interface(netbox_mac, nb_iface)
                netbox_mac.discovery_method = CollectionTypeChoices.TYPE_INTERFACES
                netbox_mac.last_seen = self._now
                netbox_mac.save()
                self._mark_entry_applied(
                    iface_entry,
                    netbox_mac,
                    object_repr=self._entry_label(EntryKindChoices.KIND_MAC_ADDRESS, netbox_mac),
                )

        # --- Process logical interfaces (LAG, IPs, VRFs) ---
        has_logical = any(iface_data.get("logical_interfaces") for iface_data in ifaces.values())
        if has_logical:
            self._interfaces_logical(device, ifaces)
            ip_collection_complete = True
        else:
            ip_collection_complete = self._interfaces_ip_generic(device, driver, ifaces)

        if ip_collection_complete:
            self._detect_stale_ips(device)
        else:
            self._log_warning("IP collection did not complete; skipping stale IP detection.")
        self._log_success("Interface collection completed")

    @staticmethod
    def _still_reports_mac(device, holder, netbox_mac, ifaces):
        """True when the interface holding a MAC reports it in this run too.

        A bundle and its members, or every port of some platforms, share
        one address, while a MACAddress belongs to a single interface.
        Leaving it with a holder that is still right keeps the interfaces
        from taking it from each other on every run.
        """
        reported = ifaces.get(holder.name, {}).get("mac_address")
        try:
            same_mac = EUI(reported or "") == netbox_mac.mac_address
        except AddrFormatError:
            return False
        return same_mac and device.vc_interfaces().filter(pk=holder.pk).exists()

    def _interfaces_logical(self, device, ifaces):
        """Process logical interfaces from enhanced driver data (LAG, IPs, VRFs)."""
        for iface_name, iface_data in ifaces.items():
            if not self._interfaces_re.match(iface_name):
                continue

            logical_interfaces = iface_data.get("logical_interfaces", {})
            if not logical_interfaces:
                continue

            nb_iface = self._get_or_create_interface(device, iface_name, iface_data)
            if nb_iface is None:
                self._record_missing_interface(device, iface_name, iface_data)
                continue

            # --- LAG membership ---
            # Check the first logical interface's first family for "aenet"
            is_lag_member = False
            for li_name, li_data in logical_interfaces.items():
                families = li_data.get("families", {})
                first_family_name = next(iter(families), None) if families else None
                if first_family_name == "aenet":
                    is_lag_member = True
                    ae_bundle = families["aenet"].get("ae_bundle", "")
                    if ae_bundle:
                        ae_name = ae_bundle.split(".")[0]  # "ae0.0" -> "ae0"
                        detected = {"interface": iface_name, "lag_parent": ae_name}
                        current_lag = nb_iface.lag.name if nb_iface.lag else None
                        if current_lag == ae_name:
                            action = EntryActionChoices.ACTION_CONFIRMED
                        else:
                            action = EntryActionChoices.ACTION_CHANGED if current_lag else EntryActionChoices.ACTION_NEW
                        entry = self._record_entry(
                            action=action,
                            collector_type=self._collector_type,
                            device=device,
                            detected_values=detected,
                            current_values={"lag_parent": current_lag},
                            object_instance=nb_iface,
                            entry_kind=EntryKindChoices.KIND_LAG,
                            object_repr=f"{self._entry_label(EntryKindChoices.KIND_LAG, nb_iface)} -> {ae_name}",
                        )
                        if self._should_apply():
                            ae_iface = self._get_or_create_interface(device, ae_name, ifaces.get(ae_name))
                            nb_iface.lag = ae_iface
                            nb_iface.save()
                            self._mark_entry_applied(entry, nb_iface)
                            self._log_success(f"Set LAG membership: `{iface_name}` -> `{ae_name}`")
                break  # Only check the first logical interface for LAG

            # LAG members don't have their own IPs; skip to next physical
            if is_lag_member:
                continue

            # --- IPs and VRFs ---
            for li_name, li_data in logical_interfaces.items():
                families = li_data.get("families", {})
                if "aenet" in families:
                    continue

                vrf_name = li_data.get("vrf") or ""
                netbox_vrf = None
                try:
                    netbox_vrf = resolve_vrf(vrf_name)
                except VRF.DoesNotExist:
                    self._record_missing_vrf(device, vrf_name, li_name)
                    continue
                except VRF.MultipleObjectsReturned:
                    self._log_warning(duplicate_object_warning("VRF", vrf_name) + f" Skipping IPs on `{li_name}`.")
                    self._skipped_ip_ifaces.add(li_name)
                    continue

                nb_li = self._get_or_create_interface(device, li_name, li_data)
                if nb_li is None:
                    self._record_missing_interface(device, li_name, li_data)
                    continue

                for fam_name, fam_data in families.items():
                    if fam_name not in ("inet", "inet6"):
                        continue
                    addresses = fam_data.get("addresses", {})
                    for dest, addr_data in addresses.items():
                        local_ip = addr_data.get("local")
                        if not local_ip:
                            continue
                        # Skip non-preferred when multiple addresses (VRRP)
                        if len(addresses) > 1 and not addr_data.get("preferred"):
                            continue

                        # Build CIDR
                        try:
                            if dest:
                                if fam_name == "inet":
                                    net = ipaddress.ip_network(self._pad_inet_destination(dest), strict=False)
                                else:
                                    net = ipaddress.ip_network(dest, strict=False)
                            else:
                                # Loopback: no destination
                                net = ipaddress.ip_network(local_ip, strict=False)
                        except ValueError:
                            ip_obj = ipaddress.ip_address(local_ip)
                            net = ipaddress.ip_network(
                                f"{local_ip}/{ip_obj.max_prefixlen}",
                                strict=False,
                            )
                        cidr = f"{local_ip}/{net.prefixlen}"

                        self._record_ip_entry(device, nb_li, cidr, net, netbox_vrf)

    def _interfaces_ip_generic(self, device, driver, ifaces):
        """Collect IPs/VRFs using standard NAPALM get_interfaces_ip().

        Returns True when IP collection completed, False when the RPC
        failed and the stale sweep must not run.
        """
        interfaces_ip = self._napalm_rpc(driver.get_interfaces_ip, "interface IP data")
        if interfaces_ip is None:
            return False

        network_instances = dict(self._get_network_instances(driver))

        for iface_name, family_data in interfaces_ip.items():
            if not self._interfaces_re.match(iface_name):
                continue

            iface_data = ifaces.get(iface_name, {})
            nb_li = self._get_or_create_interface(device, iface_name, iface_data)
            if nb_li is None:
                self._record_missing_interface(device, iface_name, iface_data)
                continue

            # Resolve VRF from network instances. An absent netbox_vrf key
            # means the device VRF exists but could not be resolved in
            # NetBox; treating it as the global table would misfile (or
            # steal) addresses, so skip those IPs instead.
            ni_data = network_instances.get(iface_name, {})
            if ni_data.get("netbox_vrf_duplicate"):
                self._log_warning(
                    duplicate_object_warning("VRF", ni_data.get("name", "")) + f" Skipping IPs on `{iface_name}`."
                )
                self._skipped_ip_ifaces.add(iface_name)
                continue
            if ni_data and "netbox_vrf" not in ni_data:
                self._record_missing_vrf(device, ni_data.get("name", ""), iface_name)
                continue
            netbox_vrf = ni_data.get("netbox_vrf")

            for family_name, addresses in family_data.items():
                if family_name not in ("ipv4", "ipv6"):
                    continue
                for ip_str, meta in addresses.items():
                    prefix_len = meta.get("prefix_length", 32)
                    cidr = f"{ip_str}/{prefix_len}"
                    try:
                        net = ipaddress.ip_network(cidr, strict=False)
                    except ValueError:
                        continue

                    self._record_ip_entry(device, nb_li, cidr, net, netbox_vrf)
        return True

    def _detect_stale_ips(self, device):
        """Detect auto-discovered IPs on a device that weren't seen in this run.

        Only interfaces this run actually inspected are swept: names the
        configured regex excludes, and interfaces whose IPs were skipped
        (unresolvable VRF), keep their assignments. So do link-local
        addresses, which are never collected. An address the plan's grace
        period still covers is marked orphaned rather than unassigned.
        """
        iface_ct = ContentType.objects.get_for_model(Interface)
        device_iface_ids = [
            pk
            for pk, name in device.vc_interfaces().values_list("pk", "name")
            if self._interfaces_re.match(name) and name not in self._skipped_ip_ifaces
        ]
        stale_ips = IPAddress.objects.filter(
            assigned_object_type=iface_ct,
            assigned_object_id__in=device_iface_ids,
            tags__slug=AUTO_D_TAG_SLUG,
        )
        absent_ips = [
            ip
            for ip in stale_ips
            if (str(ip.address), ip.vrf_id) not in self._seen_ips and not self._is_ipv6_link_local(str(ip.address))
        ]
        for ip in self._past_grace(device, IPAddress, absent_ips):
            current_values = {
                "ip_address": str(ip.address),
                "vrf": ip.vrf.name if ip.vrf else None,
                "assigned_object": str(ip.assigned_object),
            }
            entry = self._record_entry(
                action=EntryActionChoices.ACTION_STALE,
                collector_type=self._collector_type,
                device=device,
                detected_values={},
                current_values=current_values,
                object_instance=ip,
                entry_kind=EntryKindChoices.KIND_IP_ADDRESS,
                object_repr=self._entry_label(EntryKindChoices.KIND_IP_ADDRESS, ip, ip.assigned_object),
            )
            if self._should_apply():
                self._release_stale_grace(ip)
                ip.assigned_object = None
                ip.save()
                self._mark_entry_applied(entry, ip)

    @transaction.atomic
    def _record_ip_entry(self, device, nb_li, cidr, net, netbox_vrf):
        """Record and optionally apply a single IP address entry.

        IPv6 link-local addresses are not recorded: every link reuses the
        same range, so they would all land in one shared prefix.

        One transaction per address, so the prefix, the address and the
        entry saying they were applied are written together or not at all.
        """
        if self._is_ipv6_link_local(cidr):
            return

        li_name = nb_li.name
        vrf_name = netbox_vrf.name if netbox_vrf else None

        ip_plan = plan_interface_ip(device, nb_li, cidr, netbox_vrf)
        existing_ip = ip_plan.nb_ip
        detected = {
            "logical_interface": li_name,
            "ip_address": cidr,
            "vrf": vrf_name,
            "prefix": str(net),
        }
        current_values = None
        if ip_plan.action == EntryActionChoices.ACTION_CHANGED:
            current_values = {
                "assigned_object": assignment_label(existing_ip.assigned_object, device),
            }
        entry = self._record_entry(
            action=ip_plan.action,
            collector_type=self._collector_type,
            device=device,
            detected_values=detected,
            current_values=current_values,
            object_instance=existing_ip or nb_li,
            entry_kind=EntryKindChoices.KIND_IP_ADDRESS,
            object_repr=self._entry_label(EntryKindChoices.KIND_IP_ADDRESS, existing_ip, nb_li)
            if existing_ip
            else f"{self._entry_label(EntryKindChoices.KIND_IP_ADDRESS, cidr)} on {get_absolute_url_markdown(nb_li)}",
        )

        vrf_id = netbox_vrf.pk if netbox_vrf else None
        self._seen_ips.add((cidr, vrf_id))

        if ip_plan.conflict:
            # The entry stays pending: somebody has to decide in NetBox.
            self._log_warning(ip_plan.conflict)
            return

        if self._should_apply():
            # Create prefix (skip host routes)
            if net.num_addresses > 1:
                try:
                    nb_prefix, prefix_created = Prefix.objects.get_or_create(
                        prefix=str(net),
                        vrf=netbox_vrf,
                        defaults={
                            "description": (f"Discovered on {device} ({self._now.date()})"),
                        },
                    )
                except Prefix.MultipleObjectsReturned:
                    self._log_warning(duplicate_object_warning("Prefix", net))
                    return
                if prefix_created:
                    nb_prefix.tags.add(get_discovery_tag())
            nb_ip, created = assign_interface_ip(
                ip_plan, nb_li, cidr, netbox_vrf, description=f"Discovered on {device} ({self._now.date()})"
            )
            if created:
                self._log_success(f"Created IP `{cidr}` on `{li_name}`")
            self._mark_entry_applied(
                entry, nb_ip, object_repr=self._entry_label(EntryKindChoices.KIND_IP_ADDRESS, nb_ip, nb_li)
            )

    def lldp(self, driver: NetworkDriver):
        """Collect LLDP data from a device using get_lldp_neighbors_detail()."""
        from dcim.choices import LinkStatusChoices
        from dcim.models.cables import Cable

        lldp_data = self._napalm_rpc(driver.get_lldp_neighbors_detail, "LLDP data")
        if lldp_data is None:
            return
        device = self._current_device

        for local_iface_name, neighbors in lldp_data.items():
            # Get local interface from NetBox
            try:
                local_iface = device.vc_interfaces().get(name=local_iface_name)
            except Interface.DoesNotExist:
                self._log_warning(f"Could not find local interface `{local_iface_name}` in NetBox. Skipping.")
                continue
            except Interface.MultipleObjectsReturned:
                self._log_warning(duplicate_object_warning("interface", local_iface_name))
                continue

            for neighbor in neighbors:
                remote_system_name = neighbor.get("remote_system_name", "")
                remote_port = neighbor.get("remote_port", "")
                remote_chassis_id = neighbor.get("remote_chassis_id", "")

                if not remote_system_name or not remote_port:
                    continue

                # Look up the remote device in NetBox
                try:
                    remote_device = resolve_device_by_name(remote_system_name)
                except Device.DoesNotExist:
                    self._log_info(
                        f"Remote device `{remote_system_name}` not found in NetBox. Skipping cable creation."
                    )
                    continue
                except Device.MultipleObjectsReturned:
                    self._log_warning(duplicate_object_warning("device", remote_system_name))
                    continue

                # Only create cables between devices in the same site
                if remote_device.site_id != device.site_id:
                    self._log_info(
                        f"Remote device `{remote_system_name}` is in a different site. Skipping cable creation."
                    )
                    continue

                # Look up the remote interface
                try:
                    remote_iface = remote_device.vc_interfaces().get(name=remote_port)
                except Interface.DoesNotExist:
                    self._log_warning(
                        f"Could not find remote interface `{remote_port}` on `{remote_system_name}`. Skipping."
                    )
                    continue
                except Interface.MultipleObjectsReturned:
                    self._log_warning(duplicate_object_warning("interface", f"{remote_port}` on `{remote_system_name}"))
                    continue

                # Check that neither interface already has a cable
                if local_iface.cable_id is not None:
                    self._log_info(f"Local interface `{local_iface_name}` already has a cable. Skipping.")
                    continue
                if remote_iface.cable_id is not None:
                    self._log_info(
                        f"Remote interface `{remote_port}` on `{remote_system_name}` already has a cable. Skipping."
                    )
                    continue

                detected = {
                    "local_interface": local_iface_name,
                    "remote_device": remote_system_name,
                    "remote_interface": remote_port,
                    "remote_chassis_id": remote_chassis_id,
                }

                lldp_entry = self._record_entry(
                    action=EntryActionChoices.ACTION_NEW,
                    collector_type=self._collector_type,
                    device=device,
                    detected_values=detected,
                    entry_kind=EntryKindChoices.KIND_CABLE,
                    object_repr=(
                        f"{self._entry_label(EntryKindChoices.KIND_CABLE, local_iface)} ↔ {remote_system_name}:{remote_port}"
                    ),
                )

                if self._should_apply():
                    # Create the cable
                    try:
                        cable = Cable(
                            a_terminations=[local_iface],
                            b_terminations=[remote_iface],
                            status=LinkStatusChoices.STATUS_CONNECTED,
                        )
                        cable.full_clean()
                        cable.save()
                        cable.tags.add(get_discovery_tag())

                        JournalEntry.objects.create(
                            created=self._now,
                            assigned_object=device,
                            kind=JournalEntryKindChoices.KIND_INFO,
                            comments=(
                                f"LLDP: Created cable between `{local_iface_name}` and "
                                f"`{remote_system_name}:{remote_port}`."
                            ),
                        )
                        self._log_success(
                            f"Created cable between `{local_iface_name}` and `{remote_system_name}:{remote_port}`."
                        )
                        self._mark_entry_applied(
                            lldp_entry, cable, object_repr=self._entry_label(EntryKindChoices.KIND_CABLE, cable)
                        )
                    except (
                        Device.DoesNotExist,
                        Interface.DoesNotExist,
                        ValueError,
                        django.core.exceptions.ValidationError,
                        django.db.IntegrityError,
                    ) as exc:
                        self._log_warning(
                            f"Could not create cable between `{local_iface_name}` and "
                            f"`{remote_system_name}:{remote_port}`: {exc}"
                        )

        self._log_success("LLDP collection completed")

    def ethernet_switching(self, driver: NetworkDriver):
        """Collect ethernet switching data from a device using get_mac_address_table()."""
        mac_table = self._napalm_rpc(driver.get_mac_address_table, "MAC address table")
        if mac_table is None:
            return
        device = self._current_device
        not_learned = 0

        for entry in mac_table:
            # A static row is configuration and an inactive one is not in
            # use: neither says a host was seen on the port. A driver that
            # leaves the flags out is not claiming either.
            if entry.get("static") or entry.get("active") is False:
                not_learned += 1
                continue

            mac_addr = entry.get("mac", "")
            if not mac_addr:
                continue

            iface_name = entry.get("interface", "")
            if not iface_name:
                continue

            if not self._interfaces_re.match(iface_name):
                continue

            # Get the matching interface from NetBox or skip
            try:
                nb_iface = device.vc_interfaces().get(name=iface_name)
            except Interface.DoesNotExist:
                self._log_warning(f"Could not find interface `{iface_name}` in NetBox. Skipping.")
                continue
            except Interface.MultipleObjectsReturned:
                self._log_warning(duplicate_object_warning("interface", iface_name))
                continue

            existing_mac = MACAddress.objects.filter(mac_address=mac_addr).first()
            if existing_mac is None:
                action = EntryActionChoices.ACTION_NEW
                current = {}
            else:
                sightings = mac_sightings(existing_mac)
                action = (
                    EntryActionChoices.ACTION_CONFIRMED if nb_iface in sightings else EntryActionChoices.ACTION_CHANGED
                )
                current = mac_sighting_values(existing_mac, sightings, device)
            detected = {
                "mac": mac_addr,
                "interface": iface_name,
                "vlan": entry.get("vlan"),
            }

            l2_entry = self._record_entry(
                action=action,
                collector_type=self._collector_type,
                device=device,
                detected_values=detected,
                current_values=current,
                object_instance=existing_mac,
                entry_kind=EntryKindChoices.KIND_MAC_ADDRESS,
                object_repr=(
                    f"{self._entry_label(EntryKindChoices.KIND_MAC_ADDRESS, mac_addr)} on {get_absolute_url_markdown(nb_iface)}"
                ),
            )

            if self._should_apply():
                try:
                    netbox_mac, created = get_or_create_mac(mac_addr)
                except MACAddress.MultipleObjectsReturned:
                    self._log_warning(duplicate_object_warning("MAC", mac_addr))
                    continue
                if created:
                    self._log_success(f"Created MAC address {get_absolute_url_markdown(netbox_mac, bold=True)}.")

                netbox_mac.interfaces.add(nb_iface)
                netbox_mac.discovery_method = CollectionTypeChoices.TYPE_L2
                netbox_mac.last_seen = self._now
                netbox_mac.save()
                self._mark_entry_applied(
                    l2_entry, netbox_mac, object_repr=self._entry_label(EntryKindChoices.KIND_MAC_ADDRESS, netbox_mac)
                )

        if not_learned:
            self._log_info(f"Skipped {not_learned} static or inactive MAC table entries.")
        self._log_success("Ethernet switching collection completed")

    @property
    def _driver_name(self) -> str:
        """The NAPALM driver name in force for the device being collected.

        Falls back to the plan's own driver so a collector method invoked
        outside execute()'s per-device loop still dispatches.
        """
        return getattr(self, "_current_driver_name", "") or self.plan.napalm_driver

    def _get_vendor_method(self, method_name):
        """
        Get the vendor-specific implementation for the driver in force.

        method_name is a collector type, so the drivers a collector can
        dispatch to are read off COLLECTOR_SUPPORTED_DRIVERS -- the same
        table plan validation and the per-device loop check. Adding a
        vendor therefore means implementing
        _{method_name}_{vendor}(self, driver) and adding the vendor to that
        collector's row; there is no second list to keep in step.

        Example for adding EOS support for l2_circuits:
            def _l2_circuits_eos(self, driver):
                ...
            # Then add 'eos' to COLLECTOR_SUPPORTED_DRIVERS['l2_circuits']

        The table also bounds the attribute lookup, which keeps a driver
        name that reached us from a platform slug or custom field from
        naming any other method. The driver name is normalized first, so a
        plan naming the enhanced driver by its dotted module path
        dispatches like one naming the vendor. Reaching the raise means a
        device slipped past both compatibility checks; it is the last
        guard, not the expected gate.
        """
        supported = collector_supported_drivers(method_name) or ()
        driver_name = normalize_driver_name(self._driver_name)
        if driver_name in supported:
            impl = getattr(self, f"_{method_name}_{driver_name}", None)
            if impl is not None:
                return impl
        raise NotImplementedError(
            f"{method_name} is not implemented for driver '{driver_name}'. Supported drivers: {list(supported)}"
        )

    def l2_circuits(self, driver: NetworkDriver):
        """Collect L2 circuit data. Dispatches to vendor-specific implementation."""
        impl = self._get_vendor_method("l2_circuits")
        impl(driver)

    def _l2_circuits_junos(self, driver):
        """Junos L2 circuit collection via CLI."""
        output = self._napalm_rpc(driver.cli, "L2 circuit data", ["show l2circuit connections"])
        if output is None:
            return
        raw = output.get("show l2circuit connections", "")

        if not raw.strip():
            self._log_info("No L2 circuit data found.")
            return

        detected = {"raw_output": raw[:2000]}
        l2c_entry = self._record_entry(
            action=EntryActionChoices.ACTION_CONFIRMED,
            collector_type=self._collector_type,
            device=self._current_device,
            detected_values=detected,
            entry_kind=EntryKindChoices.KIND_L2_CIRCUIT,
            object_repr=(
                f"{self._entry_label(EntryKindChoices.KIND_L2_CIRCUIT)} on {get_absolute_url_markdown(self._current_device)}"
            ),
        )

        if self._should_apply():
            JournalEntry.objects.create(
                created=self._now,
                assigned_object=self._current_device,
                kind=JournalEntryKindChoices.KIND_INFO,
                comments=f"L2 circuit data collected:\n```\n{raw[:2000]}\n```",
            )
            self._mark_entry_applied(l2c_entry, self._current_device)
        self._log_success("L2 circuit collection completed")

    def evpn(self, driver: NetworkDriver):
        """Collect EVPN data. Dispatches to vendor-specific implementation."""
        impl = self._get_vendor_method("evpn")
        impl(driver)

    def _evpn_junos(self, driver):
        """Junos EVPN collection via CLI."""
        output = self._napalm_rpc(driver.cli, "EVPN data", ["show evpn mac-table"])
        if output is None:
            return
        raw = output.get("show evpn mac-table", "")

        if not raw.strip():
            self._log_info("No EVPN data found.")
            return

        mac_pattern = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
        for line in raw.strip().split("\n"):
            match = mac_pattern.search(line)
            if match:
                mac_str = match.group(1)
                existing_mac = MACAddress.objects.filter(mac_address=mac_str).first()
                action = EntryActionChoices.ACTION_CONFIRMED if existing_mac else EntryActionChoices.ACTION_NEW
                detected = {"mac": mac_str}

                evpn_entry = self._record_entry(
                    action=action,
                    collector_type=self._collector_type,
                    device=self._current_device,
                    detected_values=detected,
                    object_instance=existing_mac,
                    entry_kind=EntryKindChoices.KIND_MAC_ADDRESS,
                    object_repr=self._entry_label(EntryKindChoices.KIND_MAC_ADDRESS, existing_mac or mac_str),
                )

                if self._should_apply():
                    try:
                        netbox_mac, created = get_or_create_mac(mac_str)
                    except MACAddress.MultipleObjectsReturned:
                        self._log_warning(duplicate_object_warning("MAC", mac_str))
                        continue
                    netbox_mac.discovery_method = CollectionTypeChoices.TYPE_EVPN
                    netbox_mac.last_seen = self._now
                    netbox_mac.save()

                    if created:
                        self._log_success(f"Created EVPN MAC {get_absolute_url_markdown(netbox_mac, bold=True)}.")
                    self._mark_entry_applied(
                        evpn_entry,
                        netbox_mac,
                        object_repr=self._entry_label(EntryKindChoices.KIND_MAC_ADDRESS, netbox_mac),
                    )

        if self._should_apply():
            JournalEntry.objects.create(
                created=self._now,
                assigned_object=self._current_device,
                kind=JournalEntryKindChoices.KIND_INFO,
                comments=f"EVPN data collected:\n```\n{raw[:2000]}\n```",
            )
        self._log_success("EVPN collection completed")

    def _match_neighbor_ip(self, host, vrf=None):
        """Match a neighbor's address to the IPAddress documenting it.

        Returns (existing_ip, action, ambiguous). An ambiguous host is
        documented by several rows with nothing to choose between them: it
        is not new, but there is no single object to link or apply to.
        """
        try:
            existing_ip = find_host_ip(host, vrf)
        except IPAddress.MultipleObjectsReturned:
            self._log_warning(duplicate_object_warning("IP", host))
            return None, EntryActionChoices.ACTION_CONFIRMED, True
        if existing_ip is None:
            return None, EntryActionChoices.ACTION_NEW, False
        return existing_ip, EntryActionChoices.ACTION_CONFIRMED, False

    def bgp(self, driver: NetworkDriver):
        """Collect BGP data from a device using get_bgp_neighbors_detail()."""
        from netbox_facts.helpers.applier import get_or_create_remote_asn

        bgp_data = self._napalm_rpc(driver.get_bgp_neighbors_detail, "BGP data")
        if bgp_data is None:
            return
        device = self._current_device
        self._bgp_routing_data = {"local_as": None, "vrfs": {}}
        global_local_as, vrf_local_as = [], []

        for vrf_name, peers_by_as in bgp_data.items():
            # Resolve VRF (empty string or "global" means no VRF)
            nb_vrf = None
            try:
                nb_vrf = resolve_vrf(vrf_name)
            except VRF.DoesNotExist:
                self._log_warning(f"Could not find VRF `{vrf_name}` in NetBox. Skipping peers in this VRF.")
                self._record_entry(
                    action=EntryActionChoices.ACTION_NEW,
                    collector_type=self._collector_type,
                    device=device,
                    detected_values={"name": vrf_name},
                    entry_kind=EntryKindChoices.KIND_VRF,
                    object_repr=self._entry_label(EntryKindChoices.KIND_VRF, vrf_name),
                )
                continue
            except VRF.MultipleObjectsReturned:
                self._log_warning(duplicate_object_warning("VRF", vrf_name) + " Skipping peers in this VRF.")
                continue

            for as_number, peers in peers_by_as.items():
                for peer in peers:
                    remote_address = peer.get("remote_address", "")
                    if not remote_address:
                        continue

                    (vrf_local_as if nb_vrf else global_local_as).append(peer.get("local_as"))

                    try:
                        existing_ip, ip_action, ambiguous = self._match_neighbor_ip(remote_address, nb_vrf)
                    except ValueError:
                        self._log_warning(f"Invalid IP address `{remote_address}`. Skipping.")
                        continue

                    detected = {
                        "remote_address": remote_address,
                        "remote_as": int(as_number),
                        "vrf": vrf_name if nb_vrf else None,
                        "state": "up" if peer.get("up") else "down",
                    }

                    bgp_entry = self._record_entry(
                        action=ip_action,
                        collector_type=self._collector_type,
                        device=device,
                        detected_values=detected,
                        object_instance=existing_ip,
                        entry_kind=EntryKindChoices.KIND_BGP_PEER_IP,
                        object_repr=(
                            f"{self._entry_label(EntryKindChoices.KIND_BGP_PEER_IP, existing_ip or remote_address)} AS{as_number}"
                        ),
                    )

                    if ambiguous:
                        continue

                    nb_ip, nb_asn = existing_ip, None
                    if self._should_apply():
                        nb_asn = get_or_create_remote_asn(as_number, self._log_warning)
                        nb_ip, created = get_or_create_host_ip(
                            remote_address,
                            vrf=nb_vrf,
                            description=f"BGP peer AS{as_number} discovered on {self._now}",
                        )
                        if created:
                            JournalEntry.objects.create(
                                created=self._now,
                                assigned_object=nb_ip,
                                kind=JournalEntryKindChoices.KIND_INFO,
                                comments=(
                                    f"BGP peer discovered by {get_absolute_url_markdown(device, bold=True)}: "
                                    f"AS{as_number} remote address `{remote_address}`"
                                    + (f" in VRF `{vrf_name}`" if nb_vrf else "")
                                    + "."
                                ),
                            )
                            self._log_success(
                                f"Created peer IP {get_absolute_url_markdown(nb_ip, bold=True)} (AS{as_number})."
                            )
                        else:
                            self._log_info(f"Found existing peer IP {get_absolute_url_markdown(nb_ip, bold=True)}.")
                        self._mark_entry_applied(
                            bgp_entry,
                            nb_ip,
                            object_repr=f"{self._entry_label(EntryKindChoices.KIND_BGP_PEER_IP, nb_ip)} AS{as_number}",
                        )

                    self._bgp_routing_data["vrfs"].setdefault(vrf_name, []).append(
                        {
                            "remote_address": remote_address,
                            "as_number": int(as_number),
                            "nb_vrf": nb_vrf,
                            "nb_ip": nb_ip,
                            "nb_asn": nb_asn,
                        }
                    )

        self._bgp_routing_data["local_as"] = self._device_local_as(global_local_as, vrf_local_as)
        self._bgp_routing_integration()
        self._log_success("BGP collection completed")

    def _device_local_as(self, *reported):
        """Return the device's own AS from what its peers report, or None.

        A peer's local AS is not always the device's: a session can override
        it, and a driver fills in 0 when the device did not say. The AS most
        peers agree on is the device's. The groups of reported values are
        given in order of trust, and the first holding a valid one decides.
        """
        from netbox_facts.helpers.applier import validate_as_number

        for group in reported:
            votes = Counter()
            for value in group:
                try:
                    votes[validate_as_number(value)] += 1
                except ValueError:
                    continue
            if not votes:
                continue
            most = max(votes.values())
            leaders = sorted(as_number for as_number, count in votes.items() if count == most)
            if len(leaders) == 1:
                return leaders[0]
            self._log_warning(
                f"Could not determine the local AS: BGP peers are evenly split between {', '.join(map(str, leaders))}."
            )
            return None
        return None

    def _bgp_routing_integration(self):
        """Record BGPRouter/BGPScope/BGPPeer entries if netbox-routing is available.

        Apply mode creates what is missing. A detect-only run proposes every
        level even when the one above it does not exist yet: the applier
        builds the chain in the order the entries are recorded.
        """
        if not HAS_NETBOX_ROUTING:
            return

        data = getattr(self, "_bgp_routing_data", None)
        if not data or data["local_as"] is None:
            self._log_info("No local AS found in BGP data; skipping routing integration.")
            return

        try:
            from netbox_routing.models import BGPScope
        except (ImportError, RuntimeError):
            self._log_warning("netbox-routing models could not be loaded; skipping routing integration.")
            return

        from netbox_facts.helpers.applier import (
            find_bgp_peer,
            find_bgp_router,
            get_or_create_bgp_peer,
            get_or_create_bgp_router,
            get_or_create_bgp_scope,
        )

        device = self._current_device

        # BGPRouter
        try:
            if self._should_apply():
                bgp_router, router_created = get_or_create_bgp_router(device, data["local_as"])
            else:
                bgp_router = find_bgp_router(device, data["local_as"])
                router_created = bgp_router is None
        except ValueError as exc:
            self._log_warning(f"Skipping routing integration: {exc}")
            return

        router_action = EntryActionChoices.ACTION_NEW if router_created else EntryActionChoices.ACTION_CONFIRMED
        router_entry = self._record_entry(
            action=router_action,
            collector_type=self._collector_type,
            device=device,
            detected_values={"local_as": data["local_as"]},
            object_instance=bgp_router,
            entry_kind=EntryKindChoices.KIND_BGP_ROUTER,
            object_repr=self._entry_label(EntryKindChoices.KIND_BGP_ROUTER, str(device)),
        )

        if self._should_apply():
            self._mark_entry_applied(router_entry, bgp_router)

        if router_created and self._should_apply():
            self._log_success(f"Created BGPRouter for {device} (AS{data['local_as']}).")
        elif bgp_router:
            self._log_info(f"Found existing BGPRouter for {device}.")

        # Per-VRF scopes and peers
        for vrf_name, peers in data["vrfs"].items():
            nb_vrf = peers[0]["nb_vrf"] if peers else None

            if self._should_apply():
                bgp_scope, scope_created = get_or_create_bgp_scope(bgp_router, nb_vrf)
            else:
                bgp_scope = bgp_router and BGPScope.objects.filter(router=bgp_router, vrf=nb_vrf).first()
                scope_created = bgp_scope is None

            scope_action = EntryActionChoices.ACTION_NEW if scope_created else EntryActionChoices.ACTION_CONFIRMED
            scope_label = vrf_name if nb_vrf else "global"
            scope_entry = self._record_entry(
                action=scope_action,
                collector_type=self._collector_type,
                device=device,
                detected_values={"local_as": data["local_as"], "vrf": vrf_name if nb_vrf else None},
                object_instance=bgp_scope,
                entry_kind=EntryKindChoices.KIND_BGP_SCOPE,
                object_repr=f"{self._entry_label(EntryKindChoices.KIND_BGP_SCOPE, str(device))} {scope_label}",
            )
            if self._should_apply():
                self._mark_entry_applied(scope_entry, bgp_scope)

            for peer_data in peers:
                nb_ip = peer_data.get("nb_ip")
                nb_asn = peer_data.get("nb_asn")

                if self._should_apply():
                    bgp_peer, peer_created = get_or_create_bgp_peer(bgp_scope, nb_ip, nb_asn)
                else:
                    bgp_peer = bgp_scope and nb_ip and find_bgp_peer(bgp_scope, nb_ip)
                    peer_created = bgp_peer is None

                peer_action = EntryActionChoices.ACTION_NEW if peer_created else EntryActionChoices.ACTION_CONFIRMED
                peer_entry = self._record_entry(
                    action=peer_action,
                    collector_type=self._collector_type,
                    device=device,
                    detected_values={
                        "remote_address": peer_data["remote_address"],
                        "remote_as": peer_data["as_number"],
                        "local_as": data["local_as"],
                        "vrf": vrf_name if nb_vrf else None,
                    },
                    object_instance=bgp_peer,
                    entry_kind=EntryKindChoices.KIND_BGP_PEER,
                    object_repr=(
                        f"{self._entry_label(EntryKindChoices.KIND_BGP_PEER, peer_data['remote_address'])}"
                        f" AS{peer_data['as_number']}"
                    ),
                )
                if self._should_apply():
                    self._mark_entry_applied(peer_entry, bgp_peer)

    def ospf(self, driver: NetworkDriver):
        """Collect OSPF data. Dispatches to vendor-specific implementation."""
        impl = self._get_vendor_method("ospf")
        impl(driver)

    def _ospf_junos(self, driver):
        """Junos OSPF collection via CLI."""
        output = self._napalm_rpc(driver.cli, "OSPF data", ["show ospf neighbor"])
        if output is None:
            return
        raw = output.get("show ospf neighbor", "")

        if not raw.strip():
            self._log_info("No OSPF neighbor data found.")
            return

        ip_pattern = re.compile(
            r"^(\d+\.\d+\.\d+\.\d+)\s+(\S+)\s+(\S+)\s+(\d+\.\d+\.\d+\.\d+)",
            re.MULTILINE,
        )
        neighbors = []
        for match in ip_pattern.finditer(raw):
            neighbor_ip = match.group(1)
            iface_name = match.group(2)
            state = match.group(3)
            router_id = match.group(4)
            neighbors.append(
                {
                    "address": neighbor_ip,
                    "interface": iface_name,
                    "state": state,
                    "router_id": router_id,
                }
            )

            # The command only covers the default routing instance, so the
            # neighbor belongs to the global table.
            existing_ip, ip_action, ambiguous = self._match_neighbor_ip(neighbor_ip)
            detected = {
                "address": neighbor_ip,
                "interface": iface_name,
                "state": state,
                "router_id": router_id,
            }

            ospf_entry = self._record_entry(
                action=ip_action,
                collector_type=self._collector_type,
                device=self._current_device,
                detected_values=detected,
                object_instance=existing_ip,
                entry_kind=EntryKindChoices.KIND_OSPF_NEIGHBOR,
                object_repr=(
                    f"{self._entry_label(EntryKindChoices.KIND_OSPF_NEIGHBOR, existing_ip or neighbor_ip)} (RID: {router_id})"
                ),
            )

            if self._should_apply() and not ambiguous:
                ip_obj, created = get_or_create_host_ip(
                    neighbor_ip,
                    prefix_length=connected_prefix_length(self._current_device, iface_name, neighbor_ip),
                    description=(
                        f"OSPF neighbor (Router ID: {router_id}) discovered on "
                        f"{self._current_device} ({self._now.date()})"
                    ),
                )
                if created:
                    self._log_success(
                        f"Created OSPF neighbor IP {get_absolute_url_markdown(ip_obj, bold=True)} "
                        f"(Router ID: {router_id})."
                    )
                self._mark_entry_applied(
                    ospf_entry,
                    ip_obj,
                    object_repr=f"{self._entry_label(EntryKindChoices.KIND_OSPF_NEIGHBOR, ip_obj)} (RID: {router_id})",
                )

                self._ospf_routing_integration(ip_obj, neighbors[-1])

        if neighbors and self._should_apply():
            neighbor_lines = "\n".join(
                f"- `{n['address']}` on `{n['interface']}` (State: {n['state']}, Router ID: {n['router_id']})"
                for n in neighbors
            )
            JournalEntry.objects.create(
                created=self._now,
                assigned_object=self._current_device,
                kind=JournalEntryKindChoices.KIND_INFO,
                comments=f"OSPF neighbors discovered:\n{neighbor_lines}",
            )

        self._log_success("OSPF collection completed")

    def _ospf_routing_integration(self, ip_obj, neighbor_data):
        """Create/update OSPF data in netbox-routing if available."""
        if not HAS_NETBOX_ROUTING:
            return

        try:
            from netbox_routing.models import OSPFInstance  # noqa: F401
        except (ImportError, RuntimeError):
            self._log_warning("netbox-routing models could not be loaded; skipping OSPF integration.")
            return

        try:
            instance = OSPFInstance.objects.filter(
                device=self._current_device,
            ).first()
            if instance:
                self._log_info(
                    f"Found OSPF instance `{instance}` for {self._current_device} "
                    f"in netbox-routing. Neighbor: {neighbor_data['address']} "
                    f"(State: {neighbor_data['state']})"
                )
        except (NapalmException, django.db.IntegrityError, ValueError, AttributeError) as exc:
            self._log_warning(f"netbox-routing OSPF integration error: {exc}")

    def _skip_device(self, reason, detail=""):
        """Record that the run passed over the current device.

        The reason is both tallied for the run summary and kept as the
        current device's, which is what its outcome row is built from at
        the end of its pass. A detail is the one line of evidence the row
        carries; without one the reason's own label stands in.
        """
        self._skipped_devices[reason] = self._skipped_devices.get(reason, 0) + 1
        self._device_skip_reason = reason
        self._device_skip_detail = detail or DeviceSkipReasons.LABELS[reason]

    def _resolve_device_driver(self, device) -> tuple[type[NetworkDriver], str] | None:
        """Return the driver class and name to dial one device with, or None.

        None means this device is skipped; it has already been logged and
        tallied. The compatibility check runs for a plan-level driver too:
        a plan stored before that validation existed then skips the devices
        its collector cannot serve instead of aborting the run at the first
        of them.
        """
        driver_name = self.plan.get_napalm_driver_name_for(device)
        if not driver_name:
            self._log_warning(
                "Device has no platform and the plan names no driver, so no NAPALM driver can be resolved. Skipping."
            )
            self._skip_device(DeviceSkipReasons.NO_DRIVER)
            return None

        if not driver_supports_collector(self._collector_type, driver_name):
            self._log_warning(
                f"The {self.plan.get_collector_type_display()} collector has no implementation for NAPALM "
                f"driver `{driver_name}`. Skipping."
            )
            self._skip_device(DeviceSkipReasons.INCOMPATIBLE_DRIVER)
            return None

        # A plan-level override was loaded once in __init__, where a bad name
        # already failed the run; only a platform-resolved name is loaded here.
        if self._napalm_driver is not None:
            return self._napalm_driver, driver_name

        try:
            driver_class = self.plan.get_napalm_driver_for(device)
        except (ModuleImportError, ModuleNotFoundError) as exc:
            self._log_warning(
                f"NAPALM driver `{driver_name}` resolved from platform `{device.platform}` could not be "
                f"loaded: {exc}. Skipping."
            )
            self._skip_device(DeviceSkipReasons.UNKNOWN_DRIVER)
            return None
        return driver_class, driver_name

    def _open_napalm_session(self, driver_class, hostname):
        """Return a NAPALM session for one device, ready to be entered."""
        return driver_class(
            hostname,
            self._napalm_username,
            self._napalm_password,
            optional_args=self._napalm_args,
        )

    def _collected_count(self):
        """Return how many of the attempted devices the run collected from."""
        return self._device_count - sum(self._skipped_devices.values())

    def _skip_distribution(self):
        """Return the run's skip tally as (label, count) pairs.

        Ordered as LABELS declares the reasons, so every place that spells
        the distribution out -- the run summary, a failed report's error
        message -- lists them the same way.
        """
        return [
            (label, self._skipped_devices[reason])
            for reason, label in DeviceSkipReasons.LABELS.items()
            if reason in self._skipped_devices
        ]

    def _log_run_summary(self):
        """Log one line tallying what the run collected and what it skipped."""
        self._log_prefix = ""
        skipped = sum(self._skipped_devices.values())
        message = f"Run summary: {self._collected_count()} of {self._device_count} devices collected"
        if skipped:
            detail = ", ".join(f"{label}: {count}" for label, count in self._skip_distribution())
            message += f"; {skipped} skipped ({detail})"
        if self._suppressed_changes:
            # The skip memory is only trustworthy if a run says it is at
            # work; a queue that is quiet for no visible reason is not.
            message += f"; suppressed {self._suppressed_changes} previously skipped changes"
        if self._objects_in_grace:
            # Same reasoning as the suppression count: a sweep that found
            # objects missing and proposed nothing has to say why.
            message += f"; {self._objects_in_grace} objects in grace"
        self._log_info(message)

    def _nothing_collected_message(self):
        """Return why a run that reached no device at all reached none."""
        detail = ", ".join(f"{count} {label}" for label, count in self._skip_distribution())
        return f"0 of {self._device_count} devices collected: {detail}"

    def _build_device_outcome(self, device, duration, entry_count):
        """Build the unsaved outcome row for one attempted device.

        The outcome is read off whatever reason the device's pass tallied,
        so a row states exactly what the log lines and the run summary do;
        no reason means the device was collected from.
        """
        reason = self._device_skip_reason
        return FactsReportDeviceOutcome(
            report=self._report,
            device=device,
            outcome=DeviceSkipReasons.OUTCOMES[reason] if reason else DeviceOutcomeChoices.OUTCOME_OK,
            duration=duration,
            entry_count=entry_count,
            message=self._device_skip_detail[:OUTCOME_MESSAGE_LENGTH],
        )

    def _record_device_outcomes(self):
        """Persist the run's per-device outcomes in one statement."""
        if self._device_outcomes:
            FactsReportDeviceOutcome.objects.bulk_create(self._device_outcomes)
            self._device_outcomes = []

    def _finalize_report(self, status=None, error_message=""):
        """Close the report out on the status the run ended on.

        Every end of execute() finishes a report the same way -- write what
        the run learned about its devices, recompute the entry counts,
        stamp the completion -- and differs only in the status it lands on
        and what it has to say about it, so the shape lives here once.
        Without an explicit status the report's own entries decide it.
        """
        self._record_device_outcomes()
        update_report_status(self._report)
        self._report.completed_at = timezone.now()
        if status is not None:
            self._report.status = status
        self._report.error_message = error_message[:REPORT_ERROR_LENGTH]
        self._report.save(update_fields=["completed_at", "status", "error_message"])

    def _collect_one_device(self, device, collect):
        """Run one device's pass.

        A pass that never gets as far as a connection leaves _dial_started
        unset, so there is no dial time to report; by then the reason has
        been logged and tallied. Everything the device itself answered
        with, or failed to, happens after it is set.
        """
        # Resolved before any network access, so a device this plan cannot
        # collect from costs no connection to discover.
        resolved = self._resolve_device_driver(device)
        if resolved is None:
            return
        driver_class, self._current_driver_name = resolved

        try:
            connection_ips = get_connection_ips(
                self._current_device,
                self.plan.connection_target,
            )
        except ValueError:
            self._log_warning("Device has no usable IP address configured. Skipping.")
            self._skip_device(DeviceSkipReasons.NO_IP)
            return

        self._dial_started = monotonic()
        connected = False
        auth_detail = ""
        connection_detail = ""
        for ip, label in connection_ips:
            self._log_info(f"Connecting via {label} IP `{ip}`")
            try:
                with self._open_napalm_session(driver_class, ip) as driver:
                    collect(driver)
                connected = True
                break
            except ConnectAuthError as exc:
                # A subclass of ConnectionException, caught first so the one
                # failure a reviewer can act on directly is recorded as
                # itself rather than as silence on the wire.
                auth_detail = str(exc.__cause__ or exc)
                self._log_warning(f"Authentication failed via {label} IP `{ip}`: {auth_detail}")
            except ConnectionException as exc:
                connection_detail = str(exc.__cause__ or exc)
                self._log_warning(f"Connection failed via {label} IP `{ip}`: {connection_detail}")

        if not connected:
            self._log_failure("All connection attempts failed.")
            if auth_detail:
                self._skip_device(DeviceSkipReasons.AUTH_FAILED, auth_detail)
            else:
                self._skip_device(DeviceSkipReasons.UNREACHABLE, connection_detail)

    def _collect_isolated(self, device, collect):
        """Run one device's pass so that its failure stays its own.

        Returns the seconds the device was dialed for, or None when it never
        was. An unexpected error -- a payload shape no collector foresaw, a
        write NetBox refused, a driver exception NAPALM does not translate --
        says nothing about the devices still to come, so it becomes this
        device's outcome and the run moves on. The traceback goes to the
        application log, because the same path also catches plain defects.

        The job timeout is the exception to that: it speaks for the whole
        run and is raised only once, so swallowing it would leave the
        remaining devices with no limit at all.
        """
        self._dial_started = None
        try:
            self._collect_one_device(device, collect)
        except BaseTimeoutException:
            raise
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            logger.exception("Collection from device %s failed unexpectedly", device)
            self._log_failure(f"Collection failed unexpectedly: {detail}")
            self._skip_device(DeviceSkipReasons.ERROR, detail)
        if self._dial_started is None:
            return None
        return round(monotonic() - self._dial_started, 3)

    def execute(self):
        """Execute the collection job."""
        from netbox_facts.models.facts_report import FactsReport

        self._skipped_devices = {}
        self._device_count = 0
        self._device_outcomes = []

        # Create a report for this run
        self._report = FactsReport.objects.create(
            collection_plan=self.plan,
            status=ReportStatusChoices.STATUS_PENDING,
        )

        try:
            # Resolve the collection method up front so an unknown collector
            # type surfaces as NotImplementedError without hiding genuine
            # AttributeErrors raised while a collector runs.
            collect = getattr(self, self._collector_type, None)
            if collect is None:
                raise NotImplementedError(f"Collector type '{self._collector_type}' is not implemented.")
            for device in self._devices:
                self._current_device = device
                self._log_prefix = get_absolute_url_markdown(device, bold=True)
                self._device_count += 1
                self._device_skip_reason = None
                self._device_skip_detail = ""

                self._log_info(
                    f"Starting {self.plan.get_collector_type_display()} collection"  # type: ignore
                )

                # How many entries this device's pass produced is the
                # difference it made to the report, which is counted here
                # rather than by the entry recorder: an entry may name a
                # device other than the one being collected from.
                entries_before = self._report.entries.count()
                duration = self._collect_isolated(device, collect)
                self._device_outcomes.append(
                    self._build_device_outcome(
                        device,
                        duration,
                        self._report.entries.count() - entries_before,
                    )
                )

            self._log_run_summary()
        except Exception as exc:
            # Safety net for what is not one device's failure: the job
            # timeout, or a database that stopped answering. The devices
            # already accounted for are still written: a run that ended on its
            # fortieth device should not lose what the first thirty-nine said.
            self._finalize_report(ReportStatusChoices.STATUS_FAILED, str(exc))
            raise
        else:
            if self._device_count and not self._collected_count():
                # No device the run attempted was collected to the end. Saying
                # so is the whole point: a report that sits Pending with no entries reads as
                # a clean run, and a plan that reaches none of its scope
                # would stay invisible until someone read the job log.
                self._finalize_report(
                    ReportStatusChoices.STATUS_FAILED,
                    self._nothing_collected_message(),
                )
            elif self._should_apply() and not self._report.entries.exists():
                # A run that writes as it goes and found nothing to write
                # leaves nothing to review; the entries alone would call
                # the empty report Pending.
                self._finalize_report(ReportStatusChoices.STATUS_APPLIED)
            else:
                # The mode does not decide this: a direct-apply run leaves
                # some entries pending on purpose, a missing VRF for one,
                # and those still need a reviewer.
                self._finalize_report()
            # Announce the finished report once, after its counts and final
            # status are persisted, so event rules see what a reviewer would.
            enqueue_report_ready(self._report)

    def _log_debug(self, message):
        """Log a message at DEBUG level."""
        self.plan.log_debug(f"{self._log_prefix} {message}".strip())

    def _napalm_rpc(self, call, label, *args, **kwargs):
        """Execute a NAPALM RPC call with standard error handling.

        Returns the call result, or None if the call failed. Generator
        results are materialized here because generator getters only run
        their RPC at iteration time; without this, iteration-time errors
        would escape the callers and abort the whole run.
        """
        try:
            result = call(*args, **kwargs)
            if isinstance(result, GeneratorType):
                result = list(result)
            return result
        except (CommandErrorException, CommandTimeoutException, ConnectionException) as exc:
            self._log_failure(f"Failed to retrieve {label}: {exc}")
            return None
        except NotImplementedError:
            self._log_info(f"Driver does not support {label}, skipping.")
            return None

    def _log_success(self, message):
        """Log a message at SUCCESS level."""
        self.plan.log_success(f"{self._log_prefix} {message}".strip())

    def _log_info(self, message):
        """Log a message at INFO level."""
        self.plan.log_info(f"{self._log_prefix} {message}".strip())

    def _log_warning(self, message):
        """Log a message at WARNING level."""
        self.plan.log_warning(f"{self._log_prefix} {message}".strip())

    def _log_failure(self, message):
        """Log a message at ERROR level."""
        self.plan.log_failure(f"{self._log_prefix} {message}".strip())
