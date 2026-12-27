"""NetBox helper functions"""

import ipaddress
from collections.abc import Generator
from typing import Any

from dcim.models.device_components import Interface, InventoryItem
from dcim.models.devices import Device
from django.db import transaction
from django.db.models import Q
from django.http import QueryDict
from django.urls import reverse
from ipam.models import IPAddress
from ipam.models.ip import Prefix
from ipam.models.vrfs import VRF

from netbox_facts.constants import AUTO_D_TAG, AUTO_D_TAG_DESCRIPTION, AUTO_D_TAG_SLUG

# Caches the discovery tag's pk between calls so most lookups skip
# get_or_create() entirely. Deliberately a bare pk rather than the Tag
# instance: a cached instance could outlive the row it points at (the test
# suite flushes the database between tests, and an operator could delete
# the row despite the delete-guard signal failing open for some reason), so
# every call re-fetches by pk and falls through to get_or_create() whenever
# that fetch misses, which also recreates the tag if it was ever removed.
_discovery_tag_pk: int | None = None


def get_discovery_tag():
    """Return the "Automatically Discovered" tag, resolved by its stable slug.

    Every ownership gate in helpers/collector.py and helpers/applier.py
    needs the same row this returns, so looking it up by slug rather than
    by AUTO_D_TAG (the display name) is what keeps those checks working
    after an operator renames the tag in the UI. Callers that only need to
    filter a queryset for the tag can skip this function and filter on
    tags__slug=AUTO_D_TAG_SLUG directly instead, which does not need the
    row to already exist.
    """
    from extras.models import Tag

    global _discovery_tag_pk

    if _discovery_tag_pk is not None:
        try:
            return Tag.objects.get(pk=_discovery_tag_pk, slug=AUTO_D_TAG_SLUG)
        except Tag.DoesNotExist:
            pass

    tag, _created = Tag.objects.get_or_create(
        slug=AUTO_D_TAG_SLUG,
        defaults={"name": AUTO_D_TAG, "description": AUTO_D_TAG_DESCRIPTION},
    )
    _discovery_tag_pk = tag.pk
    return tag


def filtered_list_url(route_name: str, params: dict[str, Any]) -> str:
    """Return a list-view URL carrying a multi-valued filter query string.

    ``params`` maps a filter name to the values the query string should
    repeat it over, which is how a list view reads a multiple-choice
    filter. A name with no values contributes nothing, and a mapping that
    contributes nothing at all yields the bare list URL rather than a
    dangling "?", so a caller filtering on nothing still links somewhere
    useful.
    """
    query = QueryDict(mutable=True)
    for name, values in params.items():
        if values:
            query.setlist(name, [str(value) for value in values])

    url = reverse(route_name)
    return f"{url}?{query.urlencode()}" if query else url


def get_absolute_url_markdown(instance: Any, code=False, bold=False) -> str:
    """Get a markdown link to an object's absolute URL."""
    if hasattr(instance, "get_absolute_url") is False:
        raise ValueError(f"Object {instance} does not have a get_absolute_url() method.")

    link_text = str(instance)
    if code:
        link_text = f"`{link_text}`"
    url = instance.get_absolute_url()
    md = f"[{link_text}]({url})"
    if bold:
        return f"**{md}**"
    return md


def get_primary_ip(instance: Device) -> str:
    """Get the primary IP address for a device."""
    if instance.primary_ip is not None:
        ip_address: IPAddress = instance.primary_ip
        return str(ip_address.address.ip)
    raise ValueError(f"Device {instance} does not have a primary IP address.")


def get_connection_ip_sources(target: str) -> tuple[str, ...]:
    """Return the labeled IP sources a connection target dials, in dial order.

    Single source of truth for what "usable IP" means: both the per-device
    resolution in get_connection_ips() and the queryset-level readiness
    filter in connection_ip_filter() derive from this mapping.
    """
    from netbox_facts.choices import ConnectionTargetChoices

    return {
        ConnectionTargetChoices.TARGET_PRIMARY: ("primary",),
        ConnectionTargetChoices.TARGET_OOB: ("oob",),
        ConnectionTargetChoices.TARGET_PRIMARY_THEN_OOB: ("primary", "oob"),
        ConnectionTargetChoices.TARGET_OOB_THEN_PRIMARY: ("oob", "primary"),
    }.get(target, ("primary",))


