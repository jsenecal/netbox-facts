# ARP and IPv6 Neighbor Discovery

The `arp` and `ndp` collectors share the same logic
(`NapalmCollector._ip_neighbors`); they differ only in the NAPALM call
used and the IP family they consider.

## NAPALM calls

| Collector | Call |
|---|---|
| `arp` | `driver.get_arp_table()` |
| `ndp` | `driver.get_ipv6_neighbors_table()` |

The bundled `EnhancedJunOSDriver` overrides both calls to produce
generators directly from PyEZ tables, normalizing MAC and IP formats.

## What it produces per entry

Two `FactsReportEntry` rows per detected neighbor:

1. A MAC entry with `object_repr = "MACAddress <mac>"`.
2. An IP entry with `object_repr` pointing to the matched
   `IPAddress` (or the literal CIDR for new entries).

Both entries share the same `detected_values`:

```json
{
  "mac": "aa:bb:cc:11:22:33",
  "ip": "10.0.0.5/24",
  "interface": "ge-0/0/0.0",
  "vrf": "VRF_A"
}
```

## Action selection

- MAC: `confirmed` if a `MACAddress` already exists, otherwise `new`.
- IP: `confirmed` if an `IPAddress` exists in the matching VRF,
  otherwise `new`.
- Stale IPs: previously auto-discovered IPs (`AUTO_D_TAG` tag) on this
  device, in the matching family (`v4` for ARP, `v6` for NDP), that were
  not seen this run are flagged with action `stale`. See
  [Stale detection](#stale-detection).

## VRF resolution

For each interface, the collector reads `get_network_instances()` and
matches the interface to a VRF via
`resolve_napalm_network_instances()`. When the device VRF does not exist
in NetBox, or several NetBox VRFs share its name, the interface is logged
once as a warning and all of its neighbors are skipped.

A neighbor is only recorded when a NetBox prefix covers it **in the same
routing table**: the interface's VRF, or the global table for an
interface outside any L3 VRF. A prefix modeled only inside a VRF does not
cover a global neighbor. Drivers that do not implement
`get_network_instances()` report no VRFs, so all their interfaces are
treated as global. A neighbor with no covering prefix is logged as a
warning and skipped.

## Apply behavior

Apply mode (or applying a pending entry):

- Get-or-create the `MACAddress`. New rows get the **Automatically
  Discovered** tag.
- Add the device's local interface to `MACAddress.interfaces`.
- Get-or-create the `IPAddress` in the resolved VRF. Newly-created IPs
  also get the auto-discovery tag and a `JournalEntry` recording the
  device, MAC, and interface.
- Add the IP to `MACAddress.ip_addresses` and update `last_seen`.

Applying a stale IP removes the links between the IP and the MACs seen on that device from
`MACAddress.ip_addresses`, and writes a `JournalEntry` on the IP naming
the device and those MACs. The `IPAddress` is never deleted, its interface
assignment is not touched, and links to MACs seen only on other devices
stay. The link is created again if the neighbor comes back.

A pending stale entry fails to apply when the IP no longer carries the
auto-discovery tag, since it is then no longer the plugin's to change.

Neighbor tables age out, so a host that is merely idle is absent from
them. A run with `detect_only=False` therefore applies a stale IP by itself
only when a
[stale grace period](../getting-started/configuration.md#stale-grace-period)
is set and has run out. Without one, the entry stays pending for review.
Seeing the IP again on any device of the plan restarts the period.

## Stale detection

The candidates are the auto-discovered IPs linked to a MAC seen on one of
the device's interfaces. A candidate is stale when no usable row of the
table carries its host address in its VRF:

- The mask is ignored, so an IP stored as `/25` is matched by a neighbor
  learned on a `/24` subnet.
- Rows the collector skips for modeling reasons (interface excluded or
  missing in NetBox, unknown VRF, no covering prefix) still count as
  seen. When the row's VRF cannot be determined, it protects that host
  address in every VRF.
- When the same MAC is known on several devices, only the device whose
  reports last contained the IP can flag it. This relies on past facts
  report entries; an IP whose entries have all been purged can be flagged
  by any device that knows its MAC.
- An empty table flags nothing.

## Performance

Both bulk-prefetch existing MACs and IPs once per device to avoid N+1
lookups. Annotation `HOST(address)` is used to match raw IP strings
against `IPAddress.address` regardless of mask.

## Edge cases handled

- Empty MAC strings, MACs with state `unreachable`, and incomplete entries
  are skipped.
- Interfaces present in the ARP/NDP table but not in NetBox are logged
  (collapsed to a count when there are more than five).
- Duplicate MACs / IPs in NetBox surface as a warning and the entry is
  skipped (manual cleanup is expected).
