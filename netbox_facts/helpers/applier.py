"""Entry lifecycle logic (apply, skip, retry, un-skip, rediff) for FactsReport entries."""

import ipaddress
import logging

from dcim.models.device_components import Interface, InventoryItem, ModuleBay
from dcim.models.devices import Device
from dcim.models.modules import ModuleType
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from extras.choices import JournalEntryKindChoices
from extras.models.models import JournalEntry
from ipam.models.ip import Prefix
from ipam.models.vrfs import VRF
from rest_framework.exceptions import ValidationError as DRFValidationError

from netbox_facts.choices import (
    REVIEW_REPORT_STATUSES,
    CollectionTypeChoices,
    EntryActionChoices,
    EntryKindChoices,
    EntryStatusChoices,
    ReportStatusChoices,
)
from netbox_facts.constants import AUTO_D_TAG_SLUG
from netbox_facts.helpers.current_state import snapshot_entry
from netbox_facts.helpers.interface_ips import assign_interface_ip, device_ip_record, plan_interface_ip
from netbox_facts.helpers.netbox import (
    claim_device_interface,
    connected_prefix_length,
    create_inventory_item,
    create_module,
    find_inventory_item,
    get_discovery_tag,
    get_or_create_host_ip,
    get_or_create_interface,
    get_or_create_ip,
    get_or_create_mac,
    has_unowned_descendants,
    owned_inventory_items,
    resolve_device_by_name,
    resolve_vrf,
    resolve_vrf_or_fail,
    unlink_stale_neighbor_ip,
    update_or_replace_module,
)
from netbox_facts.helpers.orphans import release_orphan_candidates
from netbox_facts.models.mac import MACAddress

logger = logging.getLogger("netbox_facts")

NO_RIR_MESSAGE = "No RIR exists in NetBox; cannot create ASN {as_number}"

ERROR_TYPE_VALIDATION = "validation"
ERROR_TYPE_ERROR = "error"
ERROR_KEY_ALL = "__all__"
ERROR_TYPE_KEY = "error_type"


def apply_entries(report, entry_pks):
    """
    Apply selected pending entries in a report.
    Dispatches to per-collector-type handlers.
    Returns (applied_count, failed_count).
    """
    entries = report.entries.pending().filter(pk__in=entry_pks)
    applied = 0
    failed = 0
    now = timezone.now()

    with transaction.atomic():
        for entry in entries:
            handler = APPLY_HANDLERS.get(entry.collector_type)
            if handler is None:
                _mark_entry_failed(
                    entry,
                    ValueError(f"No apply handler for collector type '{entry.collector_type}'"),
                )
                failed += 1
                continue

            entry.status = EntryStatusChoices.STATUS_APPLYING
            entry.save(update_fields=["status"])

            # Read before the handler runs: the stale handlers repoint an
            # entry's generic key at the device once they are done with
            # the object, and this is the last moment the entry still
            # names what the run found missing.
            orphan_ref = _orphan_object_ref(entry)

            try:
                with transaction.atomic():
                    handler(entry, now)
                    if orphan_ref is not None:
                        release_orphan_candidates(*orphan_ref)
                    entry.save(update_fields=[*_mark_entry_applied(entry, now), "object_type", "object_id"])
                applied += 1
            except Exception as exc:
                _mark_entry_failed(entry, exc)
                failed += 1
                logger.warning("Failed to apply entry %s: %s", entry.pk, exc)

        update_report_status(report)
    return applied, failed


def _orphan_object_ref(entry):
    """Return the generic key a stale entry's grace rows are filed under.

    None for anything but a stale entry, and for a stale entry that names
    no object: only a removal settles an absence, and only a key can find
    the rows that were tracking it. Applying the entry is the reviewer
    acting on the absence the grace period was waiting out, so whatever
    the sweep recorded about it stops being pending.
    """
    if entry.action != EntryActionChoices.ACTION_STALE:
        return None
    if entry.object_type_id is None or entry.object_id is None:
        return None
    return entry.object_type_id, entry.object_id


def build_apply_error(exc):
    """Structure an apply failure so a reviewer can see what NetBox rejected.

    Validation failures keep their field addressing ({field: [messages]});
    anything else -- an unreachable device, a missing dependency -- is
    addressed to the entry as a whole under __all__. The error_type key
    tells the two apart.
    """
    if isinstance(exc, DjangoValidationError):
        messages = exc.message_dict if hasattr(exc, "error_dict") else {ERROR_KEY_ALL: exc.messages}
    elif isinstance(exc, DRFValidationError):
        detail = exc.detail
        messages = detail if isinstance(detail, dict) else {ERROR_KEY_ALL: detail}
    else:
        return {ERROR_TYPE_KEY: ERROR_TYPE_ERROR, ERROR_KEY_ALL: [str(exc)[:1000]]}

    structured = {field: normalize_error_messages(value) for field, value in messages.items()}
    return {ERROR_TYPE_KEY: ERROR_TYPE_VALIDATION, **structured}