def get_connection_ips(instance: Device, target: str) -> list[tuple[str, str]]:
    """Return a list of (ip, label) tuples to try for connecting to a device.

    ``target`` is a ConnectionTargetChoices value.
    """
    addresses = {"primary": instance.primary_ip, "oob": instance.oob_ip}

    result = [
        (str(addresses[source].address.ip), source)
        for source in get_connection_ip_sources(target)
        if addresses[source] is not None
    ]
    if not result:
        raise ValueError(f"Device {instance} has no usable IP address for target '{target}'.")
    return result


def connection_ip_filter(target: str) -> Q:
    """Return a Device filter matching devices get_connection_ips() can dial.

    Dial order is irrelevant at the queryset level: a device is reachable
    as soon as one of the sources the target would try is populated. The
    primary address is stored in two columns because Device.primary_ip
    resolves either family.
    """
    source_filters = {
        "primary": Q(primary_ip4__isnull=False) | Q(primary_ip6__isnull=False),
        "oob": Q(oob_ip__isnull=False),
    }

    device_filter = Q()
    for source in get_connection_ip_sources(target):
        device_filter |= source_filters[source]
    return device_filter


def resolve_napalm_network_instances(
    instances,
) -> Generator[tuple[str, dict[str, str | list[str]]], Any, Any]:
    """Parse network instances and resolve VRFs in NetBox.

    Returns a generator of instance_name, data pairs. The netbox_vrf key is
    None for non-L3VRF instances (global table), a VRF object when resolved,
    and absent when the device VRF cannot be resolved in NetBox -- either
    missing, or duplicated by name, in which case netbox_vrf_duplicate is
    set to True so consumers can tell the two apart.
    """
    instances_by_name = {}
    for instance_name, data in instances.items():
        if data["instance_type"] == "L3VRF":
            try:
                # Try to find an existing VRF object and cache it
                data["netbox_vrf"] = instances_by_name.get(instance_name, VRF.objects.get(name=instance_name))
                instances_by_name[instance_name] = data["netbox_vrf"]
            except VRF.DoesNotExist:  # pylint: disable=no-member
                pass
            except VRF.MultipleObjectsReturned:  # pylint: disable=no-member
                # VRF names are not unique in NetBox; a duplicate cannot be
                # resolved safely and must not abort the whole run.
                data["netbox_vrf_duplicate"] = True
        else:
            data["netbox_vrf"] = None
        yield instance_name, data


def resolve_napalm_interfaces_ip_addresses(interfaces, network_instances=None):
    """Parse interfaces and resolve IP addresses in NetBox.

    Both lookups are confined to the routing table the interface is in: its
    VRF, or the global table when netbox_vrf is None. As in
    resolve_napalm_network_instances, an absent netbox_vrf key means the
    device VRF could not be resolved in NetBox; nothing can be matched for
    such an interface, so its querysets are empty.
    """

    if network_instances is None:
        network_instances = {}

    # Iterate over each interface
    for interface_name, interface_data in interfaces.items():
        network_instance_data = network_instances.get(interface_name, {})
        # An interface no instance claims (or a driver without instance
        # support) is taken to be in the global table.
        instance = network_instance_data or {"netbox_vrf": None}
        vrf_data = {"netbox_vrf": instance["netbox_vrf"]} if "netbox_vrf" in instance else {}
        new_data = {}
        # Iterate over each IP address family (IPv4, IPv6) and extract the IP addresses and metadata
        for data in interface_data.values():
            for ip_address, metadata in data.items():
                # Get the prefix length from the metadata
                prefix_length = str(metadata.get("prefix_length", 32))
                address_with_length = ip_address + "/" + prefix_length

                # Try to find an existing IPAddress object
                ipa_qs = IPAddress.objects.none()
                if vrf_data:
                    ipa_qs = IPAddress.objects.filter(address=address_with_length, vrf=vrf_data["netbox_vrf"])

                # Try to find an existing Prefix object
                prefix_qs = Prefix.objects.none()
                if vrf_data:
                    prefix_qs = Prefix.objects.filter(
                        prefix__net_contains_or_equals=address_with_length, vrf=vrf_data["netbox_vrf"]
                    )

                ip_interface = ipaddress.ip_interface(address_with_length)
                new_data[ip_address] = {
                    "netbox_ip_addresses": ipa_qs,
                    "netbox_prefixes": prefix_qs,
                    **vrf_data,
                    "routing_instance_name": network_instance_data.get("name"),
                    "ip_address": ip_address,
                    "prefix_length": prefix_length,
                    "ip_interface_object": ip_interface,
                    "version": ip_interface.version,
                }

        yield interface_name, new_data


