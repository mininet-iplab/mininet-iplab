"""The names the Host machine gives a Cross-connect's pieces: its bridge and its Uplink devices.
"""

from mniplab.constants import CROSS_CONNECT_PREFIX, UPLINK_PREFIX
from mniplab.crossconnect.values import CrossConnectName, Vni, is_cross_connect_name


def bridge_name(name: CrossConnectName) -> str:
    """Return the kernel name of the bridge for a Cross-connect.

    Args:
        name: The Cross-connect's name.

    Returns:
        The bridge's interface name, prefix included.
    """
    return CROSS_CONNECT_PREFIX + name


def is_bridge_name(name: str) -> bool:
    """Return whether a kernel name is that of a Cross-connect's bridge: the prefix, then a Cross-connect name.

    Args:
        name: A bridge's kernel name as the Host machine lists it.
    """
    return name.startswith(CROSS_CONNECT_PREFIX) and is_cross_connect_name(name[len(CROSS_CONNECT_PREFIX):])


def name_of_bridge(bridge: str) -> CrossConnectName:
    """Return the Cross-connect name of a bridge: the inverse of :func:`bridge_name`.

    Args:
        bridge: A Cross-connect bridge's kernel name, prefix included.

    Returns:
        The Cross-connect's name, with the prefix left off.

    Raises:
        ValueError: If what follows the prefix is not a Cross-connect name.
    """
    return CrossConnectName(bridge[len(CROSS_CONNECT_PREFIX):])


def uplink_device(vni: Vni) -> str:
    """Return the kernel name of an Uplink's device, which its VNI names.

    Args:
        vni: The Uplink's VXLAN Network Identifier.

    Returns:
        The device's name, prefix included; the VNI's eight digits at most keep it inside an interface name.
    """
    return f"{UPLINK_PREFIX}{vni}"
