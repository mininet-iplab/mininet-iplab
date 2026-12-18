"""Open vSwitch flows on a Cross-connect's bridge, and the counters they keep.

The flows keep DHCP and Router Advertisements off an equipment Uplink, count the
addresses and keepalives heard on an Uplink, and send and count ring probes.
"""

import re
import zlib
from typing import Dict, List, Optional, Sequence, Tuple

from mniplab.crossconnect import commands, frames, naming
from mniplab.crossconnect.values import CrossConnectName, MemberAddress, Vni
from mniplab.errors import LinkError


#: The priority of the filter's flows, above the bridge's normal forwarding.
_FILTER_PRIORITY = 100

#: The matches the filter keeps to the other members: DHCPv4 server replies (UDP source 67),
#: DHCPv6 server replies (UDP source 547) and ICMPv6 Router Advertisements (type 134).
_FILTER_MATCHES = (('udp', 'tp_src=67'), ('udp6', 'tp_src=547'), ('icmp6', 'icmp_type=134'))

#: The priority of the counting flows: above the bridge's normal forwarding. They match ARP and
#: Neighbour Solicitations and Advertisements only, so they never overlap the filter's matches.
_COUNT_PRIORITY = 200

#: The field of a counting flow's match that names its address, in a dump of the flows.
_ADDRESS_FIELD_PATTERN = re.compile(r'\b(?:arp_spa|ipv6_src|nd_target)=([0-9A-Fa-f:.]+)')

#: The packet count of a flow in a dump of the flows.
_PACKETS_PATTERN = re.compile(r'\bn_packets=(\d+)')

#: The OpenFlow port a flow matches, in a dump of the flows.
_IN_PORT_PATTERN = re.compile(r'\bin_port=(\d+)')

#: The priority of a server Uplink's keepalive flow: above the counting flows, so nothing else matches a keepalive.
_KEEPALIVE_PRIORITY = 300

#: Priority of the flows that count a server's own probe coming back.
_RING_RETURN_PRIORITY = 360

#: Priority of the flows that pass a probe from one Uplink to the others.
_RING_FORWARD_PRIORITY = 350

#: Priority of the flow that drops a probe from anywhere else, which is every Lab member.
_RING_DROP_PRIORITY = 340


def filter_cookie(name: CrossConnectName) -> int:
    """Return the cookie of a Cross-connect's DHCP and RA filter, a value that is the same on every run for that name.

    The cookie is a CRC-32 of the name behind its own prefix, so a filter left on a bridge by an
    earlier run is found, and deleted, by the same cookie.

    Args:
        name: The Cross-connect's name.

    Returns:
        The cookie, a 32-bit value.
    """
    return zlib.crc32(f'filter {name}'.encode('ascii'))


def install_dhcp_ra_filter(name: CrossConnectName, ports: List[str], blocked: List[str]) -> None:
    """Make a Cross-connect's DHCP and RA filter: server replies and Router Advertisements reach every port but the blocked ones.

    The filter is the flows of the equipment Uplinks with the Pass DHCP and RA
    flag off. For each port of the segment, a DHCPv4 server reply, a DHCPv6
    server reply and a Router Advertisement arriving from it are output to
    every other port except the blocked ones. Everything else keeps the
    bridge's normal forwarding. Any filter already on the bridge is deleted
    first, by the Cross-connect's cookie, so the flows always match the ports
    given; with nothing blocked, none are installed.

    Args:
        name: The Cross-connect's name, whose bridge must exist.
        ports: Every port of the bridge that carries the segment: the member ends and each Uplink's device.
        blocked: The ports of ``ports`` that are equipment Uplinks with the flag off.

    Raises:
        LinkError: If a port has no OpenFlow port yet, or a flow was refused.
    """
    bridge = naming.bridge_name(name)
    remove_dhcp_ra_filter(name)
    if not blocked:
        return
    ofports = {port: commands.ofport(port) for port in ports}
    blocked_ofports = {ofports[port] for port in blocked}
    for ofport in ofports.values():
        others = [f'output:{other}' for other in ofports.values() if other != ofport and other not in blocked_ofports]
        actions = ','.join(others) or 'drop'
        for protocol, field in _FILTER_MATCHES:
            commands.ofctl_checked('add-flow', bridge,
                           f'cookie=0x{filter_cookie(name):x},priority={_FILTER_PRIORITY},{protocol},'
                           f'in_port={ofport},{field},actions={actions}')