def unlink_stale_neighbor_ip(device, nb_ip, collection, now):
    """Drop the links between an address and the MACs seen on a device.

    This is what a stale ARP/NDP entry amounts to: the device no longer
    resolves the address to any MAC it knows. The IPAddress itself, its
    interface assignment and its links to MACs of other devices are left
    alone, since a neighbor table says nothing about those. The links carry
    no change log, so a journal entry on the address keeps what they were.
    """
    from extras.choices import JournalEntryKindChoices
    from extras.models.models import JournalEntry

    from netbox_facts.models.mac import MACAddress

    # Filtered in two steps: combining both relations in one queryset would
    # yield a MAC once per matching interface.
    device_macs = MACAddress.objects.filter(interfaces__in=device.vc_interfaces())
    macs = list(nb_ip.mac_addresses.filter(pk__in=device_macs))
    if not macs:
        return

    nb_ip.mac_addresses.remove(*macs)
    links = ", ".join(get_absolute_url_markdown(mac, bold=True) for mac in macs)
    JournalEntry.objects.create(
        created=now,
        assigned_object=nb_ip,
        kind=JournalEntryKindChoices.KIND_INFO,
        comments=f"No longer in the neighbor table of {device} ({collection} collection). Unlinked from MAC {links}.",
    )


def detect_interface_type(name):
    """Detect NetBox interface type from interface name.

    Returns 'lag' for ae* (no dot), 'virtual' for lo*/irb*/vlan* or
    anything with a dot (logical unit), and 'other' for everything else.
    """
    if "." in name:
        return "virtual"
    lower = name.lower()
    if lower.startswith("ae"):
        return "lag"
    if lower.startswith(("lo", "irb", "vlan")):
        return "virtual"
    return "other"


#: What a device reports about an interface that its creation carries over.
INTERFACE_ATTRIBUTES = ("description", "is_enabled", "mtu")


@transaction.atomic
def get_or_create_interface(device, name, iface_data=None):
    """Look up an interface on a device, creating it if missing.

    When created, the interface is tagged with the discovery tag, its type
    is inferred from the name via detect_interface_type(), and it takes the
    INTERFACE_ATTRIBUTES found in iface_data -- either what the driver
    returned or the detected values of a report entry, which share keys.
    Sub-interfaces (containing '.') get their parent set to the physical interface.

    Returns (Interface, bool).
    """
    try:
        return device.vc_interfaces().get(name=name), False
    except Interface.DoesNotExist:
        pass

    kwargs = {"device": device, "name": name, "type": detect_interface_type(name)}
    if "." in name:
        kwargs["parent"] = device.vc_interfaces().filter(name=name.rsplit(".", 1)[0]).first()

    iface_data = iface_data or {}
    if iface_data.get("description"):
        kwargs["description"] = iface_data["description"][: Interface._meta.get_field("description").max_length]
    if iface_data.get("is_enabled") is not None:
        kwargs["enabled"] = iface_data["is_enabled"]
    # Drivers stand in 0 or a negative number for an MTU they cannot read.
    if (iface_data.get("mtu") or 0) > 0:
        kwargs["mtu"] = iface_data["mtu"]

    nb_iface = Interface.objects.create(**kwargs)
    nb_iface.tags.add(get_discovery_tag())
    return nb_iface, True


