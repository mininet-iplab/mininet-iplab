"""The ring guard: finds a ring an Uplink closed, and has the Uplink that closed it Disabled.

Each tick the guard reads every Cross-connect's returned ring probes, decides
whether the newest enabled Uplink closed a ring, sends the interval's probes,
and, after a guard wait, confirms before it cuts. It knows nothing of the web
tier: it is given the Uplinks to watch, and asks its caller to Disable one.
"""

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, FrozenSet, List, Optional, Set, Tuple

from mniplab.constants import RING_PROBE_INTERVAL
from mniplab.crossconnect.naming import uplink_device
from mniplab.crossconnect.values import CrossConnectName, Vni
from mniplab.errors import LinkError
from mniplab.logging import get_logger

from .values import UplinkContext

logger = get_logger(__name__)

#: The reason an Uplink is Disabled when its server found a ring through it.
RING_FOUND = "ring found"

#: Seconds after an Uplink is added or Enabled during which it counts as new.
RING_FRESH_SECONDS = 60.0

#: Suspect intervals in a row before a server cuts an Uplink that is not new.
RING_PATIENCE = 3

#: Suspect intervals in a row before a server cuts a new Uplink whose reads fail rather than grow.
RING_FRESH_PATIENCE = 2

#: Seconds a server waits, after growth and one more probe round, before it cuts (the G.8032 guard default).
RING_CONFIRM_SECONDS = 0.5


@dataclass
class _Run:
    """What the guard keeps for one Cross-connect: its count and its run of suspect intervals.

    Attributes:
        count: The probes returned as last read; None means the next good read is the baseline.
        skipped: The devices its last count left out because RSTP blocks them.
        suspects: Its run of suspect intervals.
        started: When that run began, on the guard's clock.
        grew: Whether the count grew during the run.
    """

    count: Optional[int] = None
    skipped: FrozenSet[str] = frozenset()
    suspects: int = 0
    started: float = 0.0
    grew: bool = False


