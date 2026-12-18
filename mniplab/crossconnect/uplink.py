"""The Uplink device: a VXLAN tunnel to one far end, made on the Host machine and put on a Cross-connect's bridge.
"""

import ipaddress
import re
from typing import List, Optional, Sequence, Tuple

from mniplab.constants import UPLINK_PREFIX
from mniplab.crossconnect import commands, firewall, flows, naming, stp
from mniplab.crossconnect.values import CrossConnectName, FarEnd, UplinkSpec, Vni
from mniplab.errors import LinkError
from mniplab.logging import get_logger

logger = get_logger(__name__)


#: Where the kernel counts the packets a device has received.
_RX_PACKETS_PATH = '/sys/class/net/{device}/statistics/rx_packets'


def local_address(configured: Optional[str], far_end: FarEnd) -> Optional[str]:
    """Return this server's configured Uplink address when this Host machine holds it, to serve as the device's local end.

    Behind a NAT the configured address is the NAT's, which no interface here
    holds, so the device then takes the kernel's own choice of source.

    Args:
        configured: The Uplink address from the settings, or None.
        far_end: The far end; the local end must be the same family.

    Returns:
        The configured address, or None when none is set, it is of the other
        family, or this Host machine does not hold it.

    Raises:
        LinkError: If ``ip`` could not be run.
    """
    if not configured:
        return None
    wanted = ipaddress.ip_address(configured)
    if (wanted.version == 6) != far_end.ipv6:
        return None
    listing = commands.ip('-o', 'addr', 'show')
    if listing.returncode != 0:
        return None
    for line in listing.stdout.splitlines():
        found = re.search(r'^\d+:\s+(\S+?)\s.*?\sinet6?\s+(\S+)', line)
        if not found or found.group(1) == 'lo':
            continue
        token = found.group(2)
        try:
            if ipaddress.ip_interface(token).ip == wanted:
                return str(wanted)
        except ValueError:
            continue
    return None


def server_addresses() -> List[str]:
    """Return this Host machine's global addresses, as a hint for the Uplink address: never used for anything.

    Loopback and link-local addresses are left out, and so is anything held on the loopback device
    (some Host machines give it a global-scope address).

    Returns:
        Each global IPv4 and IPv6 address the Host machine holds, in the order ``ip`` lists them; none when
        ``ip`` could not be run or failed.
    """
    try:
        listing = commands.ip('-o', 'addr', 'show', 'scope', 'global')
    except LinkError:
        return []
    if listing.returncode != 0:
        return []
    addresses: List[str] = []
    for line in listing.stdout.splitlines():
        found = re.search(r'^\d+:\s+(\S+?)\s.*?\sinet6?\s+(\S+)', line)
        if not found or found.group(1) == 'lo':
            continue
        token = found.group(2)
        try:
            address = ipaddress.ip_interface(token).ip
        except ValueError:
            continue
        if not (address.is_loopback or address.is_link_local):
            addresses.append(str(address))
    return addresses


def rx_packets(device: str) -> int:
    """Return how many packets a device has received, or 0 when the kernel does not show them.

    Args:
        device: The device's name.

    Returns:
        The receive counter.
    """
    try:
        with open(_RX_PACKETS_PATH.format(device=device), encoding='ascii') as counter:
            return int(counter.read())
    except (OSError, ValueError):
        return 0