def resolve_device_by_name(name):
    """Resolve a device by name, progressively stripping domain parts.

    Tries the full name first, then removes one trailing domain component at a
    time (e.g. ``switch.dc1.example.com`` → ``switch.dc1.example`` →
    ``switch.dc1`` → ``switch``) until a unique match is found.

    Returns the Device or raises Device.DoesNotExist / Device.MultipleObjectsReturned.
    """
    parts = name.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        try:
            return Device.objects.get(name=candidate)
        except Device.DoesNotExist:
            continue
        except Device.MultipleObjectsReturned:
            raise
    raise Device.DoesNotExist(f"No device matching '{name}' (tried progressive domain stripping)")


def duplicate_object_warning(label, value):
    """Format a warning message for duplicate objects requiring manual cleanup."""
    return f"Duplicate {label} `{value}` objects in NetBox \u2014 manual cleanup required. Skipping."


@transaction.atomic
def get_or_create_mac(mac_addr):
    """Get or create a MACAddress, tagging with the discovery tag if created.

    Returns (MACAddress, bool). Lets MultipleObjectsReturned propagate.
    """
    from netbox_facts.models.mac import MACAddress

    netbox_mac, created = MACAddress.objects.get_or_create(mac_address=mac_addr)
    if created:
        netbox_mac.tags.add(get_discovery_tag())
    return netbox_mac, created


def claim_device_interface(netbox_mac, nb_iface):
    """Point a MACAddress row's device_interface at an interface.

    device_interface is one-to-one: any other MACAddress row still holding
    the interface (hardware MAC change) is released first with a single
    targeted update, or saving the claim would raise IntegrityError.
    Does not save; callers keep their own save flow.
    """
    from netbox_facts.models.mac import MACAddress

    MACAddress.objects.filter(device_interface=nb_iface).exclude(pk=netbox_mac.pk).update(device_interface=None)
    netbox_mac.device_interface = nb_iface


@transaction.atomic
def get_or_create_ip(address, vrf=None, **defaults):
    """Get or create an IPAddress, tagging with the discovery tag if created.

    Returns (IPAddress, bool). Lets MultipleObjectsReturned propagate.
    """
    nb_ip, created = IPAddress.objects.get_or_create(
        address=address,
        vrf=vrf,
        defaults=defaults,
    )
    if created:
        nb_ip.tags.add(get_discovery_tag())
    return nb_ip, created


def find_host_ip(host, vrf=None):
    """Return the IPAddress documenting a host in one table, or None.

    A neighbor is reported as a bare address, while NetBox usually holds it
    with the mask of the interface it sits on, so the mask is left out of
    the match. The table is part of it: vrf=None means the global table,
    not any table.

    When several rows document the host, the one carrying the host mask is
    the match. Without exactly one of those nothing says which row is
    meant, and MultipleObjectsReturned is raised.
    """
    address = ipaddress.ip_address(host)
    matches = list(IPAddress.objects.filter(address__net_host=str(address), vrf=vrf))
    if len(matches) > 1:
        matches = [nb_ip for nb_ip in matches if nb_ip.address.prefixlen == address.max_prefixlen]
        if len(matches) != 1:
            raise IPAddress.MultipleObjectsReturned(
                f"Several IPAddress objects document {address} in {vrf or 'the global table'}; manual cleanup required"
            )
    return matches[0] if matches else None


