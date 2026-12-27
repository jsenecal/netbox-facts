# BGP

The `bgp` collector ingests BGP neighbor data and, when the
[netbox-routing](https://github.com/netbox-community/netbox-routing) plugin
is installed, populates `BGPRouter`, `BGPScope`, and `BGPPeer` rows in
addition to creating the peer IP and ASN.

## NAPALM call

- `driver.get_bgp_neighbors_detail()`. Returns a nested dict keyed by VRF
  name, then by remote AS.

## What it produces

For every peer in every VRF, a peer-IP entry:

```json
{
  "remote_address": "10.0.0.2",
  "remote_as": 65002,
  "vrf": "VRF_A",
  "state": "up"
}
```

`remote_address` is matched against NetBox by host, in the resolved VRF
(or the global table) only. The mask is ignored, so a peer documented with
its interface mask, such as `10.0.0.2/30`, is recognized.

Action: `confirmed` if an `IPAddress` documents that host in the resolved
VRF, else `new`. If several do, the one with the host mask (`/32` or
`/128`) is used.

A separate entry is emitted for every unknown VRF
(`object_repr = "VRF <name>"`, action `new`). Apply creates the VRF.

## Apply behavior

- Get-or-create an `ASN` for the remote AS. Requires that at least one
  `RIR` exists in NetBox; if none exists, the ASN creation is skipped
  with a warning. So is a number that is not a valid AS, such as the 0
  some drivers report for a missing value.
- Reuse the `IPAddress` documenting the host in the resolved VRF, or
  create it as a `/32` (IPv4) or `/128` (IPv6), tagged auto-discovered.
- Record a `JournalEntry` summarizing the peer when the IP is new.

## netbox-routing integration

If `netbox_routing` can be imported, after processing all peers the
collector additionally records:

- `BGPRouter` (`object_repr = "BGPRouter <device>"`) keyed by
  `(device, local_asn)`.
- One `BGPScope` per VRF (`object_repr = "BGPScope <device> <vrf|global>"`)
  keyed by `(router, vrf)`.
- One `BGPPeer` per peer (`object_repr = "BGPPeer <ip> AS<asn>"`) keyed by
  `(scope, peer_ip)`. An existing peer for that address is reused, named
  or not.

The local AS is the one most global-table peers report, so that a per-peer
`local-as` override does not decide it. VRF peers are only consulted when
no global-table peer reports a valid AS. The routing integration is skipped,
with a warning, when:

- Peers are evenly split between several ASes.
- The device already has an unnamed `BGPRouter` in a different AS.
  netbox-routing allows only one unnamed router per device; correct, name
  or delete it, then run the collection again.

In detect-only mode these entries reflect what would be created, down to
the peers of a router or scope that does not exist yet. In apply
mode the rows are written immediately, all tagged
**Automatically Discovered**.

The dedicated apply handlers
(`_apply_bgp_router_entry`, `_apply_bgp_scope_entry`,
`_apply_bgp_peer_routing_entry`) re-run the same `get_or_create` chain,
so a pending detect-only entry can be applied later just like the inline
path. Each handler creates whatever its object hangs off, so applying a
`BGPPeer` entry alone also creates its router and scope.

## Without netbox-routing

The collector still produces peer-IP entries and creates the
`IPAddress` / `ASN` rows. The routing integration block is skipped with a
single info-level log.

To enable the integration:

```bash
pip install "netbox-facts[routing]"
```

then add `netbox_routing` to `PLUGINS` and migrate.

## Skip conditions

- Empty `remote_address`.
- Unparseable IP (logged as a warning, peer skipped).
- Unknown VRF (the missing-VRF entry is recorded; peers in that VRF are
  skipped this run).
- Several `IPAddress` rows for the same host in one VRF, unless exactly one
  of them has the host mask (logged, skipped, manual cleanup expected).
