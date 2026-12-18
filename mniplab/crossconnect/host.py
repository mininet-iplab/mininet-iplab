"""The Cross-connect host adapter: the one object through which the Cross-connect service reaches the Host machine."""

from typing import Dict, List, Optional, Sequence, Tuple

from mniplab.crossconnect import bridge, firewall, flows, frames, stp, uplink
from mniplab.crossconnect.values import CrossConnectName, FarEnd, MemberAddress, Mtu, UplinkSpec, Vni


class CrossConnectHost:
    """The Host machine's Cross-connect plumbing, as the Cross-connect service reaches it.

    Each method runs the plumbing function of the same name in this package,
    off nothing else, so the service holds one object to give a fake in a test.
    The one difference is :meth:`add_uplink`, which first picks the Uplink's
    local address from the configured one (see :func:`uplink.local_address`) and
    builds the :class:`UplinkSpec`. Any method raises ``LinkError`` when the Host machine
    refused what it was asked.
    """

    # Uplink device

    def add_uplink(self, name: CrossConnectName, vni: Vni, far_end: FarEnd, mtu: Mtu, configured: Optional[str],
                   others: Sequence[FarEnd] = (), equipment: bool = False, rstp: bool = True) -> None:
        """Make a Cross-connect's Uplink, with this server's configured address as its local end when this Host machine holds it."""
        spec = UplinkSpec(vni, far_end, mtu, uplink.local_address(configured, far_end))
        uplink.add_uplink(name, spec, others=others, equipment=equipment, rstp=rstp)

    def remove_uplink(self, name: CrossConnectName, vni: Vni) -> None:
        """Take a Cross-connect's Uplink down."""
        uplink.remove_uplink(name, vni)

    def set_link_up(self, device: str, up: bool) -> None:
        """Set an Uplink device's link state."""
        bridge.set_link_up(device, up)

    def rx_packets(self, device: str) -> int:
        """Read an Uplink device's received frames."""
        return uplink.rx_packets(device)

    def member_ports(self, name: CrossConnectName) -> List[str]:
        """List the member ports of a Cross-connect's bridge."""
        return bridge.member_ports(name)

    # RSTP

    def set_hub_priority(self, name: CrossConnectName, hub: bool) -> None:
        """Set a bridge's RSTP priority."""
        stp.set_hub_priority(name, hub)

    def rstp_root(self, name: CrossConnectName) -> Optional[Tuple[int, bool]]:
        """Read a bridge's RSTP root."""
        return stp.rstp_root(name)

    def uplink_is_root_port(self, device: str) -> bool:
        """Say whether RSTP reports an Uplink device as its bridge's root port."""
        return stp.uplink_is_root_port(device)

    def uplink_blocked(self, device: str) -> bool:
        """Say whether RSTP is blocking an Uplink device."""
        return stp.uplink_blocked(device)

    # Flows and counters

    def sync_sender_filter(self, uplinks: Sequence[FarEnd]) -> None:
        """Rebuild the Host machine's sender filter."""
        firewall.sync_sender_filter(uplinks)

    def install_dhcp_ra_filter(self, name: CrossConnectName, ports: List[str], blocked: List[str]) -> None:
        """Install a bridge's DHCP and Router Advertisement filter."""
        flows.install_dhcp_ra_filter(name, ports, blocked)

    def install_address_counters(self, name: CrossConnectName, vni: Vni, addresses: Sequence[MemberAddress]) -> None:
        """Install an Uplink's counting flows."""
        flows.install_address_counters(name, vni, addresses)

    def address_counts(self, name: CrossConnectName, vni: Vni) -> Dict[str, int]:
        """Read an Uplink's counting flows."""
        return flows.address_counts(name, vni)

    def install_keepalive_counter(self, name: CrossConnectName, vni: Vni) -> None:
        """Install a server Uplink's keepalive counting flow."""
        flows.install_keepalive_counter(name, vni)

    def keepalive_count(self, name: CrossConnectName, vni: Vni) -> int:
        """Read the keepalives heard on a server Uplink."""
        return flows.keepalive_count(name, vni)

    def install_ring_probe_flows(self, name: CrossConnectName, devices: Sequence[str], source_mac: bytes) -> None:
        """Install a bridge's ring probe flows."""
        flows.install_ring_probe_flows(name, devices, source_mac)

    def ring_return_count(self, name: CrossConnectName, skip: Sequence[str] = ()) -> Optional[int]:
        """Read a bridge's returned ring probes."""
        return flows.ring_return_count(name, skip)

    # Frames

    def send_keepalive(self, name: CrossConnectName, vni: Vni) -> None:
        """Send one keepalive frame out of a server Uplink."""
        frames.send_keepalive(name, vni)

    def send_keepalive_datagram(self, far_end: FarEnd) -> None:
        """Send one keepalive datagram to an equipment Uplink's far end."""
        frames.send_keepalive_datagram(far_end)

    def send_address_probes(self, name: CrossConnectName, vni: Vni, addresses: Sequence[MemberAddress]) -> None:
        """Send a probe out of an Uplink for each address."""
        frames.send_address_probes(name, vni, addresses)

    def send_ring_probe(self, name: CrossConnectName, device: str, source_mac: bytes) -> None:
        """Send one ring probe out of an Uplink."""
        frames.send_ring_probe(name, device, source_mac)

    def ring_probe_mac(self) -> bytes:
        """Pick a MAC for this server's ring probes."""
        return frames.ring_probe_mac()
