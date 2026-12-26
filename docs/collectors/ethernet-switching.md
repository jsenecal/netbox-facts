# Ethernet Switching Tables

The `ethernet_switching` collector ingests learned MACs from a switch's
forwarding table.

## NAPALM call

- `driver.get_mac_address_table()`.

## What it produces

For each MAC table entry:

```json
{
  "mac": "aa:bb:cc:11:22:33",
  "interface": "ge-0/0/12",
  "vlan": 100
}
```

Action:

- `new` when no `MACAddress` exists for the address.
- `changed` when it exists but is not linked to this interface yet: the
  MAC moved, or this switch had not reported it before.
- `confirmed` when it is already linked to this interface.

For a known MAC, `current_values` names every interface it is linked to.
Ports on other devices are prefixed with the device name:

```json
{
  "mac": "AA:BB:CC:11:22:33",
  "interface": "ge-0/0/3, core1:ae0"
}
```

`object_repr` is
`MACAddress <mac> on <interface markdown link>`.

## Apply behavior

- Get-or-create the `MACAddress` (tagged auto-discovered if new).
- Add the local interface to `MACAddress.interfaces`. Links to interfaces
  the MAC was seen on before are kept.
- Set `discovery_method = ethernet_switching` and refresh `last_seen`.

## Skip conditions

- The device flags the row as static, or as not active. Those are not
  learned MACs: they include port-security and system addresses, and
  multicast groups on NX-OS over SSH. The run logs how many rows it
  skipped. A row whose driver reports neither flag is ingested.
- MAC or interface name is empty.
- The interface name does not match `valid_interfaces_re`.
- The interface does not exist in NetBox (logged warning, skipped).
- Duplicate `MACAddress` rows exist for the address (logged warning,
  manual cleanup expected).
