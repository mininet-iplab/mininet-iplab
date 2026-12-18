"""RSTP on a Cross-connect's bridge: its priority, its root, and the state of an Uplink's port.

A bridge without RSTP drops the BPDUs a port receives, so a Lab's own spanning tree
never reaches it; both sides of that choice are here.
"""

from typing import Optional, Tuple

from mniplab.constants import HUB_RSTP_PRIORITY
from mniplab.crossconnect import commands, naming
from mniplab.crossconnect.values import CrossConnectName
from mniplab.errors import LinkError


#: The destination MAC of spanning tree frames, which Lab members and equipment Uplinks never carry.
_STP_ADDRESS = '01:80:c2:00:00:00'


def drop_bpdus(device: str) -> None:
    """Keep spanning tree frames off a device, in both directions, with a ``tc`` filter on its clsact qdisc.

    A port left at the RSTP default still floods, but it never sees or sends a
    BPDU, so a Lab or a device's own spanning tree never joins the class's.
    Made with ``replace`` so a second call changes nothing. Nothing else uses
    the device's qdisc.

    Args:
        device: The host-side end of a Lab member, or an equipment Uplink's device.

    Raises:
        LinkError: If ``tc`` could not be run or refused a step.
    """
    commands.must_succeed(commands.run(['tc', 'qdisc', 'replace', 'dev', device, 'clsact'], commands.COMMAND_TIMEOUT),
                  f"tc qdisc replace dev {device} clsact")
    for hook in ('ingress', 'egress'):
        commands.must_succeed(
            commands.run(['tc', 'filter', 'replace', 'dev', device, hook, 'pref', '1', 'handle', '1', 'protocol', 'all',
                  'flower', 'dst_mac', _STP_ADDRESS, 'action', 'drop'], commands.COMMAND_TIMEOUT),
            f"tc filter replace dev {device} {hook}")


def allow_bpdus(device: str) -> None:
    """Take back what ``drop_bpdus`` set: delete the device's clsact qdisc, and the filters with it.

    A device with no such qdisc (RSTP was off, or the filter was never made)
    is left as it is, so the call is safe to repeat and never raises.

    Args:
        device: The host-side end of a Lab member, or an equipment Uplink's device.
    """
    commands.run(['tc', 'qdisc', 'del', 'dev', device, 'clsact'], commands.COMMAND_TIMEOUT)


def set_hub_priority(name: CrossConnectName, hub: bool) -> None:
    """Make a Cross-connect's bridge RSTP root, or stop it being so.

    A hub bridge gets priority HUB_RSTP_PRIORITY, below every default of 32768, so RSTP
    blocks the link between two far ends and never an Uplink of the hub.
    Removing the setting is idempotent.

    Args:
        name: The Cross-connect's name, whose bridge must exist.
        hub: True to set the priority, False to remove it.

    Raises:
        LinkError: If the call fails.
    """
    bridge = naming.bridge_name(name)
    if hub:
        commands.ovs_checked('set', 'Bridge', bridge, f'other_config:rstp-priority={HUB_RSTP_PRIORITY}')
    else:
        commands.ovs_checked('remove', 'Bridge', bridge, 'other_config', 'rstp-priority')


def rstp_root(name: CrossConnectName) -> Optional[Tuple[int, bool]]:
    """Return the RSTP priority of a Cross-connect's root, and whether its own bridge is that root.

    A bridge that reports no status (RSTP off, or no bridge), a read that
    fails, or an ID it cannot read gives None.

    Args:
        name: The Cross-connect's name.

    Returns:
        ``(root priority, own bridge is root)``, or None.
    """
    try:
        status = commands.ovs('get', 'Bridge', naming.bridge_name(name), 'rstp_status:rstp_bridge_id', 'rstp_status:rstp_root_id')
    except LinkError:
        return None
    if status.returncode != 0:
        return None
    values = [line.strip().strip('"') for line in status.stdout.splitlines()]
    if len(values) != 2:
        return None
    # An RSTP bridge ID reads "<priority / 4096 in hex>.<system ID>.<MAC>", as "4.000.22be99d1a849".
    try:
        root = int(values[1].split('.', 1)[0], 16) * 4096
    except ValueError:
        return None
    return root, values[0] == values[1]


def _port_rstp(device: str) -> Optional[Tuple[str, str]]:
    """Return a port's RSTP role and state, or None when it reports none or the read failed."""
    try:
        status = commands.ovs('get', 'Port', device, 'rstp_status:rstp_port_role', 'rstp_status:rstp_port_state')
    except LinkError:
        return None
    if status.returncode != 0:
        return None
    values = [line.strip().strip('"') for line in status.stdout.splitlines()]
    return (values[0], values[1]) if len(values) == 2 else None


def uplink_is_root_port(device: str) -> bool:
    """Return whether a server Uplink's port is its bridge's RSTP root port: the way to the root.

    A port that reports no status, or whose read failed, is not.

    Args:
        device: The Uplink's device name, a port of the bridge.

    Returns:
        True when RSTP reports the port's role as Root.
    """
    status = _port_rstp(device)
    return status is not None and status[0] == 'Root'


def uplink_blocked(device: str) -> bool:
    """Return whether RSTP is blocking a server Uplink's port: its role is Alternate or Backup and its state Discarding.

    A port that reports no status (RSTP off, a port outside it, or one that
    does not exist) is not blocked, and neither is one whose read failed.

    Args:
        device: The Uplink's device name, a port of the bridge.

    Returns:
        True when RSTP is blocking the port.
    """
    status = _port_rstp(device)
    return status is not None and status[0] in ('Alternate', 'Backup') and status[1] == 'Discarding'
