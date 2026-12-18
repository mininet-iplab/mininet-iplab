## Transit Customer Lab Guide

Use this guide in the web UI while the Lab is running. In the Topology, click a Host or Router to open
its Terminal. Commands below run in that Node's Terminal.

### What you will learn

You run a customer network, AS 64510, that buys transit from an ISP. Another Group runs that
ISP, AS 64500, in a Lab of its own: the Transit ISP Lab. Your two Labs meet over one Cross-connect, and
you bring up eBGP across it from your side while the ISP's Group does the same from theirs. You
will see a session that needs both sides before it comes up, and the ISP's routes arrive once
it is up.

### The Lab at a glance

`pc1` – `ce1`, and from `ce1` a short line to a marker. That line is an
External Interface: the interface that leaves your Lab. It leads to the ISP's Lab only once the
Instructor has connected the two Labs. Until then the marker reads *no carrier* and the Interface
has no carrier.

| Node / Interface | IPv4 | IPv6 |
|---|---|---|
| `pc1-eth0` | `198.51.100.10/24` | `2001:db8:200::10/64` |
| `ce1-eth0` | `198.51.100.1/24` | `2001:db8:200::1/64` |
| `ce1-eth1` (outside) | `100.64.0.2/29` | `2001:db8:ffff::2/64` |

The ISP's border Router `isp1` will be `100.64.0.1` and `2001:db8:ffff::1`. The ISP serves
`203.0.113.0/24` and `2001:db8:100::/64`, where its server `srv1` is `203.0.113.10`.

`ce1` already runs BGP as AS 64510 and originates `198.51.100.0/24` and `2001:db8:200::/64`,
but it has no neighbour yet.

### 1. Look at the External Interface before it is connected

On `ce1`:

```bash
ip -br link show ce1-eth1
vtysh -c 'show bgp summary'
```

While the marker reads *no carrier*, `ce1-eth1` shows `LOWERLAYERDOWN` or `NO-CARRIER`: the
far end is not there yet. BGP lists no neighbour. On `pc1`, `ping -c 2 203.0.113.10`
fails: `ce1` has no route there.

### 2. Configure the eBGP session

On `ce1`, add the ISP as a neighbour in each address family:

```bash
vtysh -c 'configure terminal' \
  -c 'router bgp 64510' \
  -c 'neighbor 100.64.0.1 remote-as 64500' \
  -c 'neighbor 2001:db8:ffff::1 remote-as 64500' \
  -c 'address-family ipv4 unicast' -c 'neighbor 100.64.0.1 activate' -c 'exit-address-family' \
  -c 'address-family ipv6 unicast' -c 'neighbor 2001:db8:ffff::1 activate'
```

The Seed says `no bgp default ipv4-unicast`, so each neighbour carries only the family you
activate it in. Run `vtysh -c 'show bgp summary'` again: the neighbours sit in `Active` or
`Connect`, because nothing answers yet.

### 3. Meet the ISP

Once the Instructor has connected the two Labs, the marker names the Cross-connect and reads *link up* and *far end up*, and `ce1-eth1` is `UP`.
The session also needs the ISP's Group to have configured `isp1`. Watch it come up:

```bash
vtysh -c 'show bgp summary'
```

Within a few seconds of both sides being ready, `State/PfxRcd` shows `1` for each neighbour:
one prefix received per family. Read what arrived:

```bash
vtysh -c 'show ip route bgp'
vtysh -c 'show ipv6 route bgp'
```

`203.0.113.0/24` via `100.64.0.1` and `2001:db8:100::/64` via an `fe80::` address, both on
`ce1-eth1`. The IPv6 next hop is `isp1`'s link-local address on the shared Cross-connect: an eBGP
peer on the same link advertises it alongside `2001:db8:ffff::1`, and FRR prefers it.

### 4. Reach the ISP's server

On `pc1`:

```bash
ping -c 3 203.0.113.10
ping -c 3 2001:db8:100::10
traceroute -n 203.0.113.10
```

The trace crosses `ce1`, then `100.64.0.1` on the ISP's side, then the ISP's own Routers.

### 5. Watch the session across the Cross-connect

Open a Packet Capture on `ce1`'s `ce1-eth1` (from `ce1`'s menu, or by activating the
marker) and filter on `tcp port 179`. KEEPALIVEs cross every 3 seconds, the
`timers bgp 3 9` in the Seed.

### 6. When the Lab is disconnected

If the Instructor disconnects your Lab from the Cross-connect, the marker reads *no carrier* again.
Within 9 seconds, the hold time, the neighbours fall back to `Active` and the ISP's routes leave
`ce1`'s table; `pc1` loses `srv1`. Your configuration stays: the session comes back by itself
when the Labs are connected again.
