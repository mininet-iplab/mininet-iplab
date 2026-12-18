# Cross-connects Beyond One Server

A Cross-connect joins Labs on one server; see
[Connecting Labs to a Cross-connect](web-ui.md#connecting-labs-to-a-cross-connect).
An **Uplink** extends it over VXLAN to another Mininet-IPLab server or to real routers
and switches, so their networks meet your Labs on the same segment.

> **VXLAN is unencrypted.** Anyone on the path can read the traffic. Use a network you
> trust, or a VPN you already run.

## Before you start

- **Set this server's Uplink address** in **Server settings → Network**: the address the
  far end reaches this machine on. **Add Uplink…** stays disabled until it is set.
- **Open the UDP port**, 4789 by default, in both directions. See
  [Ports for VXLAN Uplinks](install.md#ports-for-vxlan-uplinks).

## Add an Uplink

On the Cross-connects page, open the Cross-connect's menu and choose **Add Uplink…**.

| Field | What to enter |
|---|---|
| Far end | Another Mininet-IPLab server, or real equipment |
| Far end address | The IPv4 or IPv6 address the far end sends from |
| VNI | The tunnel's number, the same on both ends. Each VNI is used once per server |
| UDP port | The same on both ends. Default 4789 |
| MTU | Leave empty for 1450 (IPv4) or 1430 (IPv6). Use a lower value over a VPN |

The dialog also shows the values to give the far end. On another server, its Instructor
adds an Uplink back to yours with the same VNI, port and MTU.

Every Lab on the Cross-connect takes the smallest MTU of its Uplinks.

## Real equipment

After you add an equipment Uplink, choose the device and copy its config: Linux,
MikroTik RouterOS 7, or a plain list of values for anything else that supports
static VXLAN peers. **Uplink…** in its menu shows it again.

DHCP server replies and Router Advertisements are kept from leaving through an equipment
Uplink, so a Learner's DHCP server cannot disturb your real network. If a lesson needs
them to cross, turn on **Pass DHCP and Router Advertisements** in the Uplink's menu, and
turn it off afterwards. Uplinks between servers always carry them.

## A class over several servers

Make one server the **hub** and give it one Uplink to each of the others, the
**spokes**:

```text
        spoke 1                 spoke 2                 spoke 3
   (Cross-connect class1)  (Cross-connect class1)  (Cross-connect class1)
            \                      |                      /
      Uplink VNI 101          Uplink VNI 102          Uplink VNI 103
              \                    |                    /
               +------------ hub server ---------------+
                       Cross-connect class1
```

1. On the hub, add an Uplink to each spoke, each with its own VNI, such as 101, 102 and
   103.
2. On each spoke, add one Uplink to the hub with its VNI.
3. On the hub only, turn on **This server is the hub** in the Cross-connect's menu.

All Labs on all servers now share one segment.

- **Choose a stable Linux server as the hub**, with an address every spoke can reach.
  All traffic between spokes passes through it, and they lose each other when it stops.
  A server behind a NAT, such as a dev container under OrbStack, can only be a spoke.
  Equipment is never the hub.
- **Use one MTU for the whole class**: the smallest that any tunnel needs. With different
  values, pings work but large transfers stall.
- **Run the same version** of Mininet-IPLab, and the same `MNIPLAB_CROSSCONNECT_RSTP`
  setting, on every server.
- **For more than about ten servers**, let a hub be a spoke of another hub.

**Spare paths.** An extra Uplink between two spokes makes a ring. RSTP blocks one of the
server Uplinks in it and keeps it as a spare, which takes over in about 5 seconds if the
path in use fails.
A ring that RSTP cannot see, such as one through equipment, is cut by disabling an
Uplink, shown as *ring found*.

After a Lab connects or an Uplink is enabled, allow about 4 seconds before traffic
flows.

## States

| Shown on an Uplink | Meaning | What to do |
|---|---|---|
| far end up | Traffic arrives from the far end | |
| no frames yet | Equipment has not sent anything | Check its config, and the port |
| quiet | Equipment sent nothing for 2 minutes or more | Nothing, if it is idle |
| DOWN | The other server has not been heard for 45 seconds | Check that server, its Uplink, and the port in both directions |
| SPARE · blocked by RSTP | A second path, kept in reserve | Nothing |
| DISABLED | You switched it off. Its settings are kept | **Enable Uplink** |
| DISABLED · ring found | The server switched it off because two paths join the same servers | Remove the extra Uplink, then **Enable Uplink** |

| Shown on a Cross-connect | Meaning | What to do |
|---|---|---|
| DUPLICATE | Two Labs, or a Lab and the far end, use the same address, or two Labs the same AS number | Change one, or keep it if the lesson needs it |
| No hub is set | Servers are joined and none is the hub | Turn on **This server is the hub** on the server the others connect to |
| Another server is acting as the hub | More than one server is set as the hub | Keep it on one server only |

Labs beyond an Uplink are not checked for duplicates when they connect. A shared address
shows as **DUPLICATE** once the far end is seen using it; a shared AS number is not
detected.

## API

The routes are in [web-ui.md](web-ui.md#cross-connects).