def _delete_flows_with_cookie(name: CrossConnectName, cookie: int) -> None:
    """Delete the flows of a Cross-connect's bridge that carry one cookie, and no others.

    A Cross-connect with no bridge holds no flows, so it is left alone.

    Args:
        name: The Cross-connect's name.
        cookie: The cookie the flows carry.

    Raises:
        LinkError: If Open vSwitch refused to delete the flows.
    """
    bridge = naming.bridge_name(name)
    if commands.ovs('br-exists', bridge).returncode == commands.OVS_ABSENT:
        return
    commands.ofctl_checked('del-flows', bridge, f'cookie=0x{cookie:x}/-1')


def remove_dhcp_ra_filter(name: CrossConnectName) -> None:
    """Delete a Cross-connect's DHCP and RA filter: the flows that carry the filter's cookie, and no others.

    A Cross-connect with no bridge holds no flows, so it is left alone.

    Args:
        name: The Cross-connect's name.

    Raises:
        LinkError: If Open vSwitch refused to delete the flows.
    """
    _delete_flows_with_cookie(name, filter_cookie(name))


def counter_cookie(vni: Vni) -> int:
    """Return the cookie of an Uplink's counting flows, a value that is the same on every run for that VNI.

    The cookie is a CRC-32 of the VNI behind its own prefix, so it differs from
    the DHCP and RA filter's cookie and a flow left by an earlier run is found,
    and deleted, by the same cookie.

    Args:
        vni: The Uplink's VXLAN Network Identifier.

    Returns:
        The cookie, a 32-bit value.
    """
    return zlib.crc32(f'counter {vni}'.encode('ascii'))


def _counter_matches(address: MemberAddress) -> List[Tuple[str, str]]:
    """Return the matches of the flows that count one address's messages, as protocol and field pairs.

    Only messages a holder of the address sends are counted, never a probe that
    asks for it, so the far end's own probes do not look like a duplicate. An
    IPv4 address is counted on the ARP messages it sends. An IPv6 address is
    counted on the Neighbour Solicitations (type 135) it sends and the
    Advertisements (type 136) it sends or answers for, so three flows.

    Args:
        address: The address to count.

    Returns:
        One ``(protocol, field)`` pair per flow.
    """
    if not address.ipv6:
        return [('arp', f'arp_spa={address}')]
    return [('icmp6', f'icmp_type=135,icmp_code=0,ipv6_src={address}')] + [
        ('icmp6', f'icmp_type=136,icmp_code=0,{field}={address}') for field in ('ipv6_src', 'nd_target')]


def install_address_counters(name: CrossConnectName, vni: Vni, addresses: Sequence[MemberAddress]) -> None:
    """Make a Cross-connect's counting flows for the given addresses, on its Uplink's port.

    The flows match a message arriving from the Uplink and send it to the
    bridge's normal forwarding, so traffic is unchanged; they only count. Any
    counting flows already on the bridge are deleted first, by the Cross-connect's
    cookie, so the flows always match the addresses given and their counts start
    again from zero. An empty list leaves the bridge with none.

    Args:
        name: The Cross-connect's name, whose bridge must exist.
        vni: The Uplink's VXLAN Network Identifier.
        addresses: The addresses to count, IPv4 or IPv6.

    Raises:
        LinkError: If the Uplink has no OpenFlow port yet, or a flow was refused.
    """
    bridge = naming.bridge_name(name)
    remove_address_counters(name, vni)
    if not addresses:
        return
    ofport = commands.ofport(naming.uplink_device(vni))
    cookie = counter_cookie(vni)
    for address in sorted(set(addresses)):
        for protocol, field in _counter_matches(address):
            commands.ofctl_checked('add-flow', bridge,
                           f'cookie=0x{cookie:x},priority={_COUNT_PRIORITY},{protocol},'
                           f'in_port={ofport},{field},actions=NORMAL')


def remove_address_counters(name: CrossConnectName, vni: Vni) -> None:
    """Delete a Cross-connect's counting flows: the flows that carry the counting cookie, and no others.

    Args:
        name: The Cross-connect's name.
        vni: The Uplink's VXLAN Network Identifier.

    Raises:
        LinkError: If Open vSwitch refused to delete the flows.
    """
    _delete_flows_with_cookie(name, counter_cookie(vni))


