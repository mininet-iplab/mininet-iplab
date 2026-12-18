"""The Uplink side of the Cross-connect service: making, watching and taking down each Cross-connect's Uplinks.

An Uplink is a VXLAN tunnel from a Cross-connect to one far end. This layer owns
the Uplinks and what the server keeps for them: their keepalive, sampler and
ring guard tasks, their flows and filters, the members' MTU, and the hub mark.
The membership operations and the listing are the service built on it.

:class:`UplinkLifecycle` is one class's Uplink half, split from
:class:`CrossConnectService` for size: the service subclasses it and shares its
state, as holding it by composition would only add a prefix to every access.
"""

import asyncio
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Set, Tuple, Type

from mniplab.constants import (
    HUB_RSTP_PRIORITY, KEEPALIVE_INTERVAL, RING_PROBE_INTERVAL, STANDARD_MTU, VXLAN_PORT,
)
from mniplab.crossconnect.frames import send_keepalive
from mniplab.crossconnect.host import CrossConnectHost
from mniplab.crossconnect.naming import uplink_device
from mniplab.crossconnect.values import CrossConnectName, FarEnd, MemberAddress, Vni
from mniplab.errors import LinkError
from mniplab.logging import get_logger

from .. import uplink_snippets
from ..config import settings
from ..services import LabLifecycleService
from .ring_guard import RING_CONFIRM_SECONDS, RING_FOUND, RING_FRESH_SECONDS, RingGuard
from .sampler import CounterSampler
from .values import Member, Uplink, UplinkContext, uplink_values

logger = get_logger(__name__)


async def best_effort(step: Awaitable[Any], failure: str, errors: Type[Exception] = LinkError) -> bool:
    """Run one step that must not fail its caller, logging a refusal rather than raising it.

    Used after a change that has already stood, where a Host machine refusal can only be
    reported: the flows, MTU and device state are corrected by the next change.

    Args:
        step: The awaitable to run.
        failure: What could not be done, finishing "Could not ...".
        errors: The exception type to log and swallow.

    Returns:
        True if the step succeeded, False if it was refused.
    """
    try:
        await step
    except errors as exc:
        logger.warning(f"Could not {failure}: {exc}")
        return False
    return True


async def keepalive_loop(
    name: CrossConnectName,
    vni: Vni,
    send: Callable[[CrossConnectName, Vni], None] = send_keepalive,
    interval: float = KEEPALIVE_INTERVAL,
    probe: Optional[Callable[[], Awaitable[None]]] = None,
) -> None:
    """Send a keepalive out of a Cross-connect's Uplink every ``interval`` seconds, until the task is cancelled.

    Each tick also runs ``probe`` after the keepalive, when one is given.

    Args:
        name: The Cross-connect's name.
        vni: The Uplink's VXLAN Network Identifier.
        send: Sends one keepalive; the default sends the real frame.
        interval: Seconds between keepalives.
        probe: Run on each tick after the keepalive, or None for no probe.
    """
    while True:
        await asyncio.sleep(interval)
        try:
            send(name, vni)
        except (OSError, LinkError) as exc:
            logger.warning(f"Keepalive out of the Uplink {vni} on {name} failed: {exc}")
        if probe is not None:
            await probe()