def normalize_error_messages(value):
    """Normalize one field's messages to a list of plain strings.

    Public because the display side normalizes the same way when reading
    a stored payload back.
    """
    if isinstance(value, (list, tuple)):
        return [str(message) for message in value]
    return [str(value)]


def _error_summary(apply_error):
    """Flatten a structured apply error into a single log/detail line."""
    parts = []
    for field, messages in apply_error.items():
        if field == ERROR_TYPE_KEY:
            continue
        prefix = "" if field == ERROR_KEY_ALL else f"{field}: "
        parts.extend(f"{prefix}{message}" for message in messages)
    return "; ".join(parts)[:1000]


def _mark_entry_applied(entry, now):
    """Set the fields that describe a resolved entry, and name them.

    What "applied" looks like -- the status, the stamp, and no failure
    left over -- is decided here for both callers that reach it: the apply
    that wrote the change, and the rediff that found NetBox already
    holding it. The field names come back rather than being saved, so a
    caller can add the fields it set itself and save once.
    """
    entry.status = EntryStatusChoices.STATUS_APPLIED
    entry.applied_at = now
    entry.error_message = ""
    entry.apply_error = None
    return ["status", "applied_at", "error_message", "apply_error"]


def _mark_entry_failed(entry, exc):
    """Record a failed apply: a summary line plus the structured error."""
    entry.apply_error = build_apply_error(exc)
    entry.status = EntryStatusChoices.STATUS_FAILED
    entry.error_message = _error_summary(entry.apply_error)
    entry.save(update_fields=["status", "error_message", "apply_error"])


def _transition_entries(report, entry_pks, from_status, to_status, **reset_fields):
    """Move selected entries of a report from one status to another.

    Every transition is scoped the same two ways -- the report that owns
    the entries, and the status the transition is allowed to start from --
    so entries in another status, and entries belonging to another report,
    are ignored rather than moved. Extra keyword arguments reset fields
    that belong to the status being left behind. Returns the number of
    entries moved.
    """
    return report.entries.for_status(from_status).filter(pk__in=entry_pks).update(status=to_status, **reset_fields)


def skip_entries(report, entry_pks):
    """Bulk-skip selected pending entries."""
    count = _transition_entries(
        report,
        entry_pks,
        EntryStatusChoices.STATUS_PENDING,
        EntryStatusChoices.STATUS_SKIPPED,
    )
    update_report_status(report)
    return count


def retry_entries(report, entry_pks):
    """Return selected failed entries to pending and re-apply them.

    A failed entry is a dead end otherwise: the apply path is pending-only
    by design, so retrying has to clear the previous failure and put the
    entry back in the pending state the applier accepts. The re-apply is
    immediate because the reviewer asking for a retry is asking for the
    outcome, not for the entry to reappear on the pending tab.

    Entries that did not fail, and entries belonging to another report,
    are ignored. Returns (applied_count, failed_count).
    """
    # The PKs are resolved before the transition because the apply path
    # that follows can no longer recognize these entries by status.
    failed_pks = list(
        report.entries.for_status(EntryStatusChoices.STATUS_FAILED)
        .filter(pk__in=entry_pks)
        .values_list("pk", flat=True)
    )
    if not failed_pks:
        return 0, 0

    _transition_entries(
        report,
        failed_pks,
        EntryStatusChoices.STATUS_FAILED,
        EntryStatusChoices.STATUS_PENDING,
        error_message="",
        apply_error=None,
    )
    return apply_entries(report, failed_pks)


def rediff_entries(report, entry_pks):
    """Re-analyze selected pending entries against current NetBox state.

    A pending entry holds the device's report and the NetBox state of the
    moment it was detected. Between then and the review, NetBox may have
    moved: somebody set the serial by hand, created the interface,
    assigned the address. This re-reads only the NetBox side -- no device
    is contacted, because the device's report is already stored -- and
    updates the comparison a reviewer is about to act on.

    An entry NetBox already satisfies is recorded as applied: there is
    nothing left for the apply handler to write, its own apply of such an
    entry ends in exactly that status, and leaving it pending would keep a
    no-op in the review queue forever. The entry's action is left alone --
    it still records what the run found -- and so is its change hash,
    which identifies what the device reported rather than what NetBox
    holds.

    Entries whose kind cannot be re-read without the device are left
    untouched and counted separately. Returns
    (resolved_count, refreshed_count, unsupported_count).
    """
    resolved = 0
    refreshed = 0
    unsupported = 0
    now = timezone.now()

    for entry in report.entries.pending().filter(pk__in=entry_pks):
        orphan_ref = _orphan_object_ref(entry)
        state = snapshot_entry(entry)
        if state is None:
            unsupported += 1
            continue

        entry.current_values = state.values
        update_fields = ["current_values"]
        if state.instance is not None:
            set_entry_object(entry, state.instance)
            update_fields += ["object_type", "object_id"]
        if state.resolved:
            update_fields += _mark_entry_applied(entry, now)
            # A removal is resolved only by the object being gone, which
            # settles the absence as surely as applying the entry would
            # have: whatever the grace period was tracking no longer
            # exists to be tracked.
            if orphan_ref is not None:
                release_orphan_candidates(*orphan_ref)
            resolved += 1
        else:
            refreshed += 1
        entry.save(update_fields=update_fields)

    if resolved:
        update_report_status(report)
    return resolved, refreshed, unsupported


