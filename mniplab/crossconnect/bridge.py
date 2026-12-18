"""Cross-connect bridges and their members: joining, leaving, link state and sweeping.
"""

import re
from typing import List, Optional

from mniplab import kernel
from mniplab.constants import UPLINK_PREFIX
from mniplab.crossconnect import commands, firewall, naming, stp, uplink
from mniplab.crossconnect.values import CrossConnectName, HostEnd, Mtu, Vni
from mniplab.errors import LinkError
from mniplab.logging import get_logger

logger = get_logger(__name__)


#: The master the kernel enslaves a port of an Open vSwitch bridge to, in ``ip -o link`` output.
_OVS_MASTER_PATTERN = re.compile(r'\smaster ovs-system\s')


def delete_if_empty(bridge: str) -> None:
    """Delete a Cross-connect bridge when no Lab's end is on it, taking its Uplink with it.

    An Uplink's device is a port too, so it does not keep a bridge alive: a
    Cross-connect with no member is gone, and so is its Uplink.

    Args:
        bridge: The bridge's name, prefix included.

    Raises:
        LinkError: If the bridge exists, has no member, and could not be deleted.
    """
    if commands.ovs('br-exists', bridge).returncode == commands.OVS_ABSENT:
        return
    if _member_ports(bridge):
        return
    _remove_bridge_uplinks(bridge)
    commands.ovs_checked('del-br', bridge)


def _remove_bridge_uplinks(bridge: str) -> None:
    """Take down every Uplink on a bridge, found from the bridge's ports and not from a name derived from the Cross-connect.

    Args:
        bridge: The bridge's name, prefix included.

    Raises:
        LinkError: If Open vSwitch could not list the bridge's ports, or an Uplink could not be removed.
    """
    name = naming.name_of_bridge(bridge)
    for port in commands.ovs_checked('list-ports', bridge).stdout.split():
        suffix = port[len(UPLINK_PREFIX):]
        if port.startswith(UPLINK_PREFIX) and suffix.isdigit():
            uplink.remove_uplink(name, Vni(int(suffix)))


def _member_ports(bridge: str) -> List[str]:
    """Return the ports on a bridge that are Labs' ends, leaving out an Uplink's device.

    Args:
        bridge: The bridge's name, prefix included.

    Returns:
        The member ports' names, empty when only an Uplink or nothing is on it.

    Raises:
        LinkError: If Open vSwitch could not list the bridge's ports.
    """
    ports = commands.ovs_checked('list-ports', bridge).stdout.split()
    return [port for port in ports if not port.startswith(UPLINK_PREFIX)]


def member_ports(name: CrossConnectName) -> List[str]:
    """Return the host-side ends connected to a Cross-connect, leaving out its Uplink's device.

    Args:
        name: The Cross-connect's name.

    Returns:
        The ends' names, empty when the Cross-connect has no bridge.

    Raises:
        LinkError: If Open vSwitch could not list the bridge's ports.
    """
    bridge = naming.bridge_name(name)
    if commands.ovs('br-exists', bridge).returncode == commands.OVS_ABSENT:
        return []
    return _member_ports(bridge)


def leave(host_end: HostEnd) -> None:
    """Take a host-side end off its Cross-connect, deleting the bridge if it was the last.

    Leaving an end that is on no Cross-connect changes nothing.

    Args:
        host_end: The host-side end of an External Interface.

    Raises:
        LinkError: If the end could not be taken off.
    """
    name = joined_to(host_end)
    if name is None:
        return
    bridge = naming.bridge_name(name)
    commands.ovs_checked('del-port', bridge, host_end)
    stp.allow_bpdus(host_end)
    commands.checked('link', 'set', host_end, 'down')
    delete_if_empty(bridge)


def join(host_end: HostEnd, name: CrossConnectName, rstp: bool = True) -> None:
    """Connect a host-side end to a Cross-connect, making the bridge if absent.

    Connecting an end that is already on this Cross-connect changes nothing. The
    Open vSwitch probe runs first, so a Host machine without the module makes no bridge.
    With ``rstp`` the bridge runs RSTP, turned on by a call that waits for the
    switch, and the end gets a filter that drops BPDUs both ways before it is
    added, so it never sends or takes one. Its port then forwards after about
    4 seconds, once RSTP sees it is an edge port.

    Args:
        host_end: The host-side end of an External Interface.
        name: The Cross-connect's name.
        rstp: Whether the bridge runs RSTP; False makes the bridge with none.

    Raises:
        NetworkError: If Open vSwitch is missing or unusable, as the probe reports it.
        LinkError: If the bridge or the port could not be made.
    """
    kernel.ensure_ovs_available()
    bridge = naming.bridge_name(name)
    made_bridge = commands.ovs('br-exists', bridge).returncode == commands.OVS_ABSENT
    was_member = not made_bridge and host_end in _member_ports(bridge)
    try:
        commands.ovs_checked('--may-exist', 'add-br', bridge, '--', 'set-fail-mode', bridge, 'standalone')
        if rstp:
            commands.ovs_checked('set', 'Bridge', bridge, 'rstp_enable=true')
            stp.drop_bpdus(host_end)
        commands.ovs_checked('--may-exist', 'add-port', bridge, host_end)
        commands.checked('link', 'set', host_end, 'up')
    except LinkError:
        if not was_member:
            _undo_join(host_end, bridge, made_bridge, rstp)
        raise


