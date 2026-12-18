## Transit ISP Lab Guide

Use this guide in the web UI while the Lab is running. In the Topology, click a Host or Router to open
its Terminal. Commands below run in that Node's Terminal.

### What you will learn

You run an Internet Service Provider, AS 64500. Another Group runs your customer, AS 64510, in
a Lab of its own: the Transit Customer Lab. Your two Labs meet over one Cross-connect, and you bring up
eBGP across it from your side while the customer's Group does the same from theirs. You will see
a session that needs both sides before it comes up, and routes that arrive only once it is up.

### The Lab at a glance

`srv1` – `isp2` – `isp1`, and from `isp1` a short line to a marker. That
line is an External Interface: the interface that leaves your Lab. It leads to the customer's Lab only
once the Instructor has connected the two Labs. Until then the marker reads *no carrier* and the
Interface has no carrier.

| Node / Interface | IPv4 | IPv6 |
|---|---|---|
| `srv1-eth0` | `203.0.113.10/24` | `2001:db8:100::10/64` |
| `isp2-eth0` | `203.0.113.1/24` | `2001:db8:100::1/64` |
| `isp2-eth1` | `10.50.0.2/30` | `2001:db8:50::2/64` |
| `isp1-eth0` | `10.50.0.1/30` | `2001:db8:50::1/64` |
| `isp1-eth1` (outside) | `100.64.0.1/29` | `2001:db8:ffff::1/64` |

The customer's border Router `ce1` will be `100.64.0.2` and `2001:db8:ffff::2`. The customer
owns `198.51.100.0/24` and `2001:db8:200::/64`.

Inside the ISP there is no routing protocol: `isp1` has static routes to `srv1`'s network, and
`isp2` sends everything else to `isp1`. `isp1` already runs BGP as AS 64500 and originates
`203.0.113.0/24` and `2001:db8:100::/64`, but it has no neighbour yet.

### 1. Look at the External Interface before it is connected

On `isp1`:

```bash
ip -br link show isp1-eth1
vtysh -c 'show bgp summary'
```

While the marker reads *no carrier*, `isp1-eth1` shows `LOWERLAYERDOWN` or `NO-CARRIER`: the
far end is not there yet. BGP lists no neighbour.

### 2. Configure the eBGP session

On `isp1`, add the customer as a neighbour in each address family:

```bash
vtysh -c 'configure terminal' \
  -c 'router bgp 64500' \
  -c 'neighbor 100.64.0.2 remote-as 64510' \
  -c 'neighbor 2001:db8:ffff::2 remote-as 64510' \
  -c 'address-family ipv4 unicast' -c 'neighbor 100.64.0.2 activate' -c 'exit-address-family' \
  -c 'address-family ipv6 unicast' -c 'neighbor 2001:db8:ffff::2 activate'
```

The Seed says `no bgp default ipv4-unicast`, so each neighbour carries only the family you
activate it in. Run `vtysh -c 'show bgp summary'` again: the neighbours sit in `Active` or
`Connect`, because nothing answers yet.

### 3. Meet the customer

Once the Instructor has connected the two Labs, the marker names the Cross-connect and reads *link up* and *far end up*, and `isp1-eth1` is `UP`.
The session also needs the customer's Group to have configured `ce1`. Watch it come up:

```bash
vtysh -c 'show bgp summary'
```

Within a few seconds of both sides being ready, `State/PfxRcd` shows `1` for each neighbour:
one prefix received per family. Read what arrived and where it was installed:

```bash
vtysh -c 'show ip route bgp'
vtysh -c 'show ipv6 route bgp'
```

`198.51.100.0/24` via `100.64.0.2` and `2001:db8:200::/64` via an `fe80::` address, both on
`isp1-eth1`. The IPv6 next hop is `ce1`'s link-local address on the shared Cross-connect: an eBGP
peer on the same link advertises it alongside `2001:db8:ffff::2`, and FRR prefers it.

### 4. Reach the customer

On `srv1`:

```bash
ping -c 3 198.51.100.10
ping -c 3 2001:db8:200::10
traceroute -n 198.51.100.10
```

The trace crosses `isp2`, `isp1`, then `100.64.0.2` on the customer's side. `isp2` knows nothing
about the customer: it follows its default route to `isp1`, which learned the way by BGP.

### 5. Watch the session across the Cross-connect

Open a Packet Capture on `isp1`'s `isp1-eth1` (from `isp1`'s menu, or by activating the
marker) and filter on `tcp port 179`. KEEPALIVEs cross every 3 seconds, the
`timers bgp 3 9` in the Seed. A Capture here also shows the other Labs on the same
Cross-connect, if the Instructor connected more than two.

### 6. When the Lab is disconnected

If the Instructor disconnects your Lab from the Cross-connect, the marker reads *no carrier* again.
Within 9 seconds, the hold time, the neighbours fall back to `Active` and the customer's routes
leave `isp1`'s table. Run `vtysh -c 'show bgp summary'` to watch it happen. Your configuration
stays: the session comes back by itself when the Labs are connected again.