def unskip_entries(report, entry_pks):
    """Return selected skipped entries to pending, without applying them.

    Un-skipping is a reconsideration, not an approval: the entry goes back
    on the pending tab so the reviewer can look at it again and decide.

    Entries in any other status, and entries belonging to another report,
    are ignored. Returns the number of entries returned to pending.
    """
    count = _transition_entries(
        report,
        entry_pks,
        EntryStatusChoices.STATUS_SKIPPED,
        EntryStatusChoices.STATUS_PENDING,
    )
    update_report_status(report)
    return count


def _review_status(statuses):
    """Return the status of a report that still holds undecided entries.

    REVIEW_REPORT_STATUSES names the pair in review order -- untouched while
    nothing has been decided, then half-decided once something has -- and
    taking both from there is what keeps this transition and the review
    backlog the dashboard counts and links describing one set of statuses.
    """
    untouched, half_decided = REVIEW_REPORT_STATUSES
    return untouched if statuses <= {EntryStatusChoices.STATUS_PENDING} else half_decided


def update_report_status(report):
    """Recompute report status from entry status distribution.

    Public because a collection run closes its report through here too, so
    a report reads the same whether its entries were applied during the run
    or during a review.
    """
    report.update_summary()

    statuses = set(report.entries.values_list("status", flat=True).distinct())

    if not statuses or EntryStatusChoices.STATUS_PENDING in statuses:
        # Still under review. completed_at is deliberately left as it stands:
        # a report reopened by an un-skip keeps the completion it recorded.
        report.status = _review_status(statuses)
    elif statuses == {EntryStatusChoices.STATUS_FAILED}:
        report.status = ReportStatusChoices.STATUS_FAILED
        report.completed_at = timezone.now()
    else:
        # Every entry resolved: applied, skipped, or a mix that includes a
        # failure. Anything applied makes the report an applied one.
        if EntryStatusChoices.STATUS_APPLIED in statuses:
            report.status = ReportStatusChoices.STATUS_APPLIED
        else:
            report.status = ReportStatusChoices.STATUS_COMPLETED
        report.completed_at = timezone.now()

    report.save(update_fields=["status", "completed_at"])


def set_entry_object(entry, obj):
    """Set the GenericFK on an entry from an object instance.

    Public because the rediff path points an entry at the object it found
    the same way an apply points one at the object it wrote.
    """
    if obj and hasattr(obj, "pk") and obj.pk:
        entry.object_type = ContentType.objects.get_for_model(obj)
        entry.object_id = obj.pk


def validate_as_number(as_number):
    """Return a reported AS number as an int, raising ValueError if it is not one.

    Drivers fill the field with 0 when the device did not report it, and
    get_or_create() saves without running the field's validators, so the
    range is checked before a number is looked up or written.
    """
    from ipam.models import ASN

    try:
        return ASN._meta.get_field("asn").clean(as_number, None)
    except DjangoValidationError as exc:
        raise ValueError(f"Invalid AS number {as_number}") from exc


def get_or_create_asn(as_number):
    """Get or create an ipam ASN, returning None when it cannot be created.

    ipam.ASN.rir is a non-nullable foreign key, so creating an ASN requires
    at least one RIR in NetBox. When the ASN does not already exist and no
    RIR is available, return None instead of letting the insert fail with an
    IntegrityError; callers decide whether a missing ASN is a warning or an
    error. Raises ValueError for a number that is not a valid AS.
    """
    from ipam.models import ASN, RIR

    as_number = validate_as_number(as_number)
    nb_asn = ASN.objects.filter(asn=as_number).first()
    if nb_asn is not None:
        return nb_asn
    rir = RIR.objects.first()
    if rir is None:
        return None
    nb_asn, _ = ASN.objects.get_or_create(asn=as_number, defaults={"rir": rir})
    return nb_asn


