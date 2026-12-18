"""Raw frames and probes sent out of an Uplink: keepalives, address probes and ring probes.
"""

import ipaddress
import random
import socket
import struct
from typing import Sequence

from mniplab.crossconnect import commands, naming
from mniplab.crossconnect.values import CrossConnectName, FarEnd, MemberAddress, Vni
from mniplab.errors import LinkError
from mniplab.logging import get_logger

logger = get_logger(__name__)


#: The destination of a keepalive frame: a locally administered multicast MAC, which a switch never learns as a source.
KEEPALIVE_MAC = bytes.fromhex('034d4c4b4100')

#: The EtherType of a keepalive frame: IEEE 802 local experimental.
ETHERTYPE_KEEPALIVE = 0x88B5

#: The payload of a keepalive frame, before it is padded to the Ethernet minimum.
_KEEPALIVE_MARKER = b'mniplab-keepalive'

#: The length a keepalive frame is padded to: the Ethernet minimum without its checksum.
_KEEPALIVE_FRAME_LENGTH = 60

#: The payload of an equipment Uplink's keepalive datagram: one byte, which the far end's VXLAN drops as too short.
_KEEPALIVE_PAYLOAD = b'\x00'

#: The destination MAC of a ring probe, the same on every server.
_RING_PROBE_DEST_MAC = bytes.fromhex('034d4c505200')

#: The EtherType of a ring probe, which is not the keepalive's.
ETHERTYPE_RING_PROBE = 0x88B6

#: The payload a ring probe begins with.
_RING_PROBE_MARKER = b'mniplab-ring-probe'

#: A ring probe's length in bytes, the shortest Ethernet frame without its checksum.
_RING_PROBE_FRAME_LENGTH = 60

#: The first three octets of a server's probe MAC: locally administered, unicast.
_RING_PROBE_SOURCE_PREFIX = bytes.fromhex('024d4c')

#: The EtherTypes of ARP and of IPv6.
_ETHERTYPE_ARP = 0x0806

_ETHERTYPE_IPV6 = 0x86DD

#: The ICMPv6 type of a Neighbour Solicitation, and the IPv6 next header that names ICMPv6.
_ICMPV6_NEIGHBOUR_SOLICITATION = 135

_ICMPV6_NEXT_HEADER = 58

#: The solicited-node prefix ff02::1:ff00:0; the last 24 bits of a target address follow it.
_SOLICITED_NODE_PREFIX = int(ipaddress.IPv6Address('ff02::1:ff00:0'))


def _keepalive_frame(source_mac: bytes) -> bytes:
    """Return a keepalive frame: to the keepalive MAC, from an Uplink's own MAC, padded to 60 bytes.

    Args:
        source_mac: The MAC of the Uplink's device.

    Returns:
        The Ethernet frame.
    """
    frame = KEEPALIVE_MAC + source_mac + struct.pack('!H', ETHERTYPE_KEEPALIVE) + _KEEPALIVE_MARKER
    return frame.ljust(_KEEPALIVE_FRAME_LENGTH, b'\x00')


def send_keepalive(name: CrossConnectName, vni: Vni) -> None:
    """Send one keepalive frame out of a Cross-connect's Uplink, through its tunnel.

    The frame is written straight to the Uplink's VXLAN device with a raw
    socket, not injected on the bridge, so it leaves even when RSTP blocks
    the Uplink's port and no Lab on this server sees it. The VXLAN device
    wraps it with the Uplink's VNI from the pinned source port, so it also
    refreshes a NAT's mapping of the flow. It is sent from the device's own
    MAC, and the far end's keepalive flow counts and drops it.

    Args:
        name: The Cross-connect's name; the frame goes to the device, not through its bridge.
        vni: The Uplink's VXLAN Network Identifier.

    Raises:
        LinkError: If the Uplink's device does not exist or has no MAC, or the frame was refused.
    """
    device = naming.uplink_device(vni)
    frame = _keepalive_frame(device_mac(device))
    try:
        with socket.socket(socket.AF_PACKET, socket.SOCK_RAW) as sock:
            sock.bind((device, 0))
            sock.send(frame)
    except OSError as exc:
        raise LinkError(f"Could not send a keepalive on {device} of {name}: {exc}") from exc


def ring_probe_mac() -> bytes:
    """Return a MAC for a server's ring probes: locally administered, unicast and ours by its first three octets.

    Returns:
        Six bytes.
    """
    return _RING_PROBE_SOURCE_PREFIX + random.randbytes(3)


def _ring_probe_frame(source_mac: bytes) -> bytes:
    """Return a ring probe: to the probe MAC, from a server's own probe MAC, padded to 60 bytes.

    Args:
        source_mac: The server's probe MAC.

    Returns:
        The Ethernet frame.
    """
    frame = _RING_PROBE_DEST_MAC + source_mac + struct.pack('!H', ETHERTYPE_RING_PROBE) + _RING_PROBE_MARKER
    return frame.ljust(_RING_PROBE_FRAME_LENGTH, b'\x00')


def mac_text(mac: bytes) -> str:
    """Return a MAC as colon-separated hex, the way a flow matches it."""
    return ':'.join(f'{octet:02x}' for octet in mac)


def send_ring_probe(name: CrossConnectName, device: str, source_mac: bytes) -> None:
    """Send one ring probe out of a Cross-connect's Uplink, through its tunnel.

    The frame is injected on the bridge from the controller and output to the
    Uplink's port only, so no Lab on this server sees it.

    Args:
        name: The Cross-connect's name, whose bridge and Uplink must exist.
        device: The Uplink's device name.
        source_mac: This server's probe MAC.

    Raises:
        LinkError: If the Uplink has no OpenFlow port yet, or the frame was refused.
    """
    ofport = commands.ofport(device)
    commands.ofctl_checked('packet-out', naming.bridge_name(name),
                   f'in_port=CONTROLLER,packet={_ring_probe_frame(source_mac).hex()},actions=output:{ofport}')