def _undo_join(host_end: HostEnd, bridge: str, made_bridge: bool, rstp: bool) -> None:
    """Take back what a failed join made: the port, its filter and a bridge it made that is now empty, logging what will not go.

    The join's own failure is the error to report, so none raised here escapes.

    Args:
        host_end: The host-side end the join was adding.
        bridge: The bridge's name, prefix included.
        made_bridge: Whether the join made the bridge; only then is an empty bridge deleted.
        rstp: Whether the join set a BPDU filter; only then is one taken off.
    """
    try:
        commands.ovs('del-port', bridge, host_end)
        if rstp:
            stp.allow_bpdus(host_end)
        if made_bridge:
            delete_if_empty(bridge)
    except LinkError as exc:
        logger.warning(f"Could not undo a failed join of {host_end} to {bridge}: {exc}")


def joined_to(host_end: HostEnd) -> Optional[CrossConnectName]:
    """Return the name of the Cross-connect a host-side end is on.

    An end the kernel shows no Open vSwitch master for is on no bridge, so
    Open vSwitch is not asked about it.

    Args:
        host_end: The host-side end of an External Interface.

    Returns:
        The Cross-connect's name without its prefix, or None when the end is
        absent or on no Cross-connect.
    """
    listing = commands.ip('-o', 'link', 'show', 'dev', host_end)
    if listing.returncode != 0 or not _OVS_MASTER_PATTERN.search(listing.stdout):
        return None
    owner = commands.ovs('port-to-br', host_end)
    if owner.returncode != 0:
        return None
    bridge = owner.stdout.strip()
    if not naming.is_bridge_name(bridge):
        return None
    return naming.name_of_bridge(bridge)


def set_link_up(device: str, up: bool) -> None:
    """Bring a host-side end or an Uplink's device up or down, leaving it where it is.

    A host-side end that is down shows no carrier to its Node, as a pulled
    cable does; an Uplink's device that is down carries nothing. Either stays a
    port of its bridge, with its rules, table and options untouched, so
    bringing it up again restores it as it was.

    Args:
        device: The device's name: a host-side end, or an Uplink's device.
        up: True to bring the device up, False to bring it down.

    Raises:
        LinkError: If the device could not be changed.
    """
    commands.checked('link', 'set', device, 'up' if up else 'down')


def bridges() -> List[str]:
    """Return the names of every Cross-connect bridge on the Host machine.

    Returns:
        The bridges' names, prefix included. Empty when Open vSwitch cannot
        answer: no ``ovs-vsctl``, or its daemon is down.
    """
    try:
        listing = commands.ovs('list-br')
    except LinkError:
        return []
    if listing.returncode != 0:
        return []
    return [name for name in listing.stdout.split() if naming.is_bridge_name(name)]


def delete_empty_bridges() -> None:
    """Delete every Cross-connect bridge that no port is on, and the sender filter once no Uplink device is left.

    A key's sweep has no server to rebuild the filter from, so the filter goes
    only when no Uplink device remains. While another Uplink is on the Host machine,
    the server that holds it rebuilds the filter at its next change.
    """
    for bridge in bridges():
        delete_if_empty(bridge)
    if not any(name.startswith(UPLINK_PREFIX) for name in commands.link_names(commands.ip('-o', 'link').stdout)):
        firewall.remove_sender_filter()


def sweep() -> None:
    """Delete every Cross-connect bridge, whether or not a port is still on it, and every Uplink on the Host machine."""
    for bridge in bridges():
        _remove_bridge_uplinks(bridge)
        commands.ovs_checked('--if-exists', 'del-br', bridge)
    uplink.sweep_uplinks()


def set_mtu(host_end: HostEnd, mtu: Mtu) -> None:
    """Set the MTU of a host-side end of an External Interface.

    Args:
        host_end: The host-side end.
        mtu: The MTU, in bytes.

    Raises:
        LinkError: If the MTU could not be set.
    """
    commands.checked('link', 'set', host_end, 'mtu', str(mtu))