def get_or_create_remote_asn(as_number, warn):
    """Get or create a BGP peer's ASN, or warn and return None.

    The peer is worth recording without its ASN, so neither an invalid
    number nor a missing RIR is an error here. ``warn`` takes the message.
    """
    try:
        nb_asn = get_or_create_asn(as_number)
    except ValueError as exc:
        warn(str(exc))
        return None
    if nb_asn is None:
        warn(NO_RIR_MESSAGE.format(as_number=as_number))
    return nb_asn


def find_bgp_router(device, as_number):
    """Return the device's netbox-routing BGPRouter in an AS, or None.

    None means one can be created. netbox-routing allows a device a single
    unnamed router, so one in another AS blocks that: ValueError is raised,
    since only the owner of that router can tell which AS is right.
    """
    from netbox_routing.models import BGPRouter

    as_number = validate_as_number(as_number)
    routers = BGPRouter.objects.filter(
        assigned_object_type=ContentType.objects.get_for_model(device),
        assigned_object_id=device.pk,
    )
    router = routers.filter(asn__asn=as_number).first()
    if router is None:
        unnamed = routers.filter(name__isnull=True).first()
        if unnamed is not None:
            raise ValueError(
                f"{device} already has an unnamed BGPRouter ({unnamed}); correct, name or delete it "
                f"before adding one in AS{as_number}"
            )
    return router


@transaction.atomic
def get_or_create_bgp_router(device, as_number):
    """Get or create the device's BGPRouter in an AS, tagged if created.

    Returns (BGPRouter, bool). Raises ValueError when the AS number is
    invalid, no RIR exists to create its ASN under, or another router is
    in the way.
    """
    from netbox_routing.models import BGPRouter

    router = find_bgp_router(device, as_number)
    if router is not None:
        return router, False
    asn_obj = get_or_create_asn(as_number)
    if asn_obj is None:
        raise ValueError(NO_RIR_MESSAGE.format(as_number=as_number))
    router = BGPRouter.objects.create(assigned_object=device, asn=asn_obj)
    router.tags.add(get_discovery_tag())
    return router, True


@transaction.atomic
def get_or_create_bgp_scope(router, vrf):
    """Get or create a router's BGPScope for a VRF, tagged if created.

    Returns (BGPScope, bool).
    """
    from netbox_routing.models import BGPScope

    scope, created = BGPScope.objects.get_or_create(router=router, vrf=vrf)
    if created:
        scope.tags.add(get_discovery_tag())
    return scope, created


def find_bgp_peer(scope, nb_ip):
    """Return the BGPPeer for an address in a scope, or None.

    netbox-routing before 1.0 also keys peers on their name, so one a user
    named can sit beside the unnamed one a run created. Any of them
    documents the session; the unnamed one is preferred.
    """
    from netbox_routing.models import BGPPeer

    return BGPPeer.objects.filter(scope=scope, peer=nb_ip).order_by(F("name").asc(nulls_first=True), "pk").first()


@transaction.atomic
def get_or_create_bgp_peer(scope, nb_ip, remote_asn):
    """Get or create the BGPPeer for an address in a scope, tagged if created.

    Returns (BGPPeer, bool).
    """
    from netbox_routing.models import BGPPeer

    peer = find_bgp_peer(scope, nb_ip)
    if peer is not None:
        return peer, False
    peer = BGPPeer.objects.create(scope=scope, peer=nb_ip, remote_as=remote_asn)
    peer.tags.add(get_discovery_tag())
    return peer, True


# --- Per-collector apply handlers ---


def _apply_arp_entry(entry, now):
    """Apply an ARP/NDP-discovered entry.

    The collector creates two entries per ARP/NDP hit, one of kind
    mac_address and one of kind ip_address. Each entry only creates or links
    to its own object type. A stale entry only ever concerns an address.
    """
    if entry.action == EntryActionChoices.ACTION_STALE:
        _apply_stale_neighbor_ip(entry, now)
        return

    dv = entry.detected_values
    mac_addr = dv.get("mac", "")
    ip_str = dv.get("ip", "")

    if entry.entry_kind == EntryKindChoices.KIND_MAC_ADDRESS:
        # MAC entry: create/update MAC and link to interface
        if not mac_addr:
            return
        netbox_mac, created = get_or_create_mac(mac_addr)
        netbox_mac.last_seen = now
        netbox_mac.save()

        iface_name = dv.get("interface", "")
        if iface_name:
            try:
                nb_iface = entry.device.vc_interfaces().get(name=iface_name)
                netbox_mac.interfaces.add(nb_iface)
            except Interface.DoesNotExist:
                logger.warning(
                    "Interface %s not found on device %s for ARP entry %s", iface_name, entry.device, entry.pk
                )
        set_entry_object(entry, netbox_mac)
    else:
        # IP entry: create/update IP and associate with MAC
        if not ip_str:
            return

        vrf = resolve_vrf_or_fail(dv.get("vrf"))

        nb_ip, created = get_or_create_ip(
            ip_str,
            vrf=vrf,
            description=f"Automatically discovered on {now}",
        )

        # Associate IP with MAC if both exist
        if mac_addr:
            netbox_mac, _ = MACAddress.objects.get_or_create(mac_address=mac_addr)
            netbox_mac.ip_addresses.add(nb_ip)
        set_entry_object(entry, nb_ip)