class UplinkLifecycle:
    """Gives Cross-connects Uplinks and keeps them: makes and takes down each Uplink on the Host machine, and watches it.

    Attributes:
        members: Each Cross-connect's name, with the External Interfaces on it.
            A name is present only while it has members.
        uplinks: Each Cross-connect's Uplinks, by its name and then their VNI,
            which is unique on this server. A name is present only while it
            has an Uplink, and an Uplink goes with its Cross-connect.
        host: The Host machine's Cross-connect plumbing, reached only through this object.
        background_tasks: Whether an Uplink starts the keepalive, sampler and ring probe tasks.
        keepalive_interval: Seconds between keepalives. A server Uplink's far
            end reads DOWN after three of them in silence.
        keepalives: The keepalive task of each Uplink that has one running, by VNI.
        disabled_uplinks: The VNIs of the Uplinks that are switched off.
        sample_task: The sampler's task, while one runs.
        ring_task: The ring guard's task, while one runs.
        sampler: Reads the Uplinks' counters, and tells what their far ends have been heard doing.
        ring_guard: Finds a ring an Uplink closed and has that Uplink Disabled.
    """

    def __init__(
        self,
        labs: LabLifecycleService,
        run: Callable[..., Awaitable[Any]],
        publish: Optional[Callable[[str], Awaitable[Any]]] = None,
        host: Optional[CrossConnectHost] = None,
        background_tasks: bool = True,
        keepalive_interval: float = KEEPALIVE_INTERVAL,
        sample_interval: Optional[float] = None,
        ring_probe_interval: float = RING_PROBE_INTERVAL,
        ring_confirm_seconds: float = RING_CONFIRM_SECONDS,
        ring_fresh_seconds: float = RING_FRESH_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Start with no Cross-connect or Uplink.

        Args:
            labs: The manager's table of running Labs.
            run: The registry's seam for one Lab handle operation, called as ``run(key, fn)``.
            publish: Sends one running Lab's Topology to its browsers, called once a
                change to its External Interfaces' states has been made; None sends nothing.
            host: The Host machine's Cross-connect plumbing; None gets the real one.
            background_tasks: False starts no keepalive, sampler or ring probe task.
            keepalive_interval: Seconds between keepalives.
            sample_interval: Seconds between the sampler's samples; None for a third of the keepalive interval.
            ring_probe_interval: Seconds between ring probes.
            ring_confirm_seconds: Seconds the ring guard waits, after growth, before it cuts.
            ring_fresh_seconds: How long after an Uplink is added or Enabled it counts as new.
            clock: The time, in seconds, against which a far end's silence and an Uplink's age are measured.
        """
        self._labs = labs
        self._run = run
        self._publish = publish
        self.host = host if host is not None else CrossConnectHost()
        self.background_tasks = background_tasks
        self.members: Dict[CrossConnectName, Set[Member]] = {}
        self.uplinks: Dict[CrossConnectName, Dict[Vni, Uplink]] = {}
        self.keepalive_interval = keepalive_interval
        self.keepalives: Dict[Vni, "asyncio.Task[None]"] = {}
        self.sample_task: Optional[asyncio.Task] = None
        self.ring_task: Optional[asyncio.Task] = None
        self.disabled_uplinks: Set[Vni] = set()
        # The Cross-connects the Instructor marked as this server's hub.
        self._hubs: Set[CrossConnectName] = set()
        # Made on first use, per event loop: a Lock binds to the loop that first
        # waits on it, and one registry outlives a server's loop.
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None
        context = UplinkContext(self.host, self.uplinks, self.disabled_uplinks, self._serial_lock, clock)
        self.ring_guard = RingGuard(
            context, self._disable_for_ring,
            on_blocked=lambda vni: self.sampler.clear_seen(vni),
            rstp=lambda: settings.crossconnect_rstp,
            probe_interval=ring_probe_interval, confirm_seconds=ring_confirm_seconds,
            fresh_seconds=ring_fresh_seconds,
        )
        self.sampler = CounterSampler(
            context, self.ring_guard.rstp_blocked, keepalive_interval=keepalive_interval, interval=sample_interval,
        )

    def _serial_lock(self) -> asyncio.Lock:
        """Return the lock serialising connects and disconnects on the running event loop."""
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def _disable_for_ring(self, name: CrossConnectName, vni: Vni) -> None:
        """Disable the Uplink the ring guard found a ring through, with the serial lock held."""
        await self._set_uplink_state(name, vni, False)

    def _name_of(self, member: Member) -> Optional[CrossConnectName]:
        """Return the Cross-connect an External Interface is on, or None."""
        for name, members in self.members.items():
            if member in members:
                return name
        return None

    def _sender_pairs(self) -> List[FarEnd]:
        """Return the far end and port of every Uplink on this server, which the Host machine's sender filter keeps."""
        return [uplink.far_end for held in self.uplinks.values() for uplink in held.values()]

    def _known(self, name: str) -> CrossConnectName:
        """Return the name of a Cross-connect that exists, as the service holds it.

        Args:
            name: A Cross-connect's name as a request carries it.

        Returns:
            The name, as a validated name.

        Raises:
            LookupError: No Cross-connect is named ``name``.
        """
        for known in self.members:
            if known == name:
                return known
        raise LookupError(f"No Cross-connect named {name}")

    def _find_uplink(self, name: CrossConnectName, vni: int) -> Uplink:
        """Return a Cross-connect's Uplink by its VNI.

        Args:
            name: The name of a Cross-connect that exists.
            vni: The Uplink's VXLAN Network Identifier.

        Returns:
            The Uplink.

        Raises:
            LookupError: The Cross-connect has no Uplink with this VNI.
        """
        uplink = next((held for held in self.uplinks.get(name, {}).values() if held.vni == vni), None)
        if uplink is None:
            raise LookupError(f"Cross-connect {name} has no Uplink with VNI {vni}")
        return uplink

    async def _set_mtu(self, member: Member, mtu: int) -> None:
        """Set one member External Interface's MTU, both ends, through its Lab.

        Args:
            member: The External Interface; its Lab must be running.
            mtu: The MTU, in bytes.

        Raises:
            ValueError: The Lab refused the MTU, or is not running.
        """
        await self._run(
            member.key, lambda h: h.set_external_mtu(member.node, member.interface, mtu),
        )

    async def _clamp(self, name: CrossConnectName, member: Member) -> None:
        """Give a member that has just connected to its Cross-connect's Uplink MTU, when the Cross-connect has an Uplink.

        Args:
            name: The Cross-connect's name.
            member: The member that connected.
        """
        held = self.uplinks.get(name)
        if held:
            await self._set_mtu(member, self._members_mtu(name))

    def _members_mtu(self, name: CrossConnectName) -> int:
        """The MTU a Cross-connect's members take: the smallest among its Uplinks, Disabled ones included, or the standard MTU with none.

        Args:
            name: The Cross-connect's name.

        Returns:
            The MTU, in bytes.
        """
        held = self.uplinks.get(name)
        return min(uplink.mtu for uplink in held.values()) if held else STANDARD_MTU

    async def _reset_member_mtus(self, name: CrossConnectName) -> None:
        """Set every member of a Cross-connect whose Lab is running to the MTU its Uplinks now call for, logging a refusal.

        Args:
            name: The Cross-connect's name.
        """
        mtu = self._members_mtu(name)
        for member in sorted(self.members.get(name, set())):
            if self._labs.get(member.key) is None:
                continue
            await best_effort(  # the change stands; the Interface keeps its MTU
                self._set_mtu(member, mtu), f"set the MTU of {member.node}/{member.interface}", Exception,
            )

    async def _set_member_mtus(self, name: CrossConnectName, mtu: int) -> None:
        """Set every member of a Cross-connect to ``mtu``, stopping at the first refusal.

        Args:
            name: The Cross-connect's name.
            mtu: The MTU, in bytes.

        Raises:
            ValueError: A member's MTU was refused, naming the member.
        """
        for member in sorted(self.members[name]):
            try:
                await self._set_mtu(member, mtu)
            except Exception as exc:
                raise ValueError(
                    f"Could not set the MTU of {member.node}/{member.interface}: {exc}"
                ) from exc

    def _uplink_view(self, name: CrossConnectName, vni: Vni) -> Optional[Dict[str, Any]]:
        """Describe a Cross-connect's Uplink, or None when it has none with this VNI.

        Args:
            name: The Cross-connect's name.
            vni: The Uplink's VXLAN Network Identifier.

        Returns:
            The kind, far end, VNI, port and MTU, the far end's state and how long
            ago anything from it was last counted, whether the Uplink is disabled
            and why when the server did it, whether RSTP is blocking it as of the ring probe's last read, the DHCP and RA flag, and the config snippets: None for a server Uplink.
        """
        uplink = self.uplinks.get(name, {}).get(vni)
        if uplink is None:
            return None
        snippets = None
        if uplink.kind.equipment:
            snippets = uplink_snippets.render(
                vni=uplink.vni, port=uplink.far_end.port, far_end=uplink.far_end.address, mtu=uplink.mtu,
                remote=settings.uplink_address,
            )
        state, last_heard = self.sampler.far_end(vni, uplink)
        return {
            "kind": uplink.kind.value,
            "far_end": uplink.far_end.address,
            "vni": uplink.vni,
            "port": uplink.far_end.port,
            "mtu": uplink.mtu,
            "far_end_state": state,
            "last_heard_seconds": last_heard,
            "far_end_window_seconds": round(self.sampler.window),
            "disabled": vni in self.disabled_uplinks,
            "disabled_reason": RING_FOUND if self.ring_guard.ring_found(vni) else None,
            "rstp_blocked": not uplink.kind.equipment and self.ring_guard.rstp_blocked(vni),
            "pass_dhcp_ra": uplink.pass_dhcp_ra,
            "snippets": snippets,
        }

    async def add_uplink(
        self,
        name: str,
        kind: str,
        far_end: str,
        vni: int,
        port: int = VXLAN_PORT,
        mtu: Optional[int] = None,
        pass_dhcp_ra: bool = False,
    ) -> Dict[str, Any]:
        """Give a Cross-connect an Uplink: a VXLAN tunnel to a far end, with every member's MTU clamped to suit.

        The Cross-connect's DHCP and RA filter and ring probe flows are rebuilt
        over its Uplinks. A filter that cannot be made takes the Uplink back off.

        Args:
            name: The Cross-connect's name, which must exist.
            kind: ``server`` or ``equipment``.
            far_end: The far end's IPv4 or IPv6 address.
            vni: The VXLAN Network Identifier, 1 to 16777215.
            port: The UDP port both ends use; 4789 by default.
            mtu: The MTU every member is set to, or None for 1450 over IPv4 and
                1430 over IPv6.
            pass_dhcp_ra: Whether an equipment Uplink passes DHCP and RA; False by default.

        Returns:
            ``name`` and the Uplink, as :meth:`list_cross_connects` describes it.

        Raises:
            LookupError: No Cross-connect is named ``name``.
            ValueError: This server has no Uplink address yet, the Cross-connect
                already has an Uplink to this far end, a value is out of range, the flag is set
                on a server Uplink, another Uplink on this server already uses
                the VNI, or the Host machine, a member or the filter refused the Uplink.
        """
        async with self._serial_lock():
            name = self._known(name)
            if settings.uplink_address is None:
                raise ValueError("Set this server's Uplink address in Server settings first")
            uplink = uplink_values(kind, far_end, vni, port, mtu, pass_dhcp_ra)
            for held_uplink in self.uplinks.get(name, {}).values():
                if held_uplink.far_end.address == uplink.far_end.address:
                    raise ValueError(
                        f"{name} already has an Uplink to {uplink.far_end.address} (VNI {held_uplink.vni})"
                    )
            for other_name, held in self.uplinks.items():
                if uplink.vni in held:
                    raise ValueError(f"VNI {uplink.vni} is already used by the Uplink on {other_name}")
            others = self._sender_pairs()
            try:
                await asyncio.to_thread(
                    self.host.add_uplink,
                    name, uplink.vni, uplink.far_end, uplink.mtu,
                    settings.uplink_address,
                    others=others, equipment=uplink.kind.equipment, rstp=settings.crossconnect_rstp,
                )
            except LinkError as exc:
                raise ValueError(f"Could not make the Uplink on {name}: {exc}") from exc
            try:
                await self._set_member_mtus(name, min(uplink.mtu, self._members_mtu(name)))
            except ValueError:
                await self._undo_uplink(name, uplink.vni)
                raise
            self._forget_uplink(name, uplink.vni)  # whatever a refused removal left behind
            self.uplinks.setdefault(name, {})[uplink.vni] = uplink
            self.ring_guard.touch(uplink.vni)
            try:
                await self._sync_filter(name, self.members[name])
                await self.ring_guard.sync_flows(name)
                await self._sync_hub_priority(name)
                if not uplink.kind.equipment:
                    await asyncio.to_thread(self.host.install_keepalive_counter, name, uplink.vni)
            except LinkError as exc:
                self._forget_uplink(name, uplink.vni)
                await self._undo_uplink(name, uplink.vni)
                await best_effort(self._sync_hub_priority(name), f"set the RSTP priority of {name}")
                raise ValueError(f"Could not set the flows on {name}: {exc}") from exc
            await self.sampler.zero(name, uplink.vni, uplink)  # the baseline, before the far end can send
            self._start_keepalive(name, uplink)
            self._start_sampler()
            self._start_ring_probe()
        await self._publish_changed([name])
        return {"name": name, "uplink": self._uplink_view(name, uplink.vni)}

    async def remove_uplink(self, name: str, vni: int) -> Dict[str, Any]:
        """Take a Cross-connect's Uplink off: the far end is cut off, and the members take the smallest MTU of the Uplinks left, or 1500 with none.

        Args:
            name: The Cross-connect's name.
            vni: The Uplink's VXLAN Network Identifier.

        Returns:
            ``name``, and ``uplink``, which is None now.

        Raises:
            LookupError: No Cross-connect is named ``name``, or it has no Uplink with this VNI.
            ValueError: The Host machine would not let go of the Uplink, so it stays.
        """
        async with self._serial_lock():
            name = self._known(name)
            uplink = self._find_uplink(name, vni)
            try:
                await self._remove_uplink_and_resync(name, uplink.vni)
            except LinkError as exc:
                raise ValueError(f"Could not remove the Uplink from {name}: {exc}") from exc
        await self._publish_changed([name])
        return {"name": name, "uplink": None}

    async def set_pass_dhcp_ra(self, name: str, vni: int, value: bool) -> Dict[str, Any]:
        """Set whether an equipment Uplink passes DHCP server replies and Router Advertisements across it.

        The Cross-connect's filter is rebuilt over its Uplinks, so an equipment
        Uplink with the flag off is filtered and one with it on is not. A Host machine that refuses the change leaves the flag
        as it was.

        Args:
            name: The Cross-connect's name.
            vni: The Uplink's VXLAN Network Identifier.
            value: True to pass DHCP and RA, False to filter them.

        Returns:
            ``name`` and the Uplink, as :meth:`list_cross_connects` describes it.

        Raises:
            LookupError: No Cross-connect is named ``name``, or it has no Uplink with this VNI.
            ValueError: The Uplink is a server Uplink, which carries every
                message, or the Host machine refused the filter change.
        """
        async with self._serial_lock():
            name = self._known(name)
            uplink = self._find_uplink(name, vni)
            vni = uplink.vni
            if not uplink.kind.equipment:
                raise ValueError(
                    "A server Uplink carries every message, so it has no DHCP and Router Advertisements flag to set"
                )
            self.uplinks[name][vni] = replace(uplink, pass_dhcp_ra=value)
            try:
                await self._sync_filter(name, self.members[name])
            except LinkError as exc:
                self.uplinks[name][vni] = uplink
                await best_effort(self._sync_filter(name, self.members[name]), f"bring the flows on {name} up to date")
                raise ValueError(f"Could not set the DHCP and Router Advertisements filter on {name}: {exc}") from exc
        return {"name": name, "uplink": self._uplink_view(name, vni)}

    async def set_hub(self, name: str, hub: bool) -> Dict[str, Any]:
        """Mark a Cross-connect as this server's hub, or clear the mark: its bridge takes hub priority, or the default.

        Mark one server's Cross-connect, the one the other servers have their
        Uplinks to; every other server's stays a spoke. A Host machine that refuses the
        priority leaves the mark as it was.

        Args:
            name: The Cross-connect's name.
            hub: True to mark it, False to clear the mark.

        Returns:
            ``name`` and ``hub``.

        Raises:
            LookupError: No Cross-connect is named ``name``.
            ValueError: RSTP is off on this server, or the Host machine refused the priority.
        """
        async with self._serial_lock():
            name = self._known(name)
            if not settings.crossconnect_rstp:
                raise ValueError("RSTP is off on this server, so no Cross-connect can be the hub")
            try:
                await asyncio.to_thread(self.host.set_hub_priority, name, hub)
            except LinkError as exc:
                raise ValueError(f"Could not set the RSTP priority of {name}: {exc}") from exc
            if hub:
                self._hubs.add(name)
            else:
                self._hubs.discard(name)
        return {"name": name, "hub": hub}

    async def shutdown(self) -> None:
        """Stop every keepalive and take every Uplink off the Host machine, as the server's shutdown does."""
        async with self._serial_lock():
            for name in list(self.uplinks):
                await self._remove_uplinks_even_if_refused(name)
            for vni in list(self.keepalives):
                self._stop_keepalive(vni)
            self._stop_sampler()
            self._stop_ring_probe()

    async def _undo_uplink(self, name: CrossConnectName, vni: Vni) -> None:
        """Undo a half-made Uplink, best effort: members back to the smallest MTU of the Uplinks that stay, and the Host machine's Uplink taken down.

        Args:
            name: The Cross-connect's name.
            vni: The Uplink's VXLAN Network Identifier.
        """
        await self._reset_member_mtus(name)  # the smallest MTU of the Uplinks that stay
        await best_effort(
            asyncio.to_thread(self.host.remove_uplink, name, vni), f"remove a half-made Uplink from {name}",
        )
        await self._sync_sender_filter()
        await self._resync_flows(name)

    async def _sync_hub_priority(self, name: CrossConnectName) -> None:
        """Give a Cross-connect's bridge hub priority when the Instructor marked it as the hub, and the default otherwise.

        The Uplinks it holds do not count: a spoke with a second server Uplink
        that closes a ring stays a spoke, so RSTP blocks the spoke-to-spoke link.
        With RSTP off nothing is set.

        Args:
            name: The Cross-connect's name.

        Raises:
            LinkError: If the Host machine refused the setting.
        """
        if not settings.crossconnect_rstp:
            return
        await asyncio.to_thread(self.host.set_hub_priority, name, name in self._hubs)

    async def _rstp_role(self, name: CrossConnectName) -> Optional[Dict[str, Any]]:
        """Describe what RSTP made of a Cross-connect with a server Uplink: the hub, a spoke, or no hub found.

        ``role`` is ``hub`` (marked here and root), ``other_hub`` (marked here,
        but another bridge is root: another server is marked too), ``spoke`` (not
        marked, and the root has hub priority; ``via`` is the VNI of the Uplink
        that leads to it, or None when no port reads as the root port) or
        ``no_hub`` (no bridge with hub priority is root, so MACs chose it).

        Args:
            name: The Cross-connect's name.

        Returns:
            ``role`` and ``via``, or None with RSTP off, no server Uplink, or a status it could not read.
        """
        servers = [vni for vni, held in sorted(self.uplinks.get(name, {}).items()) if not held.kind.equipment]
        if not settings.crossconnect_rstp or not servers:
            return None
        root = await asyncio.to_thread(self.host.rstp_root, name)
        if root is None:
            return None
        priority, own = root
        if name in self._hubs:
            return {"role": "hub" if own else "other_hub", "via": None}
        if own or priority > HUB_RSTP_PRIORITY:
            return {"role": "no_hub", "via": None}
        via = None
        for vni in servers:
            if await asyncio.to_thread(self.host.uplink_is_root_port, uplink_device(vni)):
                via = vni
                break
        return {"role": "spoke", "via": via}

    async def _resync_flows(self, name: CrossConnectName) -> None:
        """Rebuild a Cross-connect's DHCP and RA filter and ring probe flows over the Uplinks it holds now, logging a refusal rather than raising it.

        Args:
            name: The Cross-connect's name.
        """
        await best_effort(self._sync_dhcp_ra_filter(name), f"bring the DHCP and RA filter on {name} up to date")
        await best_effort(self.ring_guard.sync_flows(name), f"bring the ring probe flows on {name} up to date")

    async def _sync_sender_filter(self) -> None:
        """Rebuild the Host machine's sender filter over every Uplink this server holds, logging a refusal rather than raising it.

        Called after an Uplink's device has been taken down, so the filter
        drops the far end that has gone. The rebuild is over the Uplinks held
        now, never patched from the last one.
        """
        pairs = self._sender_pairs()
        await best_effort(asyncio.to_thread(self.host.sync_sender_filter, pairs), "bring the sender filter up to date")

    async def _sync_filter(self, name: CrossConnectName, members: Iterable[Member]) -> None:
        """Make a Cross-connect's flows on the Host machine match its Uplink and the members it will hold.

        The DHCP and RA filter is one per Cross-connect, rebuilt over the
        bridge's current ends and every Uplink's device, and blocks the
        equipment Uplinks with the flag off; with none blocked it is removed.
        Every Uplink gets its counting flows over the addresses of
        ``members``. A Cross-connect with no Uplink holds none.

        Args:
            name: The Cross-connect's name.
            members: The External Interfaces the Cross-connect holds once the change is made.

        Raises:
            LinkError: If the Host machine refused a flow or an end has no port yet.
        """
        await self._sync_dhcp_ra_filter(name)
        for vni in sorted(self.uplinks.get(name, {})):
            await self._sync_counters(name, vni, members)

    async def _sync_dhcp_ra_filter(self, name: CrossConnectName) -> None:
        """Rebuild a Cross-connect's DHCP and RA filter over its current ends and Uplinks.

        Args:
            name: The Cross-connect's name.

        Raises:
            LinkError: If the Host machine refused a flow or an end has no port yet.
        """
        uplinks = sorted(self.uplinks.get(name, {}).items())
        ends = await asyncio.to_thread(self.host.member_ports, name)
        devices = [uplink_device(vni) for vni, _ in uplinks]
        blocked = [uplink_device(vni) for vni, uplink in uplinks
                   if uplink.kind.equipment and not uplink.pass_dhcp_ra]
        await asyncio.to_thread(self.host.install_dhcp_ra_filter, name, [*ends, *devices], blocked)

    async def _counter_pairs(self, members: Iterable[Member]) -> Set[Tuple[Member, MemberAddress]]:
        """Return each member's addresses, paired with the member, as the counting flows must count them.

        A member whose Lab is not running has no address to count. An address
        is named without its prefix length, as the Host machine's flows match it.

        Args:
            members: The External Interfaces that are, or are about to be, on one Cross-connect.

        Returns:
            Each (member, address) pair of the members whose Labs are running.
        """
        pairs: Set[Tuple[Member, MemberAddress]] = set()
        for member in members:
            if self._labs.get(member.key) is None:
                continue
            entries = await self._run(member.key, lambda h: h.external_interfaces())
            for entry in entries:
                if entry["node"] != member.node or entry["interface"] != member.interface:
                    continue
                for address in entry["addresses"]:
                    pairs.add((member, MemberAddress(address)))
        return pairs

    async def _sync_counters(self, name: CrossConnectName, vni: Vni, members: Iterable[Member]) -> None:
        """Make a Cross-connect's counting flows count exactly the addresses of ``members``, on its Uplink's port.

        The flows are rebuilt only when the pairs change, since a rebuild starts
        their counts again from zero, and a rebuild is followed by a probe of the
        addresses. A rebuild keeps each pair's last growth, so a far-end duplicate
        seen within the window stays listed through it; a pair no longer counted
        is dropped with its last growth.

        Args:
            name: The Cross-connect's name, whose Uplink must exist.
            vni: The Uplink's VXLAN Network Identifier.
            members: The External Interfaces the Cross-connect holds.

        Raises:
            LinkError: If the Host machine refused a flow, or the Uplink's port has no number yet.
        """
        pairs = await self._counter_pairs(members)
        if await self.sampler.count(name, vni, pairs):
            await self._probe_counted_addresses(name, vni)

    async def _remove_uplinks_of(self, name: CrossConnectName) -> None:
        """Take every Uplink of a Cross-connect off the Host machine, stop their keepalives, and set its members back to the standard MTU.

        A Cross-connect with no Uplink is left alone.

        Args:
            name: The Cross-connect's name.

        Raises:
            LinkError: If an Uplink's device, rules or table could not be removed.
        """
        for vni in sorted(self.uplinks.get(name, {})):
            await self._remove_uplink_and_resync(name, vni)

    async def _remove_uplink_and_resync(self, name: CrossConnectName, vni: Vni) -> None:
        """Take one Uplink off the Host machine and stop its keepalive; its Cross-connect's members take the smallest MTU of the Uplinks left, or the standard MTU.

        The Uplink is forgotten only once the Host machine has let go of it.

        Args:
            name: The Cross-connect's name.
            vni: The Uplink's VXLAN Network Identifier.

        Raises:
            LinkError: If the Uplink's device, rules or table could not be removed.
        """
        await asyncio.to_thread(self.host.remove_uplink, name, vni)
        self._forget_uplink(name, vni)
        await self._sync_sender_filter()
        await self._resync_flows(name)
        await best_effort(self._sync_hub_priority(name), f"set the RSTP priority of {name}")
        await self._reset_member_mtus(name)  # rises to the smallest left, or the standard MTU

    def _forget_uplink(self, name: CrossConnectName, vni: Vni) -> None:
        """Forget an Uplink and everything each holder keeps for it, and stop the sampler and ring probe once none is left.

        The Uplink's keepalive, its disabled mark, the sampler's heard counts
        and the ring guard's marks go with it, and so does the Cross-connect's
        ring run when this was its last Uplink.

        Args:
            name: The Cross-connect's name.
            vni: The Uplink's VXLAN Network Identifier.
        """
        held = self.uplinks.get(name, {})
        held.pop(vni, None)
        if not held:
            self.uplinks.pop(name, None)
            self.ring_guard.forget(name)
        self._stop_keepalive(vni)
        self.disabled_uplinks.discard(vni)
        self.sampler.forget(vni)
        self.ring_guard.forget_uplink(vni)
        if not self.uplinks:  # the sampler and the ring probe run only while an Uplink exists
            self._stop_sampler()
            self._stop_ring_probe()

    async def _remove_uplinks_even_if_refused(self, name: CrossConnectName) -> None:
        """Take a Cross-connect's Uplink off, and forget it even when the Host machine would not let go, logging why.

        A device the Host machine kept is taken down by the next add or by cleanup, so
        a forgotten Uplink does not hold its Cross-connect's name.

        Args:
            name: The Cross-connect's name.
        """
        if not await best_effort(self._remove_uplinks_of(name), f"remove the Uplink from {name}"):
            for vni in list(self.uplinks.get(name, {})):
                self._forget_uplink(name, vni)

    def _start_keepalive(self, name: CrossConnectName, uplink: Uplink) -> None:
        """Start the keepalive task that sends to an Uplink's far end every interval, and probes its counted addresses on each tick.

        A server Uplink's tick sends the keepalive frame through its tunnel, which
        its far server counts and drops. An equipment Uplink's tick sends the
        one-byte datagram to the far end's port instead: a frame would be put on
        the device's network, and the datagram keeps the NAT's entry open alone.

        Args:
            name: The Cross-connect's name.
            uplink: The Uplink.
        """
        if not self.background_tasks:
            return
        far_end = uplink.far_end

        def send_to_far_end(_name: CrossConnectName, _vni: Vni) -> None:
            self.host.send_keepalive_datagram(far_end)

        send: Callable[[CrossConnectName, Vni], None] = send_to_far_end if uplink.kind.equipment else self.host.send_keepalive
        self.keepalives[uplink.vni] = asyncio.create_task(keepalive_loop(
            name, uplink.vni,
            send=send, interval=self.keepalive_interval,
            probe=lambda: self._probe_counted_addresses(name, uplink.vni),
        ))

    def _stop_keepalive(self, vni: Vni) -> None:
        """Cancel an Uplink's keepalive task, when it has one.

        Args:
            vni: The Uplink's VXLAN Network Identifier.
        """
        task = self.keepalives.pop(vni, None)
        if task is not None:
            task.cancel()

    def _start_sampler(self) -> None:
        """Start the sampler task, when it is not running: it samples every Uplink while at least one exists.

        A task left over from an event loop that has since ended is done, so it
        is replaced rather than taken for a running sampler.
        """
        if not self.background_tasks:
            return
        if self.sample_task is None or self.sample_task.done():
            self.sample_task = asyncio.create_task(self._sample_loop())

    def _stop_sampler(self) -> None:
        """Cancel the sampler task, when it is running."""
        if self.sample_task is not None:
            self.sample_task.cancel()
            self.sample_task = None

    async def _sample_loop(self) -> None:
        """Sample every Uplink's counters on the sampler's interval, until the task is cancelled."""
        while True:
            await asyncio.sleep(self.sampler.interval)
            await self.sampler.sample()

    def _start_ring_probe(self) -> None:
        """Start the ring guard's task, when it is not running: it runs while at least one Uplink exists."""
        if not self.background_tasks:
            return
        if self.ring_task is None or self.ring_task.done():
            self.ring_task = asyncio.create_task(self._ring_loop())

    def _stop_ring_probe(self) -> None:
        """Cancel the ring guard's task, when it is running."""
        if self.ring_task is not None:
            self.ring_task.cancel()
            self.ring_task = None

    async def _ring_loop(self) -> None:
        """Tick the ring guard on its probe interval, until the task is cancelled."""
        while True:
            await asyncio.sleep(self.ring_guard.probe_interval)
            try:
                await self.ring_guard.tick()
            except Exception as exc:  # the next tick still comes
                logger.warning(f"Could not probe for a ring: {exc}")

    async def _probe_counted_addresses(self, name: CrossConnectName, vni: Vni) -> None:
        """Send a probe out of an Uplink for each address its counting flows count, off the event loop.

        An Uplink that is gone, a disabled Uplink, or counting flows that
        count no address sends none.

        Args:
            name: The Cross-connect's name.
            vni: The Uplink's VXLAN Network Identifier.
        """
        if vni not in self.uplinks.get(name, {}) or vni in self.disabled_uplinks:
            return
        addresses = self.sampler.addresses(vni)
        if addresses:
            await asyncio.to_thread(self.host.send_address_probes, name, vni, addresses)

    async def set_uplink_enabled(self, name: str, vni: int, enabled: bool) -> Dict[str, Any]:
        """Disable or enable a Cross-connect's Uplink: its device goes down or up, and its keepalive stops or restarts.

        The Uplink keeps its far end, VNI, options, rules and table. While it is
        disabled, the far server's keepalives stop and that server reads its
        own Uplink DOWN. Repeating the call changes nothing.

        Args:
            name: The Cross-connect's name.
            vni: The Uplink's VXLAN Network Identifier.
            enabled: True to enable the Uplink (Enable), False to disable it (Disable).

        Returns:
            ``name`` and the Uplink, as :meth:`list_cross_connects` describes it.

        Raises:
            LookupError: No Cross-connect is named ``name``, or it has no Uplink with this VNI.
            ValueError: The Host machine would not change the Uplink's device.
        """
        async with self._serial_lock():
            name = self._known(name)
            uplink = self._find_uplink(name, vni)
            await self._set_uplink_state(name, uplink.vni, enabled)
        return {"name": name, "uplink": self._uplink_view(name, uplink.vni)}

    async def _publish_changed(self, names: Iterable[CrossConnectName], keys: Iterable[str] = ()) -> None:
        """Send the Topology of every running Lab whose External Interfaces' states may have changed.

        A change to a Cross-connect's members changes what every member sees of its far
        end, so each Lab on the named Cross-connects is sent again, as are the Labs in
        ``keys``, whose members have left them. Sending is best effort: a Lab that stops
        meanwhile is skipped, and a failed send does not fail the change behind it.

        Args:
            names: The Cross-connects whose members changed.
            keys: The keys of Labs that have left those Cross-connects.
        """
        if self._publish is None:
            return
        affected = set(keys)
        for name in names:
            affected.update(member.key for member in self.members.get(name, set()))
        for key in sorted(affected):
            if self._labs.get(key) is None:
                continue
            try:
                await self._publish(key)
            except Exception as exc:  # the change stands; the browsers catch up at their next refresh
                logger.warning(f"Could not send the Topology of {key} after a Cross-connect change: {exc}")

    async def _set_uplink_state(self, name: CrossConnectName, vni: Vni, enabled: bool) -> None:
        """Take an Uplink's device down or up, with the serial lock held, and tell the Labs on its Cross-connect.

        Enabling it also forgets that a ring was found through it. Either way the
        Cross-connect's run of suspect ring probe intervals starts again.

        Args:
            name: The Cross-connect's name.
            vni: The Uplink's VXLAN Network Identifier.
            enabled: True to bring the device up, False to take it down.

        Raises:
            LookupError: No Cross-connect is named ``name``, or it has no Uplink with this VNI.
            ValueError: The Host machine would not change the Uplink's device.
        """
        uplink = self._find_uplink(name, vni)
        try:
            await asyncio.to_thread(self.host.set_link_up, uplink_device(vni), enabled)
        except LinkError as exc:
            action = "enable" if enabled else "disable"
            raise ValueError(f"Could not {action} the Uplink on {name}: {exc}") from exc
        self.ring_guard.restart(name)  # the next good read is the baseline, never growth
        if enabled:
            self.disabled_uplinks.discard(vni)
            self.ring_guard.clear_found(vni)
            self.ring_guard.touch(vni)
            if vni not in self.keepalives:
                self._start_keepalive(name, uplink)
            await self._probe_counted_addresses(name, vni)
        else:
            self.disabled_uplinks.add(vni)
            self._stop_keepalive(vni)
            self.sampler.clear_seen(vni)  # with no far end to hear from, its duplicates clear at once
        await self._publish_changed([name])
