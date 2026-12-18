"""Config snippets for the far end of an equipment Uplink, rendered from fixed templates.

An Instructor pastes a snippet into a device's console, so each one is written
from that device's own documentation, which it cites in a comment. The
templates are seen from the device's side: its local VTEP is the far end, and
its remote VTEP is this server's Uplink address. The generic sheet lists the
same values for any device with static VTEPs, for equipment with no template.
"""

import ipaddress
from typing import Dict, List, Optional

#: The remote end shown when this server has no Uplink address set, so the Instructor sets it.
UNSET_REMOTE = '<this-server-uplink-address>'

#: Linux with iproute2. The port and MTU are set explicitly, since a Linux vxlan
#: otherwise uses its own default port and a MTU of 1500 when only ``local`` is given.
#: The interface is named from the VNI, and the add and the up are chained with ``&&``,
#: so a refused add stops the rest when the snippet is pasted.
_LINUX = """\
# Linux with iproute2, on the far end's host. Written from ip-link(8), the vxlan
# section: https://man7.org/linux/man-pages/man8/ip-link.8.html
# The host's firewall must accept UDP {port} from {remote}; this
# snippet adds no rule, since hosts differ.
ip link add mn-vx{vni} type vxlan id {vni} local {local} remote {remote} dstport {port} nolearning &&
  ip link set mn-vx{vni} mtu {mtu} up
# To put it on a bridge, add: ip link set mn-vx{vni} master <bridge>
"""

#: MikroTik RouterOS 7. ``local-address`` needs RouterOS 7.7 or later. The commands sit in
#: one script block, so a step the device refuses stops the rest. The braces are doubled
#: for :meth:`str.format`. ``{checksum_note}`` and ``{firewall}`` depend on the far end's family.
_ROUTEROS = """\
# MikroTik RouterOS 7, on the far end's router. Written from the VXLAN page of the
# RouterOS manual: https://help.mikrotik.com/docs/display/ROS/VXLAN
# The local-address parameter needs RouterOS 7.7 or later.
# The firewall line admits UDP {port} from {remote} alone, at the top of the input
# chain. It is placed by expression, not item number, since numbers shift as rules change.
{checksum_note}{{
/interface vxlan add name=mn-vx{vni} vni={vni} port={port} mtu={mtu} local-address={local}{checksum}
/interface vxlan vteps add interface=mn-vx{vni} remote-ip={remote}
{firewall} add chain=input protocol=udp src-address={remote} dst-port={port} action=accept place-before=[:pick [find chain=input] 0]
}}
# To put it on a bridge, add the interface to one with /interface bridge port add.
"""

#: The RouterOS comment above the block when the far end is IPv6, which needs a checksum.
_IPV6_CHECKSUM_NOTE = (
    '# IPv6 needs a non-zero outer UDP checksum, which RouterOS does not send by default.\n'
)

#: Any device with static VTEPs. Values only, since no two devices name them alike.
_GENERIC = """\
# Generic static-peer VXLAN, for equipment with no template. The values any device
# needs are those of RFC 7348, the VXLAN specification:
# https://www.rfc-editor.org/rfc/rfc7348
VNI:                       {vni}
UDP port (destination):    {port}; this server sends from UDP source port {port}
Local VTEP (this device):  {local}
Remote VTEP (this server): {remote}
MTU of the VXLAN interface: {mtu}
Multicast, EVPN, learning: none; the remote VTEP is a static peer
Encryption:                none; VXLAN is unencrypted
Firewall (this device):    accept UDP {port} from {remote}, above any rule that drops it
Outer UDP checksum:        required non-zero when the underlay is IPv6
"""

#: The devices offered, in the order the dialog lists them: (id, label, template).
DEVICES = (
    ('linux', 'Linux with iproute2', _LINUX),
    ('routeros', 'MikroTik RouterOS 7', _ROUTEROS),
    ('generic', 'Generic static-peer VXLAN', _GENERIC),
)


def render(*, vni: int, port: int, far_end: str, mtu: int, remote: Optional[str]) -> List[Dict[str, str]]:
    """Render every device's snippet for one equipment Uplink.

    Args:
        vni: The VXLAN Network Identifier.
        port: The UDP port both ends use.
        far_end: The far end's address, which the device's local VTEP is.
        mtu: The MTU the VXLAN interface is given.
        remote: This server's Uplink address, the device's remote VTEP, or None
            when it is not set; the placeholder is shown instead.

    Returns:
        One entry per device, in :data:`DEVICES` order: its ``device`` id,
        its ``label`` and the rendered ``text``.
    """
    ipv6 = ipaddress.ip_address(far_end).version == 6
    fields = {
        'vni': vni,
        'port': port,
        'local': far_end,
        'remote': remote if remote is not None else UNSET_REMOTE,
        'mtu': mtu,
        'firewall': '/ipv6 firewall filter' if ipv6 else '/ip firewall filter',
        'checksum': ' checksum=yes' if ipv6 else '',
        'checksum_note': _IPV6_CHECKSUM_NOTE if ipv6 else '',
    }
    return [
        {'device': device, 'label': label, 'text': template.format(**fields)}
        for device, label, template in DEVICES
    ]