def _apply_stale_neighbor_ip(entry, now):
    """Unlink a stale auto-discovered address from the device's MACs."""
    nb_ip = entry.object
    if nb_ip is None:
        logger.warning("IP %s not found for stale entry %s", entry.current_values.get("ip"), entry.pk)
        return
    if not nb_ip.tags.filter(slug=AUTO_D_TAG_SLUG).exists():
        raise ValueError(f"IP {nb_ip} is not automatically discovered (any more); leaving it alone")
    unlink_stale_neighbor_ip(entry.device, nb_ip, entry.get_collector_type_display(), now)


def _apply_ndp_entry(entry, now):
    """Apply an NDP entry (same logic as ARP)."""
    _apply_arp_entry(entry, now)


def _apply_inventory_entry(entry, now):
    """Apply an inventory entry (serial number update, InventoryItem, or Module)."""
    if entry.entry_kind == EntryKindChoices.KIND_MODULE:
        if entry.action == EntryActionChoices.ACTION_STALE:
            _apply_stale_module(entry)
        else:
            _apply_module(entry)
        return

    if entry.entry_kind == EntryKindChoices.KIND_INVENTORY_ITEM:
        if entry.action == EntryActionChoices.ACTION_STALE:
            _apply_stale_inventory_item(entry)
        else:
            _apply_inventory_item(entry)
        return

    # Legacy device serial update
    dv = entry.detected_values
    new_serial = dv.get("serial_number", "")

    if new_serial and entry.action == EntryActionChoices.ACTION_CHANGED:
        Device.objects.filter(pk=entry.device.pk).update(serial=new_serial)
        entry.device.refresh_from_db()

    set_entry_object(entry, entry.device)


def _apply_inventory_item(entry):
    """Apply a chassis InventoryItem entry (NEW or CHANGED)."""
    dv = entry.detected_values
    name = dv.get("name", "")
    parent_name = dv.get("parent_name")
    serial = dv.get("serial", "")
    part_id = dv.get("part_id", "")
    description = dv.get("description", "")

    # Resolve parent InventoryItem if this is a sub-module
    parent = find_inventory_item(entry.device, parent_name) if parent_name else None

    item = find_inventory_item(entry.device, name)
    if item is None:
        item = create_inventory_item(entry.device, name, parent, serial, part_id, description)
    elif entry.action == EntryActionChoices.ACTION_CHANGED:
        differs = (item.serial, item.part_id, item.description) != (serial, part_id, description)
        if differs and not owned_inventory_items(entry.device).filter(pk=item.pk).exists():
            raise ValueError(f"InventoryItem {name} is not managed by this plugin; not changing it")
        item.serial = serial
        item.part_id = part_id
        item.description = description
        item.save(update_fields=["serial", "part_id", "description"])

    set_entry_object(entry, item)


def _apply_stale_inventory_item(entry):
    """Delete a stale InventoryItem the plugin owns."""
    cv = entry.current_values
    name = cv.get("name", "")
    item = owned_inventory_items(entry.device).filter(name=name).first()
    if item is not None:
        if has_unowned_descendants(item):
            raise ValueError(f"InventoryItem {name} has child items this plugin does not manage; not deleting it")
        item.delete()
    elif InventoryItem.objects.filter(device=entry.device, name=name).exists():
        raise ValueError(f"InventoryItem {name} is not managed by this plugin; not deleting it")
    else:
        logger.warning("InventoryItem %s not found for stale entry %s", name, entry.pk)
    set_entry_object(entry, entry.device)


def _apply_module(entry):
    """Apply a chassis Module entry (NEW, CHANGED or CONFIRMED).

    A CONFIRMED entry means the bay already holds the detected module, so
    applying it writes nothing: the entry just points at the installed
    Module, like an already-satisfied inventory item.
    """
    dv = entry.detected_values
    module_bay_id = dv.get("module_bay_id")
    module_type_id = dv.get("module_type_id")
    serial = dv.get("serial", "")

    bay = ModuleBay.objects.get(pk=module_bay_id)
    mod_type = ModuleType.objects.get(pk=module_type_id)

    if entry.action == EntryActionChoices.ACTION_NEW:
        mod = create_module(entry.device, bay, mod_type, serial)
    elif entry.action == EntryActionChoices.ACTION_CHANGED:
        mod = getattr(bay, "installed_module", None)
        if mod is None:
            raise ValueError(f"No installed module in bay {bay.name} to update")
        mod = update_or_replace_module(entry.device, bay, mod, mod_type, serial)
    else:
        mod = getattr(bay, "installed_module", None)
        if mod is None:
            raise ValueError(f"No installed module in bay {bay.name} for a {entry.action} entry")

    set_entry_object(entry, mod)


