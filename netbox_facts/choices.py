from django.utils.translation import gettext_lazy as _
from utilities.choices import ChoiceSet


class CollectionTypeChoices(ChoiceSet):
    key = "Collection.Type"

    TYPE_ARP = "arp"
    TYPE_NDP = "ndp"
    TYPE_INVENTORY = "inventory"
    TYPE_INTERFACES = "interfaces"
    TYPE_LLDP = "lldp"
    TYPE_L2 = "ethernet_switching"
    TYPE_L2CIRCTUITS = "l2_circuits"
    TYPE_EVPN = "evpn"
    TYPE_BGP = "bgp"
    TYPE_OSPF = "ospf"

    CHOICES = [
        (TYPE_ARP, "ARP", "gray"),
        (TYPE_NDP, _("IPv6 Neighbor Discovery"), "gray"),
        (TYPE_INVENTORY, _("Inventory"), "blue"),
        (TYPE_INTERFACES, _("Interfaces"), "purple"),
        (TYPE_LLDP, _("LLDP"), "cyan"),
        (TYPE_L2, _("Ethernet Switching Tables"), "black"),
        (TYPE_L2CIRCTUITS, _("L2 Circuits"), "orange"),
        (TYPE_EVPN, "EVPN", "red"),
        (TYPE_BGP, "BGP", "green"),
        (TYPE_OSPF, "OSPF", "teal"),
    ]


#: Module prefix a plugin-local enhanced driver carries when a plan names it
#: by its dotted path. Both forms stand for the same vendor, so compatibility
#: and vendor dispatch resolve them to one name.
ENHANCED_DRIVER_PREFIX = "netbox_facts.napalm."

#: The NAPALM drivers each collector can run against. A collector absent from
#: this table reaches the device through standard NAPALM getters that every
#: driver implements, so it runs against any of them. The listed ones dispatch
#: to a vendor-specific implementation instead: a driver outside their list has
#: nothing to dispatch to, which is why the pairing is rejected before a plan
#: is saved rather than discovered after a live connection.
COLLECTOR_SUPPORTED_DRIVERS = {
    CollectionTypeChoices.TYPE_L2CIRCTUITS: ("junos",),
    CollectionTypeChoices.TYPE_EVPN: ("junos",),
    CollectionTypeChoices.TYPE_OSPF: ("junos",),
}


def normalize_driver_name(driver_name):
    """Return the bare vendor name a NAPALM driver name stands for."""
    name = (driver_name or "").strip().lower()
    if name.startswith(ENHANCED_DRIVER_PREFIX):
        name = name[len(ENHANCED_DRIVER_PREFIX) :]
    return name


def collector_supported_drivers(collector_type):
    """Return the drivers a collector supports, or None when it accepts any."""
    return COLLECTOR_SUPPORTED_DRIVERS.get(collector_type)


def driver_supports_collector(collector_type, driver_name):
    """Return True when a NAPALM driver can run a collector type.

    An unnamed driver is compatible with everything: it is resolved per
    device at run time, where each resolved driver is checked on its own.
    """
    supported = collector_supported_drivers(collector_type)
    name = normalize_driver_name(driver_name)
    if supported is None or not name:
        return True
    return name in supported


class ConnectionTargetChoices(ChoiceSet):
    TARGET_PRIMARY = "primary"
    TARGET_OOB = "oob"
    TARGET_PRIMARY_THEN_OOB = "primary_then_oob"
    TARGET_OOB_THEN_PRIMARY = "oob_then_primary"

    CHOICES = [
        (TARGET_PRIMARY, _("Primary IP"), "blue"),
        (TARGET_OOB, _("OOB IP"), "purple"),
        (TARGET_PRIMARY_THEN_OOB, _("Primary IP, then OOB"), "cyan"),
        (TARGET_OOB_THEN_PRIMARY, _("OOB IP, then Primary"), "teal"),
    ]