class RingGuard:
    """Watches Cross-connects' ring probes and has the Uplink that closed a ring Disabled.

    Attributes:
        probe_interval: Seconds between ticks.
        confirm_seconds: Seconds the guard waits after growth before it cuts.
        fresh_seconds: How long after an Uplink is added or Enabled it counts as new: a ring
            found while it is the newest enabled Uplink is cut through it first.
    """

    def __init__(
        self,
        context: UplinkContext,
        disable: Callable[[CrossConnectName, Vni], Awaitable[None]],
        on_blocked: Callable[[Vni], None],
        rstp: Callable[[], bool],
        probe_interval: float = RING_PROBE_INTERVAL,
        confirm_seconds: float = RING_CONFIRM_SECONDS,
        fresh_seconds: float = RING_FRESH_SECONDS,
    ) -> None:
        """Start with no run and no Uplink changed.

        Args:
            context: The host, Uplinks, disabled VNIs, lock and clock the guard reads.
            disable: Disables an Uplink given its Cross-connect's name and VNI, with the lock held; raises ValueError when it cannot.
            on_blocked: Called with the VNI of each server Uplink found blocked by RSTP.
            rstp: Says whether RSTP is on, so blocked Uplinks are read and left out of the count.
            probe_interval: Seconds between ticks.
            confirm_seconds: Seconds to wait after growth before cutting.
            fresh_seconds: How long after a change an Uplink counts as new.
        """
        self.host = context.host
        self.probe_interval = probe_interval
        self.confirm_seconds = confirm_seconds
        self.fresh_seconds = fresh_seconds
        self._uplinks = context.uplinks
        self._disabled = context.disabled
        self._serial_lock = context.serial
        self._clock = context.clock
        self._disable = disable
        self._on_blocked = on_blocked
        self._rstp = rstp
        self._probe_mac: bytes = self.host.ring_probe_mac()
        self._runs: Dict[CrossConnectName, _Run] = {}
        self._changed: Dict[Vni, float] = {}
        self._found: Set[Vni] = set()
        self._blocked: Set[Vni] = set()

    # Reads

    def rstp_blocked(self, vni: Vni) -> bool:
        """Say whether RSTP was blocking an Uplink when the guard last read its port."""
        return vni in self._blocked

    def ring_found(self, vni: Vni) -> bool:
        """Say whether an Uplink was Disabled because a ring was found through it."""
        return vni in self._found

    # What the service tells it

    def _run_of(self, name: CrossConnectName) -> _Run:
        """Return a Cross-connect's run, made empty when it has none yet."""
        return self._runs.setdefault(name, _Run())

    def touch(self, vni: Vni) -> None:
        """Note that an Uplink was added or Enabled just now, so it counts as new."""
        self._changed[vni] = self._clock()

    def clear_found(self, vni: Vni) -> None:
        """Forget that a ring was found through an Uplink, as Enabling it does."""
        self._found.discard(vni)

    def restart(self, name: CrossConnectName) -> None:
        """Start a Cross-connect's run again, and make the next good read its baseline, as after an Uplink is Disabled or Enabled."""
        run = self._run_of(name)
        run.suspects = 0
        run.count = None

    def forget_uplink(self, vni: Vni) -> None:
        """Forget everything kept for an Uplink."""
        self._changed.pop(vni, None)
        self._found.discard(vni)
        self._blocked.discard(vni)

    def forget(self, name: CrossConnectName) -> None:
        """Forget a Cross-connect's run, as it goes with the Cross-connect."""
        self._runs.pop(name, None)

    async def sync_flows(self, name: CrossConnectName) -> None:
        """Rebuild a Cross-connect's ring probe flows over the Uplinks it holds now, and restart their count from zero.

        With no Uplink the flows are removed and the run is forgotten.

        Args:
            name: The Cross-connect's name.

        Raises:
            LinkError: If the Host machine refused a flow or an Uplink has no port yet.
        """
        devices = [uplink_device(vni) for vni in self._uplinks.get(name, {})]
        await asyncio.to_thread(self.host.install_ring_probe_flows, name, devices, self._probe_mac)
        if devices:
            run = self._run_of(name)
            run.count = 0
            run.suspects = 0
        else:
            self.forget(name)

    # The tick

    async def _read_count(self, name: CrossConnectName) -> Optional[int]:
        """Read a Cross-connect's returned probes, leaving out the server Uplinks RSTP is blocking.

        A blocked port takes its own probe back from round the ring, which is
        no sign of a ring RSTP has not already broken. With RSTP off nothing is left out.
        Each tick this also reads whether each server Uplink is blocked, and
        records the blocked ones for the listing. The return counters only grow, so
        a port that stops being left out brings in every probe it took back while
        it was blocked: when the ports left out change, the next good read is the
        baseline, as after a rebuild.

        Args:
            name: The Cross-connect's name.

        Returns:
            The count, or None when it could not be read.
        """
        blocked: List[str] = []
        held = self._uplinks.get(name, {})
        for vni in held:
            self._blocked.discard(vni)
        if self._rstp():
            for vni, uplink in held.items():
                device = uplink_device(vni)
                if not uplink.kind.equipment and await asyncio.to_thread(self.host.uplink_blocked, device):
                    blocked.append(device)
                    self._blocked.add(vni)
                    self._on_blocked(vni)
        skipped = frozenset(blocked)
        run = self._run_of(name)
        if skipped != run.skipped:
            run.count = None
        run.skipped = skipped
        return await asyncio.to_thread(self.host.ring_return_count, name, blocked)

    def _changed_at(self, vni: Vni) -> float:
        """Return when an Uplink was added or last Enabled, or minus infinity when that is not known."""
        return self._changed.get(vni, float("-inf"))

    def _newest_changed(self, vnis: List[Vni]) -> Vni:
        """Return the Uplink added or Enabled last: the latest change wins, and among equal times the one added last.

        Args:
            vnis: The Uplinks to choose from, in the order they were added; at least one.
        """
        return max(reversed(vnis), key=self._changed_at)

    def _cuttable(self, name: CrossConnectName) -> List[Vni]:
        """Return the Uplinks the guard may cut: those enabled and not blocked by RSTP.

        A blocked server Uplink carries no traffic, so any ring through it is already
        broken; cutting it would leave the real ring running.

        Args:
            name: The Cross-connect's name.

        Returns:
            Their VNIs, in the order they were added.
        """
        return [vni for vni in self._uplinks.get(name, {})
                if vni not in self._disabled and vni not in self._blocked]

    async def _check(self, name: CrossConnectName) -> Tuple[bool, Optional[Tuple[Vni, Optional[int]]]]:
        """Read one Cross-connect's returned probes and decide whether the newest enabled Uplink closed a ring.

        A Cross-connect with one Uplink, or none enabled, cannot be in a ring, so it is
        left alone. An interval is suspect when the count grew or could not be read (a
        closed ring floods the switch and reads can be slow or fail). A good read with no
        growth ends the run. The newest Uplink that is enabled and not blocked by RSTP
        (latest add or Enable time) is a candidate when it was new at the first suspect
        interval of the run and the count grew, or after :data:`RING_FRESH_PATIENCE`
        suspect intervals in a row; if it was not new, after :data:`RING_PATIENCE` in a
        row, so the servers at the ends of the closing Uplink act first and the others
        usually find the ring already broken. A count that fell with a rebuild is a new
        baseline, not a ring.

        A candidate that growth pointed to is not cut yet: it is returned to be confirmed
        (see :meth:`_confirm`), because the growth may be probes sent before another
        server cut the ring. A run of failed reads alone, with no growth, is cut here, as
        there is nothing to compare. Runs with the serial lock held.

        Args:
            name: The Cross-connect's name.

        Returns:
            Whether the count was read, and the candidate Uplink's VNI with the count to
            confirm against (None when no good read is known), or None when nothing is to
            be confirmed.
        """
        count = await self._read_count(name)
        run = self._run_of(name)
        baseline = run.count
        grew = count is not None and baseline is not None and count > baseline
        if count is not None:
            run.count = count
        enabled = self._cuttable(name)
        if not (len(self._uplinks[name]) > 1 and enabled and (count is None or grew)):
            run.suspects = 0
            return count is not None, None
        suspects = run.suspects + 1
        run.suspects = suspects
        if suspects == 1:
            run.started = self._clock()
            run.grew = grew
        else:
            run.grew = run.grew or grew
        newest = self._newest_changed(enabled)
        age = run.started - self._changed_at(newest)
        fresh = age < self.fresh_seconds
        if (fresh and grew) or suspects >= (RING_FRESH_PATIENCE if fresh else RING_PATIENCE):
            if run.grew:
                return count is not None, (newest, run.count)
            await self._cut(name, newest)
        return count is not None, None

    async def _cut(self, name: CrossConnectName, vni: Vni) -> None:
        """Disable the Uplink that closed a ring and mark it, with the serial lock held.

        After the cut the next good read is the baseline.

        Args:
            name: The Cross-connect's name.
            vni: The Uplink's VXLAN Network Identifier.
        """
        try:
            await self._disable(name, vni)
        except ValueError as exc:
            logger.warning(f"Ring found on {name} but {exc}")
        else:
            self._found.add(vni)
            logger.warning(f"Ring found on {name}: the Uplink with VNI {vni} was Disabled")
            self._run_of(name).count = await self._read_count(name)

    async def _send_probes(self, name: CrossConnectName) -> None:
        """Send one probe round out of each enabled Uplink of a Cross-connect."""
        for vni in list(self._uplinks.get(name, {})):
            if vni in self._disabled:
                continue
            try:
                await asyncio.to_thread(self.host.send_ring_probe, name, uplink_device(vni), self._probe_mac)
            except (OSError, LinkError) as exc:
                logger.warning(f"Ring probe out of the Uplink {vni} on {name} failed: {exc}")

    async def _confirm(self, name: CrossConnectName, vni: Vni, recorded: Optional[int]) -> None:
        """Cut the candidate Uplink if the count grew again since it was recorded, once the guard time has passed.

        Runs with the serial lock held, after the guard wait. Does nothing when the Cross-connect
        or the candidate is gone, the candidate is Disabled or no longer the newest enabled
        Uplink. A read with no growth ends the run and becomes the baseline. A read that
        fails counts as confirmation: a closed ring floods the switch.

        Args:
            name: The Cross-connect's name.
            vni: The candidate Uplink's VXLAN Network Identifier.
            recorded: The count recorded when the candidate was found, or None if none is known.
        """
        held = self._uplinks.get(name)
        if held is None or vni not in held or vni in self._disabled:
            return
        enabled = self._cuttable(name)
        newest = self._newest_changed(enabled) if enabled else None
        if newest != vni:
            return
        count = await self._read_count(name)
        run = self._run_of(name)
        if vni in self._blocked:  # RSTP blocked it during the wait: the ring is already broken
            run.suspects = 0
            return
        if count is not None:
            run.count = count
            if recorded is None or count <= recorded:
                run.suspects = 0
                return
        await self._cut(name, vni)

    async def tick(self) -> None:
        """Read each Cross-connect's returned probes and cut a ring where it was closed, then send the interval's probes.

        See :meth:`_check` for the rule. A Cross-connect whose count could not be read
        is sent no probe this interval. The count is read before the probes are sent. Where
        growth points to an Uplink, one probe round goes out at once, the tick waits
        ``confirm_seconds`` without the serial lock, and the Uplink is cut only if the
        count grew again (see :meth:`_confirm`). Takes the serial lock itself.
        """
        confirms: List[Tuple[CrossConnectName, Vni, Optional[int]]] = []
        async with self._serial_lock():
            unread: Set[CrossConnectName] = set()
            for name in sorted(self._uplinks):
                read, candidate = await self._check(name)
                if candidate is not None:
                    confirms.append((name, candidate[0], candidate[1]))
                if not read:
                    unread.add(name)
            confirming = {name for name, _, _ in confirms}
            for name in sorted(self._uplinks):
                if name in confirming or name not in unread:
                    await self._send_probes(name)
        if not confirms:
            return
        await asyncio.sleep(self.confirm_seconds)
        async with self._serial_lock():
            for name, vni, recorded in confirms:
                await self._confirm(name, vni, recorded)