def _apply_stale_module(entry):
    """Delete a stale auto-discovered Module."""
    cv = entry.current_values
    module_bay_id = cv.get("module_bay_id")

    try:
        bay = ModuleBay.objects.get(pk=module_bay_id)
        mod = getattr(bay, "installed_module", None)
    except ModuleBay.DoesNotExist:
        logger.warning("ModuleBay %s not found for stale module entry %s", module_bay_id, entry.pk)
        set_entry_object(entry, entry.device)
        return

    if mod is not None and mod.tags.filter(slug=AUTO_D_TAG_SLUG).exists():
        mod.delete()

    set_entry_object(entry, entry.device)


def _apply_interfaces_entry(entry, now):
    """Apply an interface entry (MAC, LAG membership, IP address, VRF, or stale IP)."""
    dv = entry.detected_values

    if entry.entry_kind == EntryKindChoices.KIND_VRF:
        _apply_vrf_entry(entry)
    elif entry.action == EntryActionChoices.ACTION_STALE:
        _apply_stale_interfaces_ip(entry)
    elif entry.entry_kind == EntryKindChoices.KIND_LAG:
        _apply_interfaces_lag(entry, dv)
    elif entry.entry_kind == EntryKindChoices.KIND_IP_ADDRESS:
        _apply_interfaces_ip(entry, dv, now)
    else:
        _apply_interfaces_mac(entry, dv, now)


def _reported_interface(entry, name):
    """Return the interface an entry refers to, creating it if missing.

    A LAG or address entry names an interface without describing it. The
    report usually holds the entry that does, and entries can be applied
    in any order, so a missing interface is created from that description.
    """
    try:
        return entry.device.vc_interfaces().get(name=name)
    except Interface.DoesNotExist:
        pass

    reported = entry.report.entries.filter(
        device=entry.device,
        entry_kind__in=(EntryKindChoices.KIND_INTERFACE, EntryKindChoices.KIND_INTERFACE_MAC),
        detected_values__interface=name,
    ).first()
    nb_iface, _ = get_or_create_interface(entry.device, name, reported and reported.detected_values)
    return nb_iface


def _apply_interfaces_mac(entry, dv, now):
    """Apply an interface MAC entry, creating the interface if missing."""
    mac_addr = dv.get("mac_address", "")
    iface_name = dv.get("interface", "")

    nb_iface = None
    if iface_name:
        nb_iface, _ = get_or_create_interface(entry.device, iface_name, dv)

    if not mac_addr:
        # MAC-less interface entry (detect-only run against a missing
        # interface, or a logical carrier): creating the interface is
        # the whole change.
        if nb_iface is not None:
            set_entry_object(entry, nb_iface)
        return

    netbox_mac, created = get_or_create_mac(mac_addr)

    # Only a changed entry told the reviewer that the MAC leaves another
    # interface. Under any other action a holder found here is one of several
    # interfaces sharing the MAC, or newer than the entry, and keeps it.
    unclaimed = netbox_mac.device_interface_id is None
    if nb_iface is not None and (unclaimed or entry.action == EntryActionChoices.ACTION_CHANGED):
        claim_device_interface(netbox_mac, nb_iface)

    netbox_mac.discovery_method = CollectionTypeChoices.TYPE_INTERFACES
    netbox_mac.last_seen = now
    netbox_mac.save()
    set_entry_object(entry, netbox_mac)


def _apply_interfaces_lag(entry, dv):
    """Apply a LAG membership entry."""
    iface_name = dv["interface"]
    ae_name = dv["lag_parent"]
    nb_iface = _reported_interface(entry, iface_name)
    ae_iface = _reported_interface(entry, ae_name)
    nb_iface.lag = ae_iface
    nb_iface.save()
    set_entry_object(entry, nb_iface)