def get_or_create_host_ip(host, vrf=None, prefix_length=None, **defaults):
    """Get the IPAddress documenting a host, creating it if there is none.

    A new row takes the given prefix length, or the host mask (/32 or /128)
    when the real one is not known. Returns (IPAddress, bool). Raises
    MultipleObjectsReturned as find_host_ip does.
    """
    nb_ip = find_host_ip(host, vrf)
    if nb_ip is not None:
        return nb_ip, False
    address = ipaddress.ip_address(host)
    return get_or_create_ip(f"{address}/{prefix_length or address.max_prefixlen}", vrf=vrf, **defaults)


def connected_prefix_length(device, interface_name, host):
    """Return the prefix length a device's interface shares with a neighbor.

    Read from the addresses NetBox has assigned to the interface. None when
    the interface is not documented or none of its networks holds the host.
    """
    connected = IPAddress.objects.filter(
        interface__in=device.vc_interfaces().filter(name=interface_name),
        address__net_contains_or_equals=host,
    )
    return max((nb_ip.address.prefixlen for nb_ip in connected), default=None)


def resolve_vrf(name):
    """Resolve a VRF by name, returning None for empty/global/default.

    Returns VRF or None. Lets DoesNotExist and MultipleObjectsReturned propagate.
    """
    if not name or name.lower() in ("global", "default"):
        return None
    return VRF.objects.get(name=name)


def resolve_vrf_or_fail(name):
    """Resolve a VRF by name, failing loudly when it does not exist.

    Returns None for empty/global/default names, mirroring resolve_vrf.
    Raises ValueError for a missing VRF so callers fail the operation
    instead of silently falling back to the global routing table.
    """
    if not name:
        return None
    try:
        return resolve_vrf(name)
    except VRF.DoesNotExist as exc:
        raise ValueError(f"VRF {name} not found; not applying into the global table") from exc


def owned_inventory_items(device):
    """InventoryItems the plugin created: flagged discovered and carrying its tag.

    Other tools set the discovered flag too, so the flag alone does not make
    an item the plugin's to change or delete.
    """
    return InventoryItem.objects.filter(device=device, discovered=True, tags__slug=AUTO_D_TAG_SLUG)


def has_unowned_descendants(item):
    """Deleting an InventoryItem cascades, so report children the plugin does not own."""
    return item.get_descendants().exclude(pk__in=owned_inventory_items(item.device).values("pk")).exists()


def find_inventory_item(device, name):
    """Return the device's InventoryItem of that name, or None.

    Names are only unique per parent, so an item the plugin owns wins over a
    namesake.
    """
    return (
        owned_inventory_items(device).filter(name=name).first()
        or InventoryItem.objects.filter(device=device, name=name).first()
    )


@transaction.atomic
def create_inventory_item(device, name, parent, serial, part_id, description):
    """Create an InventoryItem the plugin owns, see owned_inventory_items()."""
    item = InventoryItem.objects.create(
        device=device,
        name=name,
        parent=parent,
        serial=serial,
        part_id=part_id,
        description=description,
        discovered=True,
    )
    item.tags.add(get_discovery_tag())
    return item


@transaction.atomic
def create_module(device, module_bay, module_type, serial):
    """Create a Module with adopt/disable-replication flags, tagged with the discovery tag."""
    from dcim.models.modules import Module

    mod = Module(
        device=device,
        module_bay=module_bay,
        module_type=module_type,
        serial=serial,
    )
    mod._adopt_components = True
    mod._disable_replication = True
    mod.save()
    mod.tags.add(get_discovery_tag())
    return mod


@transaction.atomic
def update_or_replace_module(device, bay, installed, module_type, serial):
    """Update an installed Module's serial, or replace it on a type change.

    When a different part now occupies the bay, the Module's components
    derive from the type and would be wrong, so the Module is replaced
    outright via create_module rather than mutating module_type in place.
    A same-type change only updates the serial. Returns the resulting
    Module.
    """
    if installed.module_type_id != module_type.pk:
        installed.delete()
        return create_module(device, bay, module_type, serial)
    installed.serial = serial
    installed.save(update_fields=["serial"])
    return installed
