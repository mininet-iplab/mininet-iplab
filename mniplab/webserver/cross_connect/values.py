"""The Cross-connect service's values: a member, an Uplink, the checks on an Uplink's settings, and the refusals the service raises."""

from dataclasses import dataclass
from typing import Any, AsyncContextManager, Callable, Container, Dict, List, Mapping, Optional

from mniplab.crossconnect.host import CrossConnectHost
from mniplab.crossconnect.values import CrossConnectName, FarEnd, Mtu, UplinkKind, Vni


@dataclass(frozen=True, order=True)
class Member:
    """One External Interface connected to a Cross-connect.

    Attributes:
        key: The key of the Lab the External Interface belongs to.
        node: The Node the External Interface is on.
        interface: The External Interface's name.
    """

    key: str
    node: str
    interface: str


@dataclass(frozen=True)
class Uplink:
    """A Cross-connect's Uplink: a VXLAN tunnel from the Cross-connect to one far end.

    Attributes:
        kind: Whether the far end is a server or equipment.
        far_end: The far end's address and the UDP port both ends use.
        vni: The VXLAN Network Identifier.
        mtu: The MTU every member is set to.
        pass_dhcp_ra: Whether an equipment Uplink lets DHCP server replies and
            Router Advertisements cross it; False keeps them off the far end.
    """

    kind: UplinkKind
    far_end: FarEnd
    vni: Vni
    mtu: Mtu
    pass_dhcp_ra: bool = False


@dataclass(frozen=True)
class UplinkContext:
    """What the ring guard and the counter sampler both read: the host, the Uplinks, which are off, the lock and the clock.

    Attributes:
        host: The Host machine's Cross-connect plumbing.
        uplinks: The Uplinks on this server, by Cross-connect name and then VNI, in the order added; read as they stand.
        disabled: The VNIs of the Uplinks that are switched off.
        serial: Gives the lock a tick or sample holds, as the membership changes do, so it never sees an Uplink half made.
        clock: The time, in seconds, against which growth, silence and an Uplink's age are measured.
    """

    host: CrossConnectHost
    uplinks: Mapping[CrossConnectName, Mapping[Vni, Uplink]]
    disabled: Container[int]
    serial: Callable[[], AsyncContextManager[object]]
    clock: Callable[[], float]


def uplink_values(
    kind: str, far_end: str, vni: int, port: int, mtu: Optional[int], pass_dhcp_ra: bool = False,
) -> Uplink:
    """Check an Uplink's values and return them as an Uplink, with the default MTU when none is given.

    Args:
        kind: ``server`` or ``equipment``.
        far_end: The far end's IPv4 or IPv6 address.
        vni: The VXLAN Network Identifier.
        port: The UDP port.
        mtu: The MTU the Instructor gave, or None for the default by family.
        pass_dhcp_ra: Whether DHCP and RA are passed; only an equipment Uplink may set it.

    Returns:
        The Uplink, with its far end normalised and its MTU settled.

    Raises:
        ValueError: A kind, an address, a VNI, a port or an MTU outside its range,
            or the DHCP and RA flag set on a server Uplink.
    """
    try:
        uplink_kind = UplinkKind(kind)
    except ValueError as exc:
        raise ValueError("An Uplink's kind is server or equipment") from exc
    if pass_dhcp_ra and not uplink_kind.equipment:
        raise ValueError(
            "The DHCP and Router Advertisements flag applies only to an equipment Uplink; a server Uplink carries every message"
        )
    far = FarEnd(far_end, port)
    return Uplink(kind=uplink_kind, far_end=far, vni=Vni(vni), mtu=far.mtu(mtu), pass_dhcp_ra=pass_dhcp_ra)


class CrossConnectConflict(Exception):
    """A connect the Instructor must resolve first: an Interface on another Cross-connect, or duplicates not confirmed.

    Attributes:
        duplicates: The duplicates the connect would make, empty when the cause is not a duplicate.
        members: The would-be members, as the preview lists them, so a page can
            show the Cross-connect as it now stands; empty with no duplicate.
        field: The request field the refusal is about, or None when it is about none.
    """

    def __init__(
        self,
        message: str,
        duplicates: Optional[List[Dict[str, Any]]] = None,
        members: Optional[List[Dict[str, Any]]] = None,
        field: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.field = field
        self.duplicates: List[Dict[str, Any]] = duplicates or []
        self.members: List[Dict[str, Any]] = members or []


class PartialRemoval(ValueError):
    """A remove that took some members off and left others on.

    Attributes:
        labs_disconnected: The distinct Labs whose members were disconnected.
    """

    def __init__(self, message: str, labs_disconnected: int) -> None:
        super().__init__(message)
        self.labs_disconnected = labs_disconnected
