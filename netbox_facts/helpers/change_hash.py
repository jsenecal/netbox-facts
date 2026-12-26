"""The content identity of a proposed change.

A detect run records what it found; the next run finds the same thing
again. Telling "the same change, again" from "a different change about the
same subject" is what lets a reviewer's decision outlive the report it was
made on, and it is the one thing a stored hash has to get right: two runs
that found the same thing must hash the same, and a payload whose apply
would do something different must not.

The canonicalization lives here once. Both the collector that stamps a
hash on a new entry and anything that asks "is this the change we were
already told about" go through the same helper, so the two cannot come to
disagree about what counts as the same change.
"""

import hashlib
import json

from netbox_facts.choices import EntryKindChoices

__all__ = (
    "VOLATILE_FIELDS",
    "canonical_change_values",
    "compute_change_hash",
)

# Collected keys left out of a change's identity: what a device reports
# differently from one run to the next without changing what applying the
# entry would do. Link state flaps, a neighbor's age ticks up, and
# raw_output carries whole command output that differs every time, so
# hashing any of them would resurface every skipped entry on every run.
#
# The display side hides a wider set (SKIP_FIELDS in entry_display): it
# also drops the identity keys an entry's label already states. Those stay
# here on purpose -- they are exactly what identifies the subject of the
# change.
VOLATILE_FIELDS = frozenset(
    {
        "raw_output",
        "age",
        "uptime",
        "last_seen",
        "is_up",
        "is_enabled",
        "speed",
        "mtu",
    }
)

# Keys that identify a change for some kinds only. The description of a
# missing interface is a detail of creating it, like its MTU, so editing it
# on the device is no reason to propose the interface again; that of an
# inventory item is part of what applying the entry writes.
VOLATILE_KIND_FIELDS = {
    EntryKindChoices.KIND_INTERFACE: frozenset({"description"}),
}


def canonical_change_values(detected_values, entry_kind=None):
    """Return the part of a detected payload that identifies the change."""
    volatile = VOLATILE_FIELDS | VOLATILE_KIND_FIELDS.get(entry_kind, frozenset())
    return {key: value for key, value in (detected_values or {}).items() if key not in volatile}


def compute_change_hash(entry_kind, object_repr, detected_values):
    """Hash what an entry proposes: its kind, its subject, and its payload.

    The kind and the label carry the subject -- two devices, or two
    interfaces of one device, propose different changes from identical
    payloads -- and the canonical payload carries the proposal itself.
    Keys are sorted so the order a collector happened to build its dict in
    cannot change the result, and values that are not JSON types fall back
    to their string form rather than failing the run.
    """
    payload = json.dumps(
        {
            "kind": entry_kind or "",
            "subject": object_repr or "",
            "values": canonical_change_values(detected_values, entry_kind),
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode()).hexdigest()
