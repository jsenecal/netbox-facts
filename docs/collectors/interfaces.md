# Interfaces

The `interfaces` collector reconciles physical and logical interface state,
LAG membership, IP addresses, prefixes, and (where applicable) VRF
assignment.

## NAPALM calls

- `driver.get_interfaces()` for physical / logical port data and
  attributes.
- `driver.get_interfaces_ip()` for IP-per-interface data on drivers that
  do not return logical-interface data inline.
- `driver.get_network_instances()` for VRF resolution.

The bundled `EnhancedJunOSDriver.get_interfaces()` returns a
`logical_interfaces` sub-dict, which lets the collector go through a
richer code path that also captures LAG (`aenet`) membership and per-LU
VRF binding.

## Auto-create behavior

Interfaces seen on the device but missing in NetBox are auto-created with:

- type inferred by `detect_interface_type()`:
    - `lag` for `ae*` (no dot)
    - `virtual` for names containing a dot (logical units), or starting
      with `lo`, `irb`, `vlan`
    - `other` otherwise
- `description`, `enabled`, `mtu` populated from NAPALM data when
  available
- parent set to the physical interface for sub-interfaces
- the **Automatically Discovered** tag

A detect-only run creates nothing and records an `interface` entry with
the same attributes instead, so an interface created by applying the
entry is identical to one created by a run that applies directly. These
attributes are only used at creation: existing interfaces keep theirs.

## What it produces

For each physical interface with a MAC:

```json
{
  "interface": "ge-0/0/0",
  "mac_address": "aa:bb:cc:11:22:33",
  "is_enabled": true,
  "speed": 1000,
  "mtu": 9000,
  "is_up": true
}
```

Action:

- `new` if NetBox has no such `MACAddress`, or has one that belongs to no
  interface yet.
- `confirmed` if the MAC already belongs to this interface.
- `changed` if it belongs to another interface, which is recorded as
  `device_interface` in the current values.

Apply links the MAC to the interface as `device_interface` (one-to-one)
and sets `discovery_method = interfaces`. Only a `changed` entry takes a
MAC away from another interface.

A MAC can belong to one interface only. When several interfaces of a
device report the same one (a LAG and its members, or platforms with a
single system MAC), it stays with the interface that already holds it as
long as that one still reports it, and the others are `confirmed` with
the holder in their current values.

For LAG members (Junos `aenet` family):

```json
{"interface": "ge-0/0/0.0", "lag_parent": "ae0"}
```

Action: `confirmed` / `changed` / `new` based on the current `lag` FK.
Apply auto-creates the `aeN` interface if necessary and sets `lag`.

For each IP discovered on a logical interface:

```json
{
  "logical_interface": "ge-0/0/0.0",
  "ip_address": "10.0.0.1/30",
  "vrf": "VRF_A",
  "prefix": "10.0.0.0/30"
}
```

Action: `new`, `changed` (the IP is auto-discovered and moves to another
interface of the same device, or is in conflict, see below), or
`confirmed`. Apply creates the `Prefix` (for
non-host routes) and the `IPAddress`, both tagged auto-discovered.

An address that another device already holds is never taken away from it:

- Where NetBox allows duplicates, each device gets its own `IPAddress`.
  That is the case when uniqueness is not enforced (`ENFORCE_GLOBAL_UNIQUE`,
  or the VRF's own setting), and when every record of the address has a
  shared role such as `anycast` or `vrrp`, which the new record takes over.
- An address assigned to an FHRP group is confirmed and left there.
- Otherwise the entry is a conflict: a warning is logged, and the entry is
  recorded as `changed` with the current holder and stays pending, also in
  a run that applies directly. Applying it fails with the same message.
  Resolve it in NetBox: unassign the old record if the address really
  moved, or give it a shared role if it is on both devices.

The same applies to an address designated as the primary or out-of-band IP
of another device. Within one device, addresses keep following their
interface, primary ones included.

IPv6 link-local addresses (`fe80::/10`) are not collected: every link
reuses the range, so they would all share one meaningless prefix. IPv4
link-local addresses (`169.254.0.0/16`) are collected like any other.

For each VRF the collector cannot find in NetBox, an entry is recorded
with `object_repr = "VRF <name>"` and action `new`. Apply creates the
VRF row.

## Stale IP detection

After processing, `_detect_stale_ips()` finds every `IPAddress` assigned
to one of the device's virtual-chassis interfaces and tagged
auto-discovered, then flags any that were not visited this run as
`stale`. Apply unassigns the IP (sets `assigned_object = None`).

IPv6 link-local addresses recorded by earlier versions are never flagged,
since the collector no longer looks for them. Delete them, and the
`fe80::` prefixes created with them, by hand if they are not wanted.

## VRP / generic fallback

Drivers without enhanced logical-interface data (most non-Junos drivers)
go through `_interfaces_ip_generic()`, which walks
`get_interfaces_ip()` directly and pulls VRFs from the resolved network
instances. The same entry/apply shape is used.
