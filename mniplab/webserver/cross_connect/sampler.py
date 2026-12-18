"""The counter sampler: what each Uplink's far end is heard doing, and the addresses it is seen using.

The sampler reads every Uplink's counters off the Host machine on its interval and stamps
any growth at the time of the sample, so the far end's state and the far-end
Duplicates are dated to within a fraction of a keepalive whether or not a page
reads them. It knows nothing of the web tier: it is given the Uplinks to read, and
answers with what it heard.
"""

import asyncio
from typing import Callable, Dict, List, Optional, Set, Tuple

from mniplab.constants import KEEPALIVE_INTERVAL
from mniplab.crossconnect.host import CrossConnectHost
from mniplab.crossconnect.naming import uplink_device
from mniplab.crossconnect.values import CrossConnectName, MemberAddress, Vni
from mniplab.logging import get_logger

from .values import Member, Uplink, UplinkContext

logger = get_logger(__name__)

#: Keepalive intervals a server Uplink's far end may stay silent before it reads DOWN.
FAR_END_INTERVALS = 3


def _uplink_counters(host: CrossConnectHost, uplinks: Dict[Vni, Tuple[CrossConnectName, Uplink]]) -> Dict[Vni, Tuple[int, int]]:
    """Read each Uplink's counters off the Host machine: frames its device received, and keepalives its far end has been heard sending.

    A device's frame count is read for every Uplink. A server Uplink's keepalive
    flow is read on its own Cross-connect's bridge by its own cookie, so Uplinks to one far end
    never share a count; an equipment Uplink has no keepalive, so it reads 0.

    Args:
        host: The Host machine's Cross-connect plumbing.
        uplinks: The Uplinks to read, by VNI, each with its Cross-connect's name.

    Returns:
        For each VNI, the device's received frames and the keepalives heard.
    """
    return {
        vni: (
            host.rx_packets(uplink_device(vni)),
            host.keepalive_count(name, vni) if not uplink.kind.equipment else 0,
        )
        for vni, (name, uplink) in uplinks.items()
    }


def _address_counters(host: CrossConnectHost, uplinks: Dict[Vni, CrossConnectName]) -> Dict[Vni, Dict[str, int]]:
    """Read, for each Uplink, how many packets its counting flows have matched, per address.

    Args:
        host: The Host machine's Cross-connect plumbing.
        uplinks: The Uplinks whose counting flows are read, by VNI, each with its Cross-connect's name.

    Returns:
        Each VNI's packet count for each address its counting flows name.
    """
    return {vni: host.address_counts(name, vni) for vni, name in uplinks.items()}


def _far_end_counter_grew(uplink: Uplink, previous: Tuple[int, int], now: Tuple[int, int]) -> bool:
    """Say whether the counter that tells an Uplink's far end is alive has grown.

    Args:
        uplink: The Uplink.
        previous: Its device's frames and keepalives heard at the last read.
        now: The same at this read.

    Returns:
        True when the keepalives heard grew, for a server Uplink, or the frames did, for equipment.
    """
    return now[1] > previous[1] if not uplink.kind.equipment else now[0] > previous[0]


class _Heard:
    """What the sampler keeps for one Uplink.

    Attributes:
        counters: The device's frames and the keepalives heard, as last read; the zero point growth is measured from.
        last_grew: When either last grew, on the sampler's clock.
        counted: The (member, address) pairs its counting flows count; None until they are first made.
        pair_counts: Each counted pair's count as last read.
        pair_grew: When each counted pair's count last grew, on the sampler's clock.
    """

    def __init__(self) -> None:
        self.counters: Optional[Tuple[int, int]] = None
        self.last_grew: Optional[float] = None
        self.counted: Optional[Set[Tuple[Member, MemberAddress]]] = None
        self.pair_counts: Dict[Tuple[Member, MemberAddress], int] = {}
        self.pair_grew: Dict[Tuple[Member, MemberAddress], float] = {}