def parse_address_counts(listing: str) -> Dict[str, int]:
    """Return how many packets a dump of counting flows has matched, per address.

    Each flow adds its packet count to the total of the address its match names.
    One neighbour message can match two flows of one address, so a total may
    exceed the messages seen; only whether a total is above zero is used. Lines
    that name no address, and addresses that do not parse, are left out.

    Args:
        listing: The output of ``ovs-ofctl dump-flows`` for a Cross-connect's counting flows.

    Returns:
        The total packet count for each address, in its normal form.
    """
    counts: Dict[str, int] = {}
    for line in listing.splitlines():
        named = _ADDRESS_FIELD_PATTERN.search(line)
        packets = _PACKETS_PATTERN.search(line)
        if named is None or packets is None:
            continue
        try:
            address = MemberAddress(named.group(1))
        except ValueError:
            continue
        counts[address] = counts.get(address, 0) + int(packets.group(1))
    return counts


def address_counts(name: CrossConnectName, vni: Vni) -> Dict[str, int]:
    """Return how many packets a Cross-connect's counting flows have matched, per address, since they were installed.

    A bridge with no counting flows, or one the Host machine does not show, counts nothing.

    Args:
        name: The Cross-connect's name.
        vni: The Uplink's VXLAN Network Identifier.

    Returns:
        The total packet count for each counted address; empty when there are none.
    """
    try:
        listing = commands.run(['ovs-ofctl', 'dump-flows', naming.bridge_name(name),
                        f'cookie=0x{counter_cookie(vni):x}/-1'], commands.OVS_TIMEOUT)
    except LinkError:
        return {}
    if listing.returncode != 0:
        return {}
    return parse_address_counts(listing.stdout)


def keepalive_cookie(vni: Vni) -> int:
    """Return the cookie of an Uplink's keepalive flow, a value that is the same on every run for that VNI.

    The cookie is a CRC-32 of the VNI behind its own prefix, so it differs from
    the DHCP and RA filter's and the counting flows' cookies.

    Args:
        vni: The Uplink's VXLAN Network Identifier.

    Returns:
        The cookie, a 32-bit value.
    """
    return zlib.crc32(f'keepalive {vni}'.encode('ascii'))


def install_keepalive_counter(name: CrossConnectName, vni: Vni) -> None:
    """Make the flow of a server Uplink's bridge that counts, and drops, the far end's keepalive frames.

    The flow matches a keepalive frame arriving on the Uplink's port and drops
    it, so no Lab sees one; its packet count is how often the far end has been
    heard through this Uplink's own tunnel. A flow already there is replaced,
    which starts the count again from zero.

    Args:
        name: The Cross-connect's name, whose bridge and Uplink must exist.
        vni: The Uplink's VXLAN Network Identifier.

    Raises:
        LinkError: If the Uplink has no OpenFlow port yet, or the flow was refused.
    """
    remove_keepalive_counter(name, vni)
    ofport = commands.ofport(naming.uplink_device(vni))
    commands.ofctl_checked('add-flow', naming.bridge_name(name),
                   f'cookie=0x{keepalive_cookie(vni):x},priority={_KEEPALIVE_PRIORITY},'
                   f'in_port={ofport},dl_type=0x{frames.ETHERTYPE_KEEPALIVE:x},'
                   f'dl_dst={":".join(f"{octet:02x}" for octet in frames.KEEPALIVE_MAC)},actions=drop')


def remove_keepalive_counter(name: CrossConnectName, vni: Vni) -> None:
    """Delete a Cross-connect's keepalive flow: the flows that carry its cookie, and no others.

    Args:
        name: The Cross-connect's name.
        vni: The Uplink's VXLAN Network Identifier.

    Raises:
        LinkError: If Open vSwitch refused to delete the flow.
    """
    _delete_flows_with_cookie(name, keepalive_cookie(vni))


def keepalive_count(name: CrossConnectName, vni: Vni) -> int:
    """Return how many keepalive frames a Cross-connect's keepalive flow has matched since it was installed.

    A bridge with no keepalive flow, or one the Host machine does not show, counts nothing.

    Args:
        name: The Cross-connect's name.
        vni: The Uplink's VXLAN Network Identifier.

    Returns:
        The flow's packet count.
    """
    try:
        listing = commands.run(['ovs-ofctl', 'dump-flows', naming.bridge_name(name),
                        f'cookie=0x{keepalive_cookie(vni):x}/-1'], commands.OVS_TIMEOUT)
    except LinkError:
        return 0
    if listing.returncode != 0:
        return 0
    return sum(int(packets) for packets in _PACKETS_PATTERN.findall(listing.stdout))