class CollectorStatusChoices(ChoiceSet):
    NEW = "new"
    QUEUED = "queued"
    WORKING = "working"
    COMPLETED = "completed"
    SCHEDULED = "scheduled"
    FAILED = "failed"
    STALLED = "stalled"

    CHOICES = (
        (NEW, _("New"), "blue"),
        (QUEUED, _("Queued"), "orange"),
        (WORKING, _("Working"), "cyan"),
        (COMPLETED, _("Completed"), "green"),
        (SCHEDULED, _("Scheduled"), "purple"),
        (FAILED, _("Failed"), "red"),
        (STALLED, _("Stalled"), "gray"),
    )


class CollectorPriorityChoices(ChoiceSet):
    key = "Collector.priority"

    PRIORITY_HIGH = "high"
    PRIORITY_DEFAULT = "default"
    PRIORITY_LOW = "low"

    CHOICES = [
        (PRIORITY_HIGH, _("High"), "red"),
        (PRIORITY_DEFAULT, _("Default"), "purple"),
        (PRIORITY_LOW, _("Low"), "blue"),
    ]


class ReportStatusChoices(ChoiceSet):
    STATUS_PENDING = "pending"
    STATUS_COMPLETED = "completed"
    STATUS_PARTIAL = "partial"
    STATUS_APPLIED = "applied"
    STATUS_FAILED = "failed"

    CHOICES = (
        (STATUS_PENDING, _("Pending"), "cyan"),
        (STATUS_COMPLETED, _("Completed"), "blue"),
        (STATUS_PARTIAL, _("Partial"), "orange"),
        (STATUS_APPLIED, _("Applied"), "green"),
        (STATUS_FAILED, _("Failed"), "red"),
    )


# The statuses a report wears while some of its entries still await a
# decision, in the order a review passes through them: STATUS_PENDING while
# nothing has been decided, STATUS_PARTIAL once something has. A report
# leaves the pair only when its last pending entry is applied, skipped or
# failed. Both halves of the review UI read this one definition -- the apply
# transitions that record the status, and the dashboard that counts and
# links the backlog -- so the two cannot come to disagree about which
# reports are still open.
REVIEW_REPORT_STATUSES = (
    ReportStatusChoices.STATUS_PENDING,
    ReportStatusChoices.STATUS_PARTIAL,
)


class DeviceOutcomeChoices(ChoiceSet):
    """What became of one device during a collection run.

    One value per reason a run can have for not collecting from a device,
    plus the one for having collected from it. The collector tallies those
    reasons for its run summary already; this is the same taxonomy made
    durable, one row per attempted device, so a reviewer can answer "what
    happened to this device" months later from the report alone.
    """

    OUTCOME_OK = "ok"
    OUTCOME_UNREACHABLE = "unreachable"
    OUTCOME_AUTH_FAILED = "auth_failed"
    OUTCOME_DRIVER_ERROR = "driver_error"
    OUTCOME_ERROR = "error"
    OUTCOME_SKIPPED_NO_IP = "skipped_no_ip"
    OUTCOME_SKIPPED_NO_DRIVER = "skipped_no_driver"
    OUTCOME_SKIPPED_INCOMPATIBLE = "skipped_incompatible"

    CHOICES = (
        (OUTCOME_OK, _("Collected"), "green"),
        (OUTCOME_UNREACHABLE, _("Unreachable"), "red"),
        (OUTCOME_AUTH_FAILED, _("Authentication failed"), "red"),
        (OUTCOME_DRIVER_ERROR, _("Driver error"), "orange"),
        (OUTCOME_ERROR, _("Unexpected error"), "red"),
        (OUTCOME_SKIPPED_NO_IP, _("Skipped: no usable IP"), "gray"),
        (OUTCOME_SKIPPED_NO_DRIVER, _("Skipped: no driver"), "gray"),
        (OUTCOME_SKIPPED_INCOMPATIBLE, _("Skipped: incompatible driver"), "gray"),
    )