def _apply_interfaces_ip(entry, dv, now):
    """Apply an IP address assignment entry."""
    cidr = dv["ip_address"]
    li_name = dv["logical_interface"]
    vrf_name = dv.get("vrf")
    prefix_str = dv.get("prefix")

    vrf = resolve_vrf_or_fail(vrf_name)

    nb_li = _reported_interface(entry, li_name)

    # Create prefix if non-host-route
    if prefix_str:
        net = ipaddress.ip_network(prefix_str, strict=False)
        if net.num_addresses > 1:
            nb_prefix, prefix_created = Prefix.objects.get_or_create(
                prefix=prefix_str,
                vrf=vrf,
                defaults={
                    "description": f"Discovered on {entry.device} ({now.date()})",
                },
            )
            if prefix_created:
                nb_prefix.tags.add(get_discovery_tag())

    ip_plan = plan_interface_ip(entry.device, nb_li, cidr, vrf)
    nb_ip, _ = assign_interface_ip(
        ip_plan, nb_li, cidr, vrf, description=f"Discovered on {entry.device} ({now.date()})"
    )
    set_entry_object(entry, nb_ip)


def _apply_stale_interfaces_ip(entry):
    """Unassign a stale auto-discovered IP address."""
    cv = entry.current_values
    cidr = cv.get("ip_address", "")
    vrf_name = cv.get("vrf")

    vrf = None
    if vrf_name:
        try:
            vrf = resolve_vrf(vrf_name)
        except VRF.DoesNotExist:
            logger.warning("VRF %s not found for stale IP entry %s", vrf_name, entry.pk)

    nb_ip = device_ip_record(entry.device, cidr, vrf, preferred_pk=entry.object_id)
    if nb_ip is None:
        logger.warning("IP %s not found on %s for stale entry %s", cidr, entry.device, entry.pk)
        return

    if not nb_ip.tags.filter(slug=AUTO_D_TAG_SLUG).exists():
        return

    nb_ip.assigned_object = None
    nb_ip.save()
    set_entry_object(entry, nb_ip)


def _apply_lldp_entry(entry, now):
    """Apply an LLDP cable entry."""
    from dcim.choices import LinkStatusChoices
    from dcim.models.cables import Cable

    dv = entry.detected_values
    local_iface_name = dv.get("local_interface", "")
    remote_device_name = dv.get("remote_device", "")
    remote_iface_name = dv.get("remote_interface", "")

    if not all([local_iface_name, remote_device_name, remote_iface_name]):
        raise ValueError("Missing LLDP entry data")

    local_iface = entry.device.vc_interfaces().get(name=local_iface_name)
    remote_device = resolve_device_by_name(remote_device_name)
    remote_iface = remote_device.vc_interfaces().get(name=remote_iface_name)

    # Both ends of a link report it, so the cable may already be there from
    # the other end's entry. Only a cable to somewhere else is a conflict.
    if remote_iface in local_iface.link_peers:
        set_entry_object(entry, local_iface.cable)
        return
    if local_iface.cable_id is not None or remote_iface.cable_id is not None:
        raise ValueError("Interface already has a cable")

    cable = Cable(
        a_terminations=[local_iface],
        b_terminations=[remote_iface],
        status=LinkStatusChoices.STATUS_CONNECTED,
    )
    cable.full_clean()
    cable.save()
    cable.tags.add(get_discovery_tag())
    set_entry_object(entry, cable)


def _apply_ethernet_switching_entry(entry, now):
    """Apply an ethernet switching MAC entry."""
    dv = entry.detected_values
    mac_addr = dv.get("mac", "")
    iface_name = dv.get("interface", "")

    if not mac_addr:
        return

    netbox_mac, created = get_or_create_mac(mac_addr)

    if iface_name:
        try:
            nb_iface = entry.device.vc_interfaces().get(name=iface_name)
            netbox_mac.interfaces.add(nb_iface)
        except Interface.DoesNotExist:
            logger.warning(
                "Interface %s not found on device %s for ethernet switching entry %s",
                iface_name,
                entry.device,
                entry.pk,
            )

    netbox_mac.discovery_method = CollectionTypeChoices.TYPE_L2
    netbox_mac.last_seen = now
    netbox_mac.save()
    set_entry_object(entry, netbox_mac)


def _apply_vrf_entry(entry):
    """Apply a missing-VRF entry by creating the VRF."""
    name = entry.detected_values.get("name", "")
    if not name:
        raise ValueError("VRF entry has no name")
    vrf, created = VRF.objects.get_or_create(name=name)
    set_entry_object(entry, vrf)


