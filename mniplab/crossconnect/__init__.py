"""Cross-connects: Open vSwitch bridges in the Host machine's network connecting Labs.

A Cross-connect is an Open vSwitch bridge that carries the host-side ends of
External Interfaces from one or more Labs, so the Labs meet as if plugged into one
switch. It has no address and no other Host machine interface on it, so it never
carries traffic out of the Host machine, except through its Uplinks: VXLAN
tunnels, each to one far end, made of a device on the bridge and the firewall
rules and keepalive that let it cross a NAT. An equipment Uplink also has flows
on the bridge that keep DHCP and Router Advertisements off the tunnel. Server
Uplinks may run RSTP, which blocks a spare until the path in use fails; ring
probes, sent and counted by flows here, find a ring RSTP has not broken. This
package is the only place that runs the bridge and Uplink commands. Each module
changes for one reason:

* ``commands``: running ``ip``, ``ovs-vsctl`` and ``ovs-ofctl`` in the root namespace.
* ``naming``: the kernel names of a Cross-connect's bridge and Uplink devices.
* ``bridge``: the bridge and the Lab ends joined to it.
* ``uplink``: the Uplink device.
* ``stp``: the bridge's RSTP priority and root, and an Uplink port's state.
* ``flows``: Open vSwitch flows, cookies and counters.
* ``frames``: raw keepalive, address and ring probe frames.
* ``firewall``: the nftables source rewrite and the sender filter.
* ``values``: the validated values the service and the plumbing share (a name, a VNI, a far end, an Uplink's spec, an MTU, a member address, a host-side end); the plumbing takes these types alone.
* ``host``: :class:`~mniplab.crossconnect.host.CrossConnectHost`, the adapter the Cross-connect service holds.

The commands run in the root namespace, where the host-side ends live. Callers
import the module that owns the name they use.
"""