def send_keepalive_datagram(far_end: FarEnd) -> None:
    """Send one keepalive datagram to a far end's Uplink port, for an equipment Uplink.

    The datagram is one byte from an ephemeral port. The Uplink's rewrite sets
    its source port to ``port``, so it refreshes the NAT's mapping of the flow.
    No Ethernet frame is put on the device's network: the datagram reaches the
    device's VXLAN port alone, and the device drops it as too short.

    Args:
        far_end: The far end's address and the UDP port.

    Raises:
        OSError: If the datagram could not be sent.
    """
    family = socket.AF_INET6 if far_end.ipv6 else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as sock:
        sock.sendto(_KEEPALIVE_PAYLOAD, (far_end.address, far_end.port))


def _checksum(data: bytes) -> int:
    """Return the Internet checksum of some bytes: the one's complement of the sum of their 16-bit words.

    Args:
        data: The bytes; an odd count is padded with one zero byte.

    Returns:
        The checksum, a 16-bit value.
    """
    if len(data) % 2:
        data += b'\x00'
    total = sum(struct.unpack(f'!{len(data) // 2}H', data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def device_mac(device: str) -> bytes:
    """Return the MAC address of a network device on this Host machine.

    Args:
        device: The device's name.

    Returns:
        The six bytes of its MAC address.

    Raises:
        LinkError: If the device does not exist.
    """
    try:
        with open(f'/sys/class/net/{device}/address', encoding='ascii') as handle:
            return bytes.fromhex(handle.read().strip().replace(':', ''))
    except (OSError, ValueError) as exc:
        raise LinkError(f"Could not read the MAC address of {device}: {exc}") from exc


def _arp_probe(address: ipaddress.IPv4Address, source_mac: bytes) -> bytes:
    """Return an ARP request for an IPv4 address with sender 0.0.0.0, so no host learns the probe's source.

    Args:
        address: The address to probe for.
        source_mac: The MAC the probe is sent from, as an ARP probe's sender must be.

    Returns:
        The Ethernet frame, broadcast to the Uplink's segment.
    """
    ethernet = b'\xff' * 6 + source_mac + struct.pack('!H', _ETHERTYPE_ARP)
    arp = struct.pack('!HHBBH', 1, 0x0800, 6, 4, 1) + source_mac + bytes(4) + bytes(6) + address.packed
    return ethernet + arp


def _neighbour_probe(address: ipaddress.IPv6Address, source_mac: bytes) -> bytes:
    """Return a Neighbour Solicitation for an IPv6 address, from ``::`` to its solicited-node address.

    The message has no source link-layer address option, so no neighbour cache learns the probe's source.

    Args:
        address: The address to probe for.
        source_mac: The MAC the probe is sent from.

    Returns:
        The Ethernet frame, to the solicited-node multicast MAC.
    """
    solicited = ipaddress.IPv6Address(_SOLICITED_NODE_PREFIX | (int(address) & 0xFFFFFF))
    message = struct.pack('!BBHI', _ICMPV6_NEIGHBOUR_SOLICITATION, 0, 0, 0) + address.packed
    pseudo_header = (bytes(16) + solicited.packed + struct.pack('!I', len(message)) + bytes(3)
                     + bytes([_ICMPV6_NEXT_HEADER]))
    checksum = _checksum(pseudo_header + message)
    message = message[:2] + struct.pack('!H', checksum) + message[4:]
    ip6 = (struct.pack('!IHBB', 0x60000000, len(message), _ICMPV6_NEXT_HEADER, 255)
           + bytes(16) + solicited.packed + message)
    ethernet = b'\x33\x33' + solicited.packed[-4:] + source_mac + struct.pack('!H', _ETHERTYPE_IPV6)
    return ethernet + ip6


def send_address_probes(name: CrossConnectName, vni: Vni, addresses: Sequence[MemberAddress]) -> None:
    """Send one probe per address out of a Cross-connect's Uplink, so a far end that holds the address answers.

    Each probe is injected on the bridge from the controller and output to the
    Uplink's port only, so no Lab on this server sees it. It is sent from the
    Uplink device's own MAC, so two servers probing one segment never share a
    source and no switch between them sees one MAC move. A far end holding one
    of the addresses replies, and the counting flows count the reply. A failure is logged and
    is not raised, so a keepalive that runs the probes carries on.

    Args:
        name: The Cross-connect's name, whose bridge and Uplink must exist.
        vni: The Uplink's VXLAN Network Identifier.
        addresses: The addresses to probe for, IPv4 or IPv6.
    """
    if not addresses:
        return
    try:
        ofport = commands.ofport(naming.uplink_device(vni))
        source_mac = device_mac(naming.uplink_device(vni))
    except LinkError as exc:
        logger.warning(f"Could not send duplicate probes out of the Uplink on {name}: {exc}")
        return
    for address in addresses:
        parsed = ipaddress.ip_address(address)
        if isinstance(parsed, ipaddress.IPv6Address):
            frame = _neighbour_probe(parsed, source_mac)
        else:
            frame = _arp_probe(parsed, source_mac)
        try:
            commands.ofctl_checked('packet-out', naming.bridge_name(name),
                           f'in_port=CONTROLLER,packet={frame.hex()},actions=output:{ofport}')
        except LinkError as exc:
            logger.warning(f"Could not send a duplicate probe for {address} out of the Uplink on {name}: {exc}")