# How the report page and the API group the outcomes into three numbers. The
# split is between a fault to chase -- credentials refused, a driver the
# deployment has not installed, a device that never answered, a collection
# that broke partway -- and scope to fix, where the plan held nothing to
# dial the device with in the first place. Every outcome but OUTCOME_OK belongs to exactly one of the two,
# which is what lets the three counts be read as a partition.
FAILED_DEVICE_OUTCOMES = (
    DeviceOutcomeChoices.OUTCOME_UNREACHABLE,
    DeviceOutcomeChoices.OUTCOME_AUTH_FAILED,
    DeviceOutcomeChoices.OUTCOME_DRIVER_ERROR,
    DeviceOutcomeChoices.OUTCOME_ERROR,
)
SKIPPED_DEVICE_OUTCOMES = (
    DeviceOutcomeChoices.OUTCOME_SKIPPED_NO_IP,
    DeviceOutcomeChoices.OUTCOME_SKIPPED_NO_DRIVER,
    DeviceOutcomeChoices.OUTCOME_SKIPPED_INCOMPATIBLE,
)


class EntryActionChoices(ChoiceSet):
    ACTION_NEW = "new"
    ACTION_CHANGED = "changed"
    ACTION_CONFIRMED = "confirmed"
    ACTION_STALE = "stale"

    CHOICES = (
        (ACTION_NEW, _("New"), "green"),
        (ACTION_CHANGED, _("Changed"), "orange"),
        (ACTION_CONFIRMED, _("Confirmed"), "blue"),
        (ACTION_STALE, _("Stale"), "gray"),
    )


class EntryStatusChoices(ChoiceSet):
    STATUS_PENDING = "pending"
    STATUS_APPLYING = "applying"
    STATUS_APPLIED = "applied"
    STATUS_SKIPPED = "skipped"
    STATUS_FAILED = "failed"

    CHOICES = (
        (STATUS_PENDING, _("Pending"), "cyan"),
        (STATUS_APPLYING, _("Applying"), "blue"),
        (STATUS_APPLIED, _("Applied"), "green"),
        (STATUS_SKIPPED, _("Skipped"), "gray"),
        (STATUS_FAILED, _("Failed"), "red"),
    )


class EntryKindChoices(ChoiceSet):
    """What kind of object a report entry concerns.

    The kind is the apply-dispatch key within a collector type and the
    filtering key for clients; the entry's object_repr stays a pure display
    value.
    """

    KIND_DEVICE = "device"
    KIND_INTERFACE = "interface"
    KIND_INTERFACE_MAC = "interface_mac"
    KIND_LAG = "lag"
    KIND_IP_ADDRESS = "ip_address"
    KIND_MAC_ADDRESS = "mac_address"
    KIND_VRF = "vrf"
    KIND_INVENTORY_ITEM = "inventory_item"
    KIND_MODULE = "module"
    KIND_CABLE = "cable"
    KIND_L2_CIRCUIT = "l2_circuit"
    KIND_BGP_PEER_IP = "bgp_peer_ip"
    KIND_BGP_ROUTER = "bgp_router"
    KIND_BGP_SCOPE = "bgp_scope"
    KIND_BGP_PEER = "bgp_peer"
    KIND_OSPF_NEIGHBOR = "ospf_neighbor"
    KIND_OTHER = "other"

    CHOICES = (
        (KIND_DEVICE, _("Device")),
        (KIND_INTERFACE, _("Interface")),
        (KIND_INTERFACE_MAC, _("Interface MAC")),
        (KIND_LAG, _("LAG")),
        (KIND_IP_ADDRESS, _("IP address")),
        (KIND_MAC_ADDRESS, _("MAC address")),
        (KIND_VRF, _("VRF")),
        (KIND_INVENTORY_ITEM, _("Inventory item")),
        (KIND_MODULE, _("Module")),
        (KIND_CABLE, _("Cable")),
        (KIND_L2_CIRCUIT, _("L2 circuit")),
        (KIND_BGP_PEER_IP, _("BGP peer address")),
        (KIND_BGP_ROUTER, _("BGP router")),
        (KIND_BGP_SCOPE, _("BGP scope")),
        (KIND_BGP_PEER, _("BGP peer")),
        (KIND_OSPF_NEIGHBOR, _("OSPF neighbor")),
        (KIND_OTHER, _("Other")),
    )


