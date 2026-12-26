"""Decide which IPAddress record stands for an address seen on an interface.

NetBox may hold an address several times: once per device for an anycast or
otherwise shared address, or once on a device that no longer has it. The
collector and the applier have to pick the same record and refuse the same
moves, so both take the decision from plan_interface_ip() and carry it out
with assign_interface_ip().
"""

from dataclasses import dataclass

from dcim.models.device_components import Interface
from dcim.models.devices import Device
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from ipam.constants import IPADDRESS_ROLES_NONUNIQUE
from ipam.models.fhrp import FHRPGroup
from ipam.models.ip import IPAddress
from netbox.config import get_config

from netbox_facts.choices import EntryActionChoices
from netbox_facts.constants import AUTO_D_TAG_SLUG
from netbox_facts.helpers.netbox import duplicate_object_warning, get_discovery_tag

__all__ = (
    "InterfaceIPPlan",
    "assign_interface_ip",
    "assignment_label",
    "device_ip_record",
    "plan_interface_ip",
)


@dataclass(frozen=True)
class InterfaceIPPlan:
    """What recording an address on an interface comes down to.

    ``nb_ip`` is the record concerned, None when one has to be created
    (with ``role``). ``conflict`` says why nothing may be written; the
    action is then ACTION_CHANGED, since NetBox and the device disagree.
    """

    action: str
    nb_ip: IPAddress | None = None
    role: str | None = None
    conflict: str = ""


def assignment_label(assigned_object, device):
    """Name what an object is assigned to, with its parent if not on device."""
    if assigned_object is None:
        return None
    parent = getattr(assigned_object, "parent_object", None)
    if parent is None or parent == device:
        return str(assigned_object)
    return f"{assigned_object} on {parent}"


def _management_owner(nb_ip, nb_iface):
    """Return the device that would lose nb_ip as a primary or OOB address.

    NetBox refuses to move such an address off its device. Within a
    virtual chassis, the master may designate an address that sits on
    another member, and moving that one between members is fine.
    """
    target = nb_iface.device
    holder_id = getattr(nb_ip.assigned_object, "device_id", None)
    if holder_id == target.pk:
        return None

    owners = Device.objects.filter(Q(primary_ip4=nb_ip) | Q(primary_ip6=nb_ip) | Q(oob_ip=nb_ip)).exclude(pk=target.pk)
    for owner in owners:
        same_chassis = owner.virtual_chassis_id is not None and owner.virtual_chassis_id == target.virtual_chassis_id
        if owner.pk == holder_id or not same_chassis:
            return owner
    return None


def _may_coexist(nb_ip):
    """True when NetBox accepts one more record of nb_ip's address.

    Mirrors the uniqueness rule of IPAddress.clean(), which creating a
    record without a form or serializer does not go through.
    """
    enforced = nb_ip.vrf.enforce_unique if nb_ip.vrf else get_config().ENFORCE_GLOBAL_UNIQUE
    return not enforced or all(record.role in IPADDRESS_ROLES_NONUNIQUE for record in (nb_ip, *nb_ip.get_duplicates()))


def plan_interface_ip(device, nb_iface, cidr, vrf):
    """Decide what recording an address on one of a device's interfaces takes.

    In order of preference: the record already on the interface, one held
    by another interface of the device, one nobody holds, and last a new
    record. An address held by another device is never taken from it: it
    gets a second record where NetBox allows that and is a conflict
    otherwise.
    """
    on_device, unassigned, elsewhere = [], [], []
    for nb_ip in IPAddress.objects.filter(address=cidr, vrf=vrf):
        holder = nb_ip.assigned_object
        if holder == nb_iface:
            return InterfaceIPPlan(EntryActionChoices.ACTION_CONFIRMED, nb_ip)
        if holder is None:
            unassigned.append(nb_ip)
        elif isinstance(holder, Interface) and device.vc_interfaces().filter(pk=holder.pk).exists():
            on_device.append(nb_ip)
        else:
            elsewhere.append(nb_ip)

    for nb_ip in on_device:
        # Assigned by hand: the operator's choice of interface stands.
        if not nb_ip.tags.filter(slug=AUTO_D_TAG_SLUG).exists():
            return InterfaceIPPlan(EntryActionChoices.ACTION_CONFIRMED, nb_ip)

    if candidates := on_device or unassigned:
        nb_ip = candidates[0]
        conflict = ""
        if len(candidates) > 1:
            conflict = duplicate_object_warning("IP", cidr)
        elif owner := _management_owner(nb_ip, nb_iface):
            conflict = (
                f"IP `{cidr}` is the primary or out-of-band address of {owner}. Not assigning it to `{nb_iface}`."
            )
        moves = bool(conflict or on_device)
        return InterfaceIPPlan(
            EntryActionChoices.ACTION_CHANGED if moves else EntryActionChoices.ACTION_CONFIRMED,
            nb_ip,
            conflict=conflict,
        )

    if not elsewhere:
        return InterfaceIPPlan(EntryActionChoices.ACTION_NEW)

    for nb_ip in elsewhere:
        # A virtual address is documented on its redundancy group, not on
        # the interface that happens to answer for it.
        if isinstance(nb_ip.assigned_object, FHRPGroup):
            return InterfaceIPPlan(EntryActionChoices.ACTION_CONFIRMED, nb_ip)

    nb_ip = elsewhere[0]
    if _may_coexist(nb_ip):
        role = nb_ip.role if nb_ip.role in IPADDRESS_ROLES_NONUNIQUE else None
        return InterfaceIPPlan(EntryActionChoices.ACTION_NEW, role=role)
    return InterfaceIPPlan(
        EntryActionChoices.ACTION_CHANGED,
        nb_ip,
        conflict=(
            f"IP `{cidr}` is already assigned to {assignment_label(nb_ip.assigned_object, device)}. "
            f"Not assigning it to `{nb_iface}`."
        ),
    )


def device_ip_record(device, cidr, vrf, preferred_pk=None):
    """Return the record of an address that a device holds, or None.

    Another device may hold a record of the same address, so only one
    assigned to this device counts, preferably the given one.
    """
    records = IPAddress.objects.filter(
        address=cidr,
        vrf=vrf,
        assigned_object_type=ContentType.objects.get_for_model(Interface),
        assigned_object_id__in=device.vc_interfaces().values("pk"),
    )
    return records.filter(pk=preferred_pk).first() or records.first()


@transaction.atomic
def assign_interface_ip(plan, nb_iface, cidr, vrf, description):
    """Carry out a plan. Returns (IPAddress, created).

    Raises ValueError with the reason when the plan is a conflict.
    """
    if plan.conflict:
        raise ValueError(plan.conflict)

    nb_ip = plan.nb_ip
    if nb_ip is None:
        nb_ip = IPAddress.objects.create(
            address=cidr, vrf=vrf, assigned_object=nb_iface, role=plan.role, description=description
        )
        nb_ip.tags.add(get_discovery_tag())
        return nb_ip, True

    if plan.action == EntryActionChoices.ACTION_CHANGED or nb_ip.assigned_object is None:
        nb_ip.assigned_object = nb_iface
        nb_ip.save()
    return nb_ip, False