class CounterSampler:
    """Reads every Uplink's counters on an interval, and tells what its far end has been heard doing.

    Attributes:
        interval: Seconds between samples: a third of the keepalive interval unless given.
        window: Seconds a far end may stay silent before it reads DOWN, and
            within which a counted address still counts as seen: :data:`FAR_END_INTERVALS` keepalive intervals.
    """

    def __init__(
        self,
        context: UplinkContext,
        rstp_blocked: Callable[[Vni], bool],
        keepalive_interval: float = KEEPALIVE_INTERVAL,
        interval: Optional[float] = None,
    ) -> None:
        """Start with nothing heard.

        Args:
            context: The host, Uplinks, disabled VNIs, lock and clock the sampler reads. A count
                that moves on a disabled Uplink is not news.
            rstp_blocked: Says whether RSTP blocks an Uplink's port: a count that moves on a spare is not news either.
            keepalive_interval: Seconds between an Uplink's keepalives.
            interval: Seconds between samples; None for a third of ``keepalive_interval``.
        """
        self.host = context.host
        self.interval: float = interval if interval is not None else keepalive_interval / FAR_END_INTERVALS
        self.window: float = FAR_END_INTERVALS * keepalive_interval
        self._uplinks = context.uplinks
        self._serial_lock = context.serial
        self._clock = context.clock
        self._silenced = context.disabled
        self._rstp_blocked = rstp_blocked
        self._heard: Dict[Vni, _Heard] = {}

    def _uplinks_by_vni(self) -> Dict[Vni, Tuple[CrossConnectName, Uplink]]:
        """Return every Uplink on this server by its VNI, each with the name of its Cross-connect."""
        return {vni: (name, uplink) for name, held in self._uplinks.items() for vni, uplink in held.items()}

    def _heard_of(self, vni: Vni) -> _Heard:
        """Return what is kept for an Uplink, made empty when it has none yet."""
        return self._heard.setdefault(vni, _Heard())

    async def sample(self) -> None:
        """Take one sample of every Uplink's counters, stamping any growth at the time of the sample.

        This is the sampler's only read of the counters. It holds the serial
        lock, as the membership changes do, so a sample never sees an Uplink or
        its counting flows half made. A failed sample is logged, and the next one still comes.
        """
        async with self._serial_lock():
            try:
                await self._read()
            except Exception as exc:  # the next sample still comes
                logger.warning(f"Could not sample the Uplinks' counters: {exc}")

    async def _read(self) -> None:
        """Read every Uplink's counters off the event loop, and stamp any growth at the time of this read.

        The stored count is the zero point growth is measured from: set when the
        Uplink or its counting flows are made (see :meth:`zero` and
        :meth:`count`). A count that falls, as a rebuilt flow's does, becomes the
        new baseline and is not growth. A server Uplink's far end is heard only
        through its own keepalive flow's count; an equipment Uplink's through its
        device's frames. Each counted address is read the same way: a count that
        grows while its Uplink is up stamps that pair's last growth, and a count
        that falls does not.
        """
        held = self._uplinks_by_vni()
        counters = await asyncio.to_thread(_uplink_counters, self.host, held)
        now = self._clock()
        for vni, (frames, accepted) in counters.items():
            if vni not in self._uplinks_by_vni():  # taken down while the counters were read
                continue
            heard = self._heard_of(vni)
            previous = heard.counters
            heard.counters = (frames, accepted)
            if previous is not None and _far_end_counter_grew(held[vni][1], previous, (frames, accepted)):
                heard.last_grew = now
        counted = {vni: set(heard.counted) for vni, heard in self._heard.items() if heard.counted and vni in held}
        packets = await asyncio.to_thread(_address_counters, self.host, {vni: held[vni][0] for vni in counted})
        for vni, pairs in counted.items():
            if vni not in self._uplinks_by_vni():  # taken down while the counts were read
                continue
            heard = self._heard_of(vni)
            for pair in pairs:
                count = packets[vni].get(pair[1], 0)
                # A disabled Uplink has no far end, so a count that moves while it is off is not news;
                # nor is one on a spare, whose port takes the members' own frames back from round a ring.
                if count > heard.pair_counts.get(pair, 0) and vni not in self._silenced and not self._rstp_blocked(vni):
                    heard.pair_grew[pair] = now
                heard.pair_counts[pair] = count

    async def zero(self, name: CrossConnectName, vni: Vni, uplink: Uplink) -> None:
        """Set an Uplink's zero point: its device's frames and its keepalives heard as they stand now, with no growth stamped.

        Made when the Uplink is, before its far end can send, so the first sample
        counts only what arrives after this read. Only this Uplink is read, so
        growth another Uplink's next sample has yet to stamp is not lost.

        Args:
            name: The Cross-connect's name.
            vni: The Uplink's VXLAN Network Identifier.
            uplink: The Uplink.
        """
        counters = await asyncio.to_thread(_uplink_counters, self.host, {vni: (name, uplink)})
        self._heard_of(vni).counters = counters[vni]

    async def count(self, name: CrossConnectName, vni: Vni, pairs: Set[Tuple[Member, MemberAddress]]) -> bool:
        """Make an Uplink's counting flows count exactly ``pairs``' addresses, and keep only those pairs' last growth.

        The flows are rebuilt only when the pairs change, since a rebuild starts
        their counts again from zero; what the new flows already count is the
        baseline, not news, and the sampler counts what arrives after. A rebuild
        keeps each pair's last growth, so a far-end duplicate seen within the
        window stays listed through it; a pair no longer counted is dropped with
        its last growth.

        Args:
            name: The Cross-connect's name, whose Uplink must exist.
            vni: The Uplink's VXLAN Network Identifier.
            pairs: Each (member, address) pair the flows must count.

        Returns:
            Whether the flows were rebuilt, so the addresses are worth a probe.

        Raises:
            LinkError: If the Host machine refused a flow, or the Uplink's port has no number yet.
        """
        heard = self._heard_of(vni)
        rebuilt = heard.counted != pairs
        if rebuilt:
            addresses = sorted({address for _, address in pairs})
            await asyncio.to_thread(self.host.install_address_counters, name, vni, addresses)
            heard.counted = pairs
            heard.pair_counts = {}
            packets = await asyncio.to_thread(_address_counters, self.host, {vni: name})
            heard.pair_counts = {pair: packets[vni].get(pair[1], 0) for pair in heard.counted}
        heard.pair_grew = {pair: when for pair, when in heard.pair_grew.items() if pair in pairs}
        return rebuilt

    def addresses(self, vni: Vni) -> List[MemberAddress]:
        """Return the addresses an Uplink's counting flows count, sorted; none before they are made."""
        heard = self._heard.get(vni)
        return sorted({address for _, address in (heard.counted if heard is not None and heard.counted else set())})

    def seen(self, vni: Vni) -> List[Tuple[Member, MemberAddress]]:
        """Return the (member, address) pairs whose count grew on an Uplink within the window, in member and address order."""
        heard = self._heard.get(vni)
        if heard is None:
            return []
        now = self._clock()
        return [pair for pair, grew in sorted(heard.pair_grew.items()) if now - grew <= self.window]

    def clear_seen(self, vni: Vni) -> None:
        """Forget the addresses seen over an Uplink, as when it is switched off or RSTP blocks it."""
        heard = self._heard.get(vni)
        if heard is not None:
            heard.pair_grew = {}

    def far_end(self, vni: Vni, uplink: Uplink) -> Tuple[str, Optional[int]]:
        """Say whether an Uplink's far end is up, and how many whole seconds ago anything from it was last counted.

        A server Uplink is ``up`` while its counters grew within the window, and
        ``down`` otherwise, including before anything has arrived. Equipment sends
        no keepalive: it reads ``no_frames_yet`` until a frame arrives, then ``up``
        for good, so a quiet device is never called down.

        Args:
            vni: The Uplink's VXLAN Network Identifier.
            uplink: The Uplink.

        Returns:
            The state, and the seconds since the counters last grew, or None when
            they never have.
        """
        heard = self._heard.get(vni)
        last = heard.last_grew if heard is not None else None
        if last is None:
            return ("no_frames_yet" if uplink.kind.equipment else "down"), None
        silent = self._clock() - last
        if uplink.kind.equipment:
            return "up", int(silent)
        return ("up" if silent <= self.window else "down"), int(silent)

    def forget(self, vni: Vni) -> None:
        """Forget everything heard of an Uplink."""
        self._heard.pop(vni, None)
