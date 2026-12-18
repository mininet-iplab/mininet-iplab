"""The values the Cross-connect plumbing and its service pass to each other, each made only by validating.

A value here cannot be built from text the Host machine would mistrust: a name that
does not fit behind its prefix, a VNI or port out of range, an MTU a far end's
path cannot carry, an address that is not an address. The plumbing takes these
types alone, so nothing reaches an ``ip``, ``ovs-vsctl``, ``ovs-ofctl``,
``iptables`` or ``nft`` argument unchecked, and the types are the only place
the grammar is written.
"""

import ipaddress
import re
from dataclasses import dataclass
from enum import Enum
from typing import NamedTuple, Optional

from mniplab.constants import (
    CROSS_CONNECT_PREFIX, MAX_INTF_NAME_LEN, STANDARD_MTU, UPLINK_MTU_FLOOR, UPLINK_MTU_IPV4,
    UPLINK_MTU_IPV6, VNI_MAX,
)
from mniplab.lab_key import LAB_KEY_PATTERN

#: Lowercase letters, digits and hyphens, starting with a letter or digit.
_NAME_PATTERN = re.compile(r'[a-z0-9][a-z0-9-]*')

#: The host-side end of an External Interface, ``<key>-xi<N>``, with the Lab key's grammar.
_HOST_END_PATTERN = re.compile(LAB_KEY_PATTERN.pattern.rstrip('$') + r'-xi\d+')


class InvalidCrossConnectName(ValueError):
    """A Cross-connect name outside the grammar or too long.

    Attributes:
        field: The request field the refusal is about, always ``"name"``.
    """

    field = "name"


class CrossConnectName(str):
    """A Cross-connect's name: short, lowercase, and fitting behind the bridge prefix.

    Raises:
        InvalidCrossConnectName (a ValueError): On construction, if the name is not lowercase letters,
            digits and hyphens starting with a letter or digit, or the prefix
            plus the name would not fit an interface name.
    """

    def __new__(cls, name: str) -> 'CrossConnectName':
        if not _NAME_PATTERN.fullmatch(name):
            raise InvalidCrossConnectName(
                f"Cross-connect name '{name}' must use lowercase letters, digits and "
                "hyphens, and start with a letter or digit"
            )
        if len(CROSS_CONNECT_PREFIX + name) > MAX_INTF_NAME_LEN:
            raise InvalidCrossConnectName(
                f"Cross-connect name '{name}' is too long: at most "
                f"{MAX_INTF_NAME_LEN - len(CROSS_CONNECT_PREFIX)} characters"
            )
        return super().__new__(cls, name)


def is_cross_connect_name(text: str) -> bool:
    """Return whether a text is a Cross-connect name, as a bridge found on the Host machine may or may not carry."""
    try:
        CrossConnectName(text)
    except ValueError:
        return False
    return True


class HostEnd(str):
    """The host-side end of an External Interface, ``<key>-xi<N>``, in the Host machine's network.

    Raises:
        ValueError: On construction, if the text is not of that form.
    """

    def __new__(cls, name: str) -> 'HostEnd':
        if not is_host_end(name):
            raise ValueError(f"'{name}' is not the host-side end of an External Interface")
        return super().__new__(cls, name)


def host_end_name(lab_key: str, index: int) -> HostEnd:
    """Name the host-side end of a Lab's External Interface.

    Args:
        lab_key: The Lab key.
        index: The External Interface's position in declaration order, from 0.

    Returns:
        ``<key>-xi<index>``, which fits an interface name for any key.

    Raises:
        ValueError: If the key is not a Lab key's shape.
    """
    return HostEnd(f'{lab_key}-xi{index}')


def is_host_end(name: str) -> bool:
    """Return whether a name is that of a host-side end of an External Interface."""
    return bool(_HOST_END_PATTERN.fullmatch(name))


class Vni(int):
    """A VXLAN Network Identifier, 1 to 16777215.

    Raises:
        ValueError: On construction, if the number is outside that range.
    """

    def __new__(cls, vni: int) -> 'Vni':
        if not 1 <= vni <= VNI_MAX:
            raise ValueError(f"The VNI must be between 1 and {VNI_MAX}")
        return super().__new__(cls, vni)