# The object_repr prefixes the applier dispatched on before entries carried a
# kind of their own. Ordered, and matched on a whole leading token, so that
# rows written before the field can be resolved to the kind they were applied
# as; anything else is KIND_OTHER, which dispatches exactly as the unprefixed
# fall-through did. Also used to drop the duplicated type token from an
# entry's display title.
ENTRY_KIND_REPR_PREFIXES = (
    ("MACAddress", EntryKindChoices.KIND_MAC_ADDRESS),
    ("IPAddress", EntryKindChoices.KIND_IP_ADDRESS),
    ("InventoryItem", EntryKindChoices.KIND_INVENTORY_ITEM),
    ("Module", EntryKindChoices.KIND_MODULE),
    ("Interface", EntryKindChoices.KIND_INTERFACE),
    ("VRF", EntryKindChoices.KIND_VRF),
    ("LAG", EntryKindChoices.KIND_LAG),
    ("Cable", EntryKindChoices.KIND_CABLE),
    ("Device", EntryKindChoices.KIND_DEVICE),
    ("BGPRouter", EntryKindChoices.KIND_BGP_ROUTER),
    ("BGPScope", EntryKindChoices.KIND_BGP_SCOPE),
    ("BGPPeer", EntryKindChoices.KIND_BGP_PEER),
    ("BGP peer", EntryKindChoices.KIND_BGP_PEER_IP),
    ("OSPF neighbor", EntryKindChoices.KIND_OSPF_NEIGHBOR),
    ("L2 circuit data", EntryKindChoices.KIND_L2_CIRCUIT),
)

# The canonical display token for each kind, read off the same table, so the
# collector that writes a label and the title that strips the token back off
# cannot drift apart. A kind with no token (interface_mac, other) contributes
# nothing to the label.
ENTRY_KIND_TOKENS = {kind: prefix for prefix, kind in ENTRY_KIND_REPR_PREFIXES}

# Prefixes a title strips but derivation must not use: an "Interface ..."
# label alone cannot tell an interface entry from an interface-MAC one, so
# the kind decides and only the display side drops the token.
ENTRY_KIND_TITLE_PREFIXES = {
    EntryKindChoices.KIND_INTERFACE_MAC: ("Interface", "MACAddress"),
}

# The verb each action reads as in a one-line entry title.
ENTRY_ACTION_VERBS = {
    EntryActionChoices.ACTION_NEW: _("discovered"),
    EntryActionChoices.ACTION_CHANGED: _("changed"),
    EntryActionChoices.ACTION_CONFIRMED: _("confirmed"),
    EntryActionChoices.ACTION_STALE: _("stale"),
}


def _has_prefix(text, prefix):
    """Return True when text leads with prefix as a whole token."""
    return text == prefix or text.startswith(f"{prefix} ")


def entry_kind_from_object_repr(object_repr):
    """Resolve an entry kind from a display label's leading type token.

    Returns KIND_OTHER for anything unrecognized: a label is free text and
    must never make resolution fail.
    """
    text = (object_repr or "").strip()
    for prefix, kind in ENTRY_KIND_REPR_PREFIXES:
        if _has_prefix(text, prefix):
            return kind
    return EntryKindChoices.KIND_OTHER


def entry_kind_token(entry_kind):
    """Return the type token a label of this kind leads with, or an empty one."""
    return ENTRY_KIND_TOKENS.get(entry_kind, "")


def strip_entry_kind_prefix(entry_kind, object_repr):
    """Drop a leading type token that repeats what the kind already says."""
    text = (object_repr or "").strip()
    prefixes = [prefix for prefix, kind in ENTRY_KIND_REPR_PREFIXES if kind == entry_kind]
    prefixes.extend(ENTRY_KIND_TITLE_PREFIXES.get(entry_kind, ()))
    for prefix in prefixes:
        if _has_prefix(text, prefix):
            return text[len(prefix) + 1 :]
    return text
