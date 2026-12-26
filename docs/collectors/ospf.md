# OSPF

The `ospf` collector dispatches to a vendor-specific implementation. Only
`junos` is wired up today.

## Junos collection

- Runs `driver.cli(["show ospf neighbor"])`.
- Parses each line with the regex
  `^(\d+\.\d+\.\d+\.\d+)\s+(\S+)\s+(\S+)\s+(\d+\.\d+\.\d+\.\d+)`,
  yielding `(neighbor_ip, interface, state, router_id)`.

## What it produces

Per neighbor:

```json
{
  "address": "10.0.0.1",
  "interface": "ge-0/0/0.0",
  "state": "Full",
  "router_id": "10.255.0.1"
}
```

Action: `confirmed` if an `IPAddress` in the global table already documents
the address, whatever its mask, else `new`. The command only reports the
default routing instance, so an address that exists only inside a VRF is
not a match.

`object_repr` is
`OSPF neighbor <ip|markdown link> (RID: <router_id>)`.

## Apply behavior

- Reuse the matching `IPAddress`, or create one in the global table
  (auto-discovered tag). A new address takes the prefix length of the
  local interface named in the output, read from the addresses assigned to
  that interface in NetBox. It falls back to `/32` when the interface is
  not documented or none of its networks contains the neighbor.
- Several `IPAddress` rows for the same address are logged and skipped,
  unless exactly one of them is a `/32`.
- Record a single `JournalEntry` per device summarizing all neighbors.
- If `netbox_routing` is installed, look up the device's
  `OSPFInstance` and log it (no row creation today).

## Limitations

- IPv4 only (the regex requires dotted-quad addresses).
- No `OSPFNeighbor` row creation; the integration with `netbox-routing`
  is currently informational. Extending it requires registering an
  `OSPFNeighbor` model and adapting `_ospf_routing_integration()`.
- Only Junos is supported. Adding another vendor requires implementing a
  new `_ospf_<vendor>()` method and registering it in the collector's
  vendor dispatch map.