def add_uplink(name: CrossConnectName, spec: UplinkSpec,
               others: Sequence[FarEnd] = (), equipment: bool = False, rstp: bool = True) -> None:
    """Make a Cross-connect's Uplink: a VXLAN device on its bridge, and the rules that let it cross a NAT.

    The device is a port of the bridge, with no learning, a UDP port set on
    both ends, the spec's MTU and transmit checksum offload off. Offload must
    be off: with it on, the outer UDP checksum is precomputed, and the rewrite
    of the source port to ``port`` leaves that checksum stale, so the far end
    drops the datagrams that carry inner TCP. Datagrams to ``port`` from
    any other address are dropped. The sender filter is rebuilt over this
    Uplink and ``others`` before the device comes up, so the device is never up
    without its filter. Anything made before a failure is taken down again,
    and the filter is rebuilt over ``others`` alone. Plumbing a server left
    behind when it stopped without deleting every Cross-connect bridge and Uplink
    on the Host machine is taken down first, since the Uplink's VNI is free in the
    server's memory.

    Args:
        name: The Cross-connect's name, whose bridge must exist.
        spec: The Uplink's VNI, far end and port, MTU, and local address.
        others: The far end and UDP port of every other Uplink on this Host machine,
            which the rebuilt sender filter keeps.
        equipment: Whether the far end is equipment. With ``rstp`` its device
            gets a BPDU drop before it is added, so a device's own spanning
            tree never joins the class's; a server Uplink takes part.
        rstp: Whether the bridge runs RSTP.

    Raises:
        LinkError: If there is no bridge, or a step fails.
    """
    bridge = naming.bridge_name(name)
    if commands.ovs('br-exists', bridge).returncode != 0:
        raise LinkError(f"Cross-connect {name} has no bridge to carry an Uplink")
    vni, far_end = spec.vni, spec.far_end
    device = naming.uplink_device(vni)
    remove_uplink(name, vni)
    argv = ['link', 'add', device, 'type', 'vxlan', 'id', str(vni),
            'remote', far_end.address, 'dstport', str(far_end.port), 'nolearning']
    if spec.local is not None:
        argv += ['local', spec.local]
    commands.checked(*argv)
    try:
        commands.must_succeed(commands.run(['ethtool', '-K', device, 'tx', 'off'], commands.COMMAND_TIMEOUT),
                      f"ethtool -K {device} tx off")
        commands.checked('link', 'set', device, 'mtu', str(spec.mtu))
        if rstp and equipment:
            stp.drop_bpdus(device)
        commands.ovs_checked('--may-exist', 'add-port', bridge, device)
        firewall.load_source_rewrite(vni, far_end)
        firewall.sync_sender_filter([*others, far_end])
        commands.checked('link', 'set', device, 'up')
    except LinkError:
        try:
            remove_uplink(name, vni)
        except LinkError as exc:  # the failure that ends the call is the error to report
            logger.warning(f"Could not take back the Uplink {device} after a failed add: {exc}")
        try:
            firewall.sync_sender_filter(others)
        except LinkError as exc:
            logger.warning(f"Could not rebuild the sender filter after a failed add of {device}: {exc}")
        raise


def remove_uplink(name: CrossConnectName, vni: Vni) -> None:
    """Take an Uplink down: its rewrite table, its port and its device.

    Idempotent: what is already gone is left alone. The counting flows and the
    keepalive flow go with the Uplink. The DHCP and RA filter and the sender
    filter are not touched here: the caller rebuilds them from the Uplinks that
    remain, with :func:`flows.install_dhcp_ra_filter` and :func:`firewall.sync_sender_filter`.

    Args:
        name: The Cross-connect's name.
        vni: The Uplink's VXLAN Network Identifier.

    Raises:
        LinkError: If a piece is there and could not be removed.
    """
    flows.remove_address_counters(name, vni)
    flows.remove_keepalive_counter(name, vni)
    firewall.delete_uplink_tables(vni)
    device = naming.uplink_device(vni)
    if commands.ip('-o', 'link', 'show', 'dev', device).returncode != 0:
        return
    owner = commands.ovs('port-to-br', device)
    if owner.returncode == 0:
        commands.ovs_checked('del-port', owner.stdout.strip(), device)
    commands.checked('link', 'del', device)


def sweep_uplinks() -> None:
    """Take down every Uplink device, rewrite table and sender filter on the Host machine, whatever its Cross-connect.

    Raises:
        LinkError: If a piece is there and could not be removed.
    """
    for name in commands.link_names(commands.ip('-o', 'link').stdout):
        if name.startswith(UPLINK_PREFIX):
            commands.checked('link', 'del', name)
    firewall.remove_uplink_tables()
    firewall.remove_sender_filter()