def ring_probe_cookie(name: CrossConnectName) -> int:
    """Return the cookie of a Cross-connect's probe forwarding and drop flows, a value that is the same on every run for that name.

    Args:
        name: The Cross-connect's name.

    Returns:
        The cookie, a 32-bit value.
    """
    return zlib.crc32(f'probe {name}'.encode('ascii'))


def ring_return_cookie(name: CrossConnectName) -> int:
    """Return the cookie of a Cross-connect's flows that count this server's own probe coming back.

    Args:
        name: The Cross-connect's name.

    Returns:
        The cookie, a 32-bit value.
    """
    return zlib.crc32(f'probe-return {name}'.encode('ascii'))


def remove_ring_probe_flows(name: CrossConnectName) -> None:
    """Delete a Cross-connect's ring probe flows: those carrying either probe cookie, and no others.

    Args:
        name: The Cross-connect's name.

    Raises:
        LinkError: If Open vSwitch refused to delete the flows.
    """
    _delete_flows_with_cookie(name, ring_probe_cookie(name))
    _delete_flows_with_cookie(name, ring_return_cookie(name))


def install_ring_probe_flows(name: CrossConnectName, devices: Sequence[str], source_mac: bytes) -> None:
    """Make a Cross-connect's ring probe flows over its Uplinks, replacing any already there.

    A probe arriving on an Uplink with this server's own MAC is counted and
    dropped: it has been round a ring. Any other probe on an Uplink is output
    to every other Uplink, and dropped when there is none. A probe from
    anywhere else, which is any Lab member, is dropped, so no Lab sees one.
    With no Uplink, no flow is installed.

    Args:
        name: The Cross-connect's name, whose bridge must exist.
        devices: The Uplinks' device names, each a port of the bridge.
        source_mac: This server's probe MAC.

    Raises:
        LinkError: If a device has no OpenFlow port yet, or a flow was refused.
    """
    remove_ring_probe_flows(name)
    if not devices:
        return
    bridge = naming.bridge_name(name)
    ofports = [commands.ofport(device) for device in devices]
    match = f'dl_type=0x{frames.ETHERTYPE_RING_PROBE:x}'
    for ofport in ofports:
        commands.ofctl_checked('add-flow', bridge,
                       f'cookie=0x{ring_return_cookie(name):x},priority={_RING_RETURN_PRIORITY},'
                       f'in_port={ofport},{match},dl_src={frames.mac_text(source_mac)},actions=drop')
    for ofport in ofports:
        others = ','.join(f'output:{other}' for other in ofports if other != ofport) or 'drop'
        commands.ofctl_checked('add-flow', bridge,
                       f'cookie=0x{ring_probe_cookie(name):x},priority={_RING_FORWARD_PRIORITY},'
                       f'in_port={ofport},{match},actions={others}')
    commands.ofctl_checked('add-flow', bridge,
                   f'cookie=0x{ring_probe_cookie(name):x},priority={_RING_DROP_PRIORITY},{match},actions=drop')


def ring_return_count(name: CrossConnectName, skip: Sequence[str] = ()) -> Optional[int]:
    """Return how many of this server's own probes have come back to a Cross-connect's bridge since its flows were installed.

    A bridge with no probe flows counts nothing (0). A read that fails or times
    out, or of a bridge the Host machine does not show, is unknown, never 0, so the
    caller can tell a busy switch from a quiet one. On a closed ring the switch
    is flooded and a read can take seconds or fail, so the count may reach the
    caller some intervals after the probe that went round.

    The count is read per Uplink port, and a port in ``skip`` adds nothing: the
    one RSTP is blocking takes its own probe back from round the ring.

    Args:
        name: The Cross-connect's name.
        skip: Device names of the Uplinks left out of the count. One that has no
            OpenFlow port is counted like the rest.

    Returns:
        The return flows' packet count, summed, or None when the read failed.
    """
    left_out = set()
    for device in skip:
        try:
            left_out.add(commands.ofport(device))
        except LinkError:
            pass
    try:
        listing = commands.run(['ovs-ofctl', 'dump-flows', naming.bridge_name(name),
                        f'cookie=0x{ring_return_cookie(name):x}/-1'], commands.OVS_TIMEOUT)
    except LinkError:
        return None
    if listing.returncode != 0:
        return None
    total = 0
    for line in listing.stdout.splitlines():
        packets = _PACKETS_PATTERN.search(line)
        port = _IN_PORT_PATTERN.search(line)
        if packets is not None and not (port is not None and int(port.group(1)) in left_out):
            total += int(packets.group(1))
    return total