class Mtu(int):
    """An MTU a Cross-connect carries: from the Uplink floor to the standard 1500.

    Raises:
        ValueError: On construction, if the number is outside that range.
    """

    def __new__(cls, mtu: int) -> 'Mtu':
        if not UPLINK_MTU_FLOOR <= mtu <= STANDARD_MTU:
            raise ValueError(f"The MTU must be between {UPLINK_MTU_FLOOR} and {STANDARD_MTU}")
        return super().__new__(cls, mtu)


class MemberAddress(str):
    """An address a member holds, in its normal form without a prefix length.

    Raises:
        ValueError: On construction, if the text is not an IPv4 or IPv6 address,
            with or without a prefix length, or is an IPv6 address with a scope
            (``%`` and a zone), whose text no Host machine command needs.
    """

    def __new__(cls, address: str) -> 'MemberAddress':
        interface = ipaddress.ip_interface(address)
        if getattr(interface, 'scope_id', None) is not None:
            raise ValueError(f"The member address '{address}' has a scope; give the address alone")
        return super().__new__(cls, str(interface.ip))

    @property
    def ipv6(self) -> bool:
        """Whether the address is IPv6."""
        return ':' in self


class UplinkKind(str, Enum):
    """The kind of far end an Uplink names.

    A ``str`` enum, so the strings ``"server"`` and ``"equipment"`` stay what
    requests carry and listings show.
    """

    SERVER = 'server'
    EQUIPMENT = 'equipment'

    @property
    def equipment(self) -> bool:
        """Whether the far end is real equipment, which may be filtered and sends no keepalive."""
        return self is UplinkKind.EQUIPMENT


class _FarEndFields(NamedTuple):
    """The two fields of a :class:`FarEnd`, so a far end compares and sorts as an address and a port."""

    address: str
    port: int


class FarEnd(_FarEndFields):
    """One Uplink's far end as the Host machine's sender filter keeps it: an address and the UDP port both ends use.

    Attributes:
        address: The far end's IPv4 or IPv6 address, in its normal form.
        port: The UDP port, 1 to 65535.

    Raises:
        ValueError: On construction, if the address is not an address, is an IPv6
            address with a scope (``%`` and a zone, which a VXLAN far end
            cannot use), or the port is out of range.
    """

    __slots__ = ()

    def __new__(cls, address: str, port: int) -> 'FarEnd':
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError as exc:
            raise ValueError(f"The far end '{address}' is not an IPv4 or IPv6 address") from exc
        if getattr(parsed, 'scope_id', None) is not None:
            raise ValueError(f"The far end '{address}' has a scope; give the address alone")
        normal = str(parsed)
        if not 1 <= port <= 65535:
            raise ValueError("The UDP port must be between 1 and 65535")
        return super().__new__(cls, normal, port)

    @property
    def ipv6(self) -> bool:
        """Whether the far end's address is IPv6."""
        return ':' in self.address

    @property
    def default_mtu(self) -> Mtu:
        """The MTU a VXLAN path to this far end carries: 1450 over IPv4, 1430 over IPv6."""
        return Mtu(UPLINK_MTU_IPV6 if self.ipv6 else UPLINK_MTU_IPV4)

    def mtu(self, requested: Optional[int]) -> Mtu:
        """Settle the MTU of an Uplink to this far end.

        Args:
            requested: The MTU the Instructor gave, or None for the default.

        Returns:
            The default when none was given, else the MTU.

        Raises:
            ValueError: If the MTU is under the floor or over what this far end's path carries.
        """
        ceiling = self.default_mtu
        if requested is None:
            return ceiling
        if not UPLINK_MTU_FLOOR <= requested <= ceiling:
            raise ValueError(f"The MTU must be between {UPLINK_MTU_FLOOR} and {ceiling} for this far end")
        return Mtu(requested)


@dataclass(frozen=True)
class UplinkSpec:
    """What the Host machine needs to make an Uplink device: its VNI, far end, MTU and local end.

    Attributes:
        vni: The VXLAN Network Identifier, which names the device.
        far_end: The far end's address and the UDP port both ends use.
        mtu: The device's MTU, which every member follows.
        local: This Host machine's address for the device, or None to let the kernel choose.

    Raises:
        ValueError: On construction, if the local address is not an address of the far end's family.
    """

    vni: Vni
    far_end: FarEnd
    mtu: Mtu
    local: Optional[str] = None

    def __post_init__(self) -> None:
        if self.local is not None:
            local = ipaddress.ip_address(self.local)
            if (local.version == 6) != self.far_end.ipv6:
                raise ValueError(f"The local address '{self.local}' is not of the far end's family")
            object.__setattr__(self, 'local', str(local))