def _apply_bgp_entry(entry, now):
    """Apply a BGP peer IP/ASN entry."""
    if entry.entry_kind == EntryKindChoices.KIND_VRF:
        return _apply_vrf_entry(entry)
    if entry.entry_kind == EntryKindChoices.KIND_BGP_ROUTER:
        return _apply_bgp_router_entry(entry)
    if entry.entry_kind == EntryKindChoices.KIND_BGP_SCOPE:
        return _apply_bgp_scope_entry(entry)
    if entry.entry_kind == EntryKindChoices.KIND_BGP_PEER:
        return _apply_bgp_peer_routing_entry(entry)

    dv = entry.detected_values
    remote_address = dv.get("remote_address", "")
    as_number = dv.get("remote_as")
    vrf_name = dv.get("vrf")

    if not remote_address:
        return

    nb_vrf = resolve_vrf_or_fail(vrf_name)

    nb_ip, created = get_or_create_host_ip(
        remote_address,
        vrf=nb_vrf,
        description=f"BGP peer AS{as_number} discovered on {now}",
    )

    if as_number is not None:
        get_or_create_remote_asn(as_number, lambda message: logger.warning("%s (BGP entry %s)", message, entry.pk))

    set_entry_object(entry, nb_ip)


def _apply_ospf_entry(entry, now):
    """Apply an OSPF neighbor IP entry."""
    dv = entry.detected_values
    address = dv.get("address", "")

    if not address:
        return

    ip_obj, created = get_or_create_host_ip(
        address,
        prefix_length=connected_prefix_length(entry.device, dv.get("interface", ""), address),
        description=(
            f"OSPF neighbor (Router ID: {dv.get('router_id', '')}) discovered on {entry.device} ({now.date()})"
        ),
    )
    set_entry_object(entry, ip_obj)


def _apply_evpn_entry(entry, now):
    """Apply an EVPN MAC entry."""
    dv = entry.detected_values
    mac_addr = dv.get("mac", "")

    if not mac_addr:
        return

    netbox_mac, created = get_or_create_mac(mac_addr)
    netbox_mac.discovery_method = CollectionTypeChoices.TYPE_EVPN
    netbox_mac.last_seen = now
    netbox_mac.save()
    set_entry_object(entry, netbox_mac)


def _apply_l2_circuits_entry(entry, now):
    """Apply an L2 circuits entry (journal entry creation)."""
    dv = entry.detected_values
    raw_output = dv.get("raw_output", "")
    if raw_output:
        JournalEntry.objects.create(
            created=now,
            assigned_object=entry.device,
            kind=JournalEntryKindChoices.KIND_INFO,
            comments=f"L2 circuit data collected:\n```\n{raw_output[:2000]}\n```",
        )
    set_entry_object(entry, entry.device)


def _apply_bgp_router_entry(entry):
    """Create a BGPRouter from a detect-only report entry."""
    local_as = entry.detected_values.get("local_as")
    if local_as is None:
        raise ValueError("BGPRouter entry has no local_as")

    router, _ = get_or_create_bgp_router(entry.device, local_as)
    set_entry_object(entry, router)


def _apply_bgp_scope_entry(entry):
    """Create a BGPScope from a detect-only report entry."""
    dv = entry.detected_values
    router, _ = get_or_create_bgp_router(entry.device, dv.get("local_as"))
    nb_vrf = resolve_vrf_or_fail(dv.get("vrf"))

    scope, _ = get_or_create_bgp_scope(router, nb_vrf)
    set_entry_object(entry, scope)


def _apply_bgp_peer_routing_entry(entry):
    """Create a BGPPeer (netbox-routing) from a detect-only report entry."""
    dv = entry.detected_values
    remote_address = dv.get("remote_address", "")
    as_number = dv.get("remote_as")

    # Build chain: Router -> Scope
    router, _ = get_or_create_bgp_router(entry.device, dv.get("local_as"))
    nb_vrf = resolve_vrf_or_fail(dv.get("vrf"))

    scope, _ = get_or_create_bgp_scope(router, nb_vrf)

    # IP + remote ASN
    nb_ip, _ = get_or_create_host_ip(remote_address, vrf=nb_vrf)

    nb_remote_asn = None
    if as_number is not None:
        nb_remote_asn = get_or_create_remote_asn(as_number, logger.warning)

    peer, _ = get_or_create_bgp_peer(scope, nb_ip, nb_remote_asn)
    set_entry_object(entry, peer)


APPLY_HANDLERS = {
    CollectionTypeChoices.TYPE_ARP: _apply_arp_entry,
    CollectionTypeChoices.TYPE_NDP: _apply_ndp_entry,
    CollectionTypeChoices.TYPE_INVENTORY: _apply_inventory_entry,
    CollectionTypeChoices.TYPE_INTERFACES: _apply_interfaces_entry,
    CollectionTypeChoices.TYPE_LLDP: _apply_lldp_entry,
    CollectionTypeChoices.TYPE_L2: _apply_ethernet_switching_entry,
    CollectionTypeChoices.TYPE_BGP: _apply_bgp_entry,
    CollectionTypeChoices.TYPE_OSPF: _apply_ospf_entry,
    CollectionTypeChoices.TYPE_EVPN: _apply_evpn_entry,
    CollectionTypeChoices.TYPE_L2CIRCTUITS: _apply_l2_circuits_entry,
}
