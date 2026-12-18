"""Cross-connects in the web tier: the Instructor's connections of External Interfaces, and their Uplinks.

A Cross-connect is a shared name on the Host machine that running Labs'
External Interfaces are connected to. This service owns the membership table, in
memory only, and reaches each Lab through the registry's run seam: the handle's
join, leave and MTU operations. It lists every Cross-connect with its members, its
Uplinks and the duplicates among them. The Uplinks themselves, and what watches
them, are the layer beneath (see :class:`UplinkLifecycle`).

This class and :class:`UplinkLifecycle` are one class split in two files for
size: the lifecycle is the Uplink half, and shares this class's state.
"""

from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

from mniplab.constants import STANDARD_MTU
from mniplab.crossconnect.values import CrossConnectName
from mniplab.errors import LinkError
from mniplab.logging import get_logger

from ..config import settings
from ..services import LabLifecycleService, RunningLab
from .duplicates import find_reviewed_duplicates, label_of, lab_name, refuse_duplicates
from .uplinks import UplinkLifecycle, best_effort
from .values import CrossConnectConflict, Member, PartialRemoval

logger = get_logger(__name__)


class CrossConnectService(UplinkLifecycle):
    """Creates, connects and disconnects External Interfaces to Cross-connects, gives them Uplinks, and lists them.

    Attributes:
        members: Each Cross-connect's name, with the External Interfaces on it; see :class:`UplinkLifecycle` for the rest.
    """

    def __init__(
        self,
        labs: LabLifecycleService,
        run: Callable[..., Awaitable[Any]],
        group_names: Callable[[], List[str]],
        publish: Optional[Callable[[str], Awaitable[Any]]] = None,
        **options: Any,
    ) -> None:
        """Start with no Cross-connect.

        Args:
            labs: The manager's table of running Labs.
            run: The registry's seam for one Lab handle operation, called as ``run(key, fn)``.
            group_names: Returns the name of every Group that can log in, running or not.
            publish: Sends one running Lab's Topology to its browsers, called once a
                change to its External Interfaces' states has been made; None sends nothing.
            **options: The host, whether background tasks run, and the intervals and clock;
                see :class:`UplinkLifecycle`.
        """
        super().__init__(labs, run, publish, **options)
        self._group_names = group_names
        # The External Interfaces whose carrier is cut.
        self._disabled_members: Set[Member] = set()

    def _running(self, key: str) -> RunningLab:
        """Return the running Lab under ``key``.

        Raises:
            LookupError: No Lab is running under ``key``.
        """
        lab = self._labs.get(key)
        if lab is None:
            raise LookupError(f"No Lab with key '{key}' is running")
        return lab

    @staticmethod
    def _check_members(members: List[Member], minimum: int = 0, too_few: str = "") -> None:
        """Refuse a member list that is too short for its caller, or lists an External Interface twice.

        Args:
            members: The External Interfaces a call names.
            minimum: The fewest the call accepts; 0 accepts any number.
            too_few: The refusal's message when there are fewer than ``minimum``.

        Raises:
            ValueError: Fewer than ``minimum`` members, or a member repeated.
        """
        if len(members) < minimum:
            raise ValueError(too_few)
        if len(set(members)) < len(members):
            raise ValueError("An External Interface is listed more than once")

    def _resolve_name(self, name: Optional[str]) -> CrossConnectName:
        """Return the Cross-connect name a call acts on: a free one when none is given, else the name validated.

        Args:
            name: The Cross-connect's name, or None to suggest a free one.

        Returns:
            A name the Cross-connect grammar accepts.

        Raises:
            ValueError: The name is outside the Cross-connect grammar.
        """
        return self.suggest_name() if name is None else CrossConnectName(name)

    async def preview_members(
        self, name: Optional[str], members: List[Member], create: bool = False,
        replace: bool = False,
    ) -> Dict[str, Any]:
        """Preview a create, an add, or a set of members: the would-be members, and their duplicates.

        Nothing changes. The would-be members are the current members of the
        named Cross-connect, if it exists, plus ``members``. A name already in
        use previews an add to that Cross-connect, unless ``create`` is set: a
        create then refuses the name. With ``replace`` the would-be members are
        exactly ``members``, as a set of members would leave them.

        Args:
            name: The Cross-connect's name, or None to suggest a free one.
            members: The External Interfaces that would connect: every member of a
                new Cross-connect, the ones added to an existing one, or with
                ``replace`` the whole intended list.
            create: Whether the preview is of a create, which a name in use refuses.
            replace: Whether ``members`` is the whole intended member list.

        Returns:
            ``name``, ``members`` (each with ``connecting``) and ``duplicates``.

        Raises:
            CrossConnectConflict: ``create`` is set and the name is already in use.
            LookupError: A member's Lab is not running, or ``replace`` names a
                Cross-connect that is not in use.
            ValueError: No member is listed, unless ``replace``; a member is
                repeated; the name is outside the grammar; or a Lab has no
                External Interface by a member's name.
        """
        self._check_members(members, 0 if replace else 1,
                            "A Cross-connect needs at least one External Interface")
        name = self._resolve_name(name)
        if create and name in self.members:
            raise CrossConnectConflict(f"{name} already exists; add to it instead", field="name")
        if replace and name not in self.members:
            raise LookupError(f"No Cross-connect named {name}")
        return await self._preview(name, set(members), replace=replace)

    async def _preview(self, name: CrossConnectName, connecting: Set[Member], replace: bool = False) -> Dict[str, Any]:
        """Describe the would-be members of a Cross-connect.

        Args:
            name: The Cross-connect's name.
            connecting: The External Interfaces added to it, or with ``replace``
                the whole intended member list.
            replace: Whether the would-be members are exactly ``connecting``, so the
                current members not listed are left out.

        Returns:
            ``name``, ``members`` (each with ``connecting``) and ``duplicates``.
        """
        held = self.members.get(name, set())
        current = set() if replace else held
        rows: Dict[Member, Dict[str, Any]] = {}
        for member in sorted(current | connecting):
            # A member whose Lab is stopping has already left the table; its drop
            # from this Cross-connect follows, so it is left out of the preview.
            if member not in connecting and self._labs.get(member.key) is None:
                continue
            if replace:
                new = member not in held
            else:
                new = member in connecting
            rows[member] = await self._preview_member(member, new)
        return {
            "name": name,
            "members": list(rows.values()),
            "duplicates": find_reviewed_duplicates(rows, self._disabled_members, label_of),
        }

    @staticmethod
    def _member_identity(lab: RunningLab, member: Member) -> Dict[str, Any]:
        """Name one member by its Group, Lab Example, Lab key, Node and Interface."""
        return {
            "group": lab.group,
            "example": lab.example,
            "key": member.key,
            "node": member.node,
            "interface": member.interface,
        }

    async def _preview_member(self, member: Member, connecting: bool) -> Dict[str, Any]:
        """Describe one External Interface with its addresses and its Lab's Autonomous Systems.

        Raises:
            LookupError: The member's Lab is not running.
            ValueError: The Lab has no External Interface by that name.
        """
        lab = self._running(member.key)
        entries = await self._run(member.key, lambda h: h.external_interfaces())
        entry = next(
            (e for e in entries if e["node"] == member.node and e["interface"] == member.interface),
            None,
        )
        if entry is None:
            raise ValueError(f"No External Interface {member.interface} on {member.node}")
        return {
            **self._member_identity(lab, member),
            "name": lab_name(lab),
            "addresses": entry["addresses"],
            "asns": entry["asns"],
            "connecting": connecting,
        }

    def suggest_name(self) -> CrossConnectName:
        """Suggest the first ``class<n>`` name that no Cross-connect holds.

        Returns:
            A name the Cross-connect grammar accepts, and no Cross-connect is using.
        """
        number = 1
        while f"class{number}" in self.members:
            number += 1
        return CrossConnectName(f"class{number}")

    async def create(
        self,
        name: Optional[str],
        members: List[Member],
        confirm: bool = False,
        seen_duplicates: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Create a Cross-connect over several External Interfaces, connecting them all or none.

        Every check runs before the first join, so a refused create changes
        nothing. If a join fails, the members this create has joined are taken
        off again, and the refusal names the member that failed.

        Args:
            name: The new Cross-connect's name, or None to suggest a free one.
            members: The External Interfaces to join, at least one.
            confirm: Whether the Instructor has confirmed the duplicates.
            seen_duplicates: The duplicates the page's preview showed, or None when
                it showed none or sent none.

        Returns:
            ``name`` and ``members``, each as :meth:`list_cross_connects` describes it.

        Raises:
            LookupError: A member's Lab is not running.
            ValueError: No member, a member repeated, a name outside the
                grammar, a Lab with no External Interface by a member's name,
                or a join that failed.
            CrossConnectConflict: The name is taken, a member is on another
                Cross-connect, or the duplicates are unconfirmed or have changed
                since the preview.
        """
        async with self._serial_lock():
            self._check_members(members, 1, "A Cross-connect needs at least one External Interface")
            name = self._resolve_name(name)
            if name in self.members:
                raise CrossConnectConflict(f"{name} already exists; add to it instead", field="name")
            await self._join_all(
                name, members, confirm, seen_duplicates,
                f"Creating {name} would make a duplicate with the Labs it connects; confirm the duplicates to "
                "create it anyway",
            )
            self.members[name] = set(members)
            await self._publish_changed([name])
            return self._cross_connect_summary(name)

    async def add(
        self,
        name: str,
        members: List[Member],
        confirm: bool = False,
        seen_duplicates: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Add External Interfaces to a Cross-connect, connecting them all or none.

        Checks and joins run as :meth:`create` runs them. A member already on
        this Cross-connect is refused as a repeat; one on another Cross-connect
        is refused by name.

        Args:
            name: The Cross-connect's name.
            members: The External Interfaces to add, at least one.
            confirm: Whether the Instructor has confirmed the duplicates.
            seen_duplicates: The duplicates the page's preview showed, or None when
                it showed none or sent none.

        Returns:
            ``name`` and ``members``, each as :meth:`list_cross_connects` describes it.

        Raises:
            LookupError: No Cross-connect is named ``name``, or a member's Lab is not running.
            ValueError: No members, a member repeated or already on this
                Cross-connect, a Lab with no External Interface by a member's
                name, or a join that failed.
            CrossConnectConflict: A member is on another Cross-connect, or the
                duplicates are unconfirmed or have changed since the preview.
        """
        async with self._serial_lock():
            self._check_members(members, 1, "An add needs at least one External Interface")
            name = self._known(name)
            for member in members:
                if member in self.members[name]:
                    raise ValueError(f"{member.interface} on {member.node} is already connected to {name}")
            await self._join_all(
                name, members, confirm, seen_duplicates,
                f"Adding to {name} would make a duplicate with the Labs it connects; confirm the duplicates to "
                "add anyway",
            )
            self.members[name] |= set(members)
            await self._publish_changed([name])
            return self._cross_connect_summary(name)

    async def set_members(
        self,
        name: str,
        members: List[Member],
        confirm: bool = False,
        seen_duplicates: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Set a Cross-connect to hold exactly ``members``: connect the newly listed, disconnect the rest.

        Every check runs before the first change, and the duplicates are
        checked over the members the Cross-connect will hold. The joins come
        before the take-offs, so a Cross-connect that keeps any member never
        empties and keeps its Uplink. A join that fails undoes this call's
        joins; a take-off that fails undoes the whole call, and the refusal
        names the member. An empty list disconnects every Lab, as :meth:`remove`
        does, and the Cross-connect goes.

        Args:
            name: The Cross-connect's name, which must exist.
            members: Every External Interface the Cross-connect should hold.
            confirm: Whether the Instructor has confirmed the duplicates.
            seen_duplicates: The duplicates the page's preview showed, or None when
                it showed none or sent none.

        Returns:
            ``name`` and ``members``, each as :meth:`list_cross_connects` describes it.

        Raises:
            LookupError: No Cross-connect is named ``name``, or a listed
                member's Lab is not running.
            ValueError: A member is repeated, a Lab has no External Interface by
                a member's name, a join or a take-off failed, or, for an empty
                list, a member would not come off.
            CrossConnectConflict: A member is on another Cross-connect, or the
                duplicates are unconfirmed or have changed since the preview.
        """
        if not members:  # every Lab off, as remove takes them: the Cross-connect goes
            await self.remove(name)
            return {"name": name, "members": []}
        async with self._serial_lock():
            name = self._known(name)
            self._check_members(members)
            held = self.members[name]
            listed = set(members)
            connecting = [member for member in members if member not in held]
            leaving = sorted(held - listed)
            for member in connecting:
                current = self._name_of(member)
                if current is not None:
                    raise CrossConnectConflict(
                        f"{member.interface} on {member.node} is already connected to Cross-connect "
                        f"{current}; disconnect it from {current} first"
                    )
            preview = await self._preview(name, listed, replace=True)
            refuse_duplicates(
                preview,
                f"Saving the members of {name} would make a duplicate with the Labs it would hold; "
                "confirm the duplicates to save anyway",
                confirm, seen_duplicates,
            )
            await self._join_each(name, connecting)
            await self._disconnect_each(name, connecting, leaving)
            self.members[name] = listed
            await self._publish_changed([name], [member.key for member in leaving])
            return self._cross_connect_summary(name)

    async def _join_all(
        self,
        name: CrossConnectName,
        members: List[Member],
        confirm: bool,
        seen_duplicates: Optional[List[Dict[str, Any]]],
        unconfirmed: str,
    ) -> None:
        """Check every member, then join each to ``name``, undoing the joins if one fails.

        Every check runs before the first join, so a refused call changes
        nothing. If a join fails, the members joined by this call are taken off
        again, and the refusal names the member that failed. The caller holds
        the lock and records the membership once this returns.

        Args:
            name: The Cross-connect the members join.
            members: The External Interfaces to join.
            confirm: Whether the Instructor has confirmed the duplicates.
            seen_duplicates: The duplicates the page's preview showed, or None when
                it showed none or sent none.
            unconfirmed: The refusal's message when the duplicates are not confirmed.

        Raises:
            LookupError: A member's Lab is not running.
            ValueError: A Lab has no External Interface by a member's name, or a join failed.
            CrossConnectConflict: A member is on another Cross-connect, or the
                duplicates are unconfirmed or have changed since the preview.
        """
        preview = await self._preview(name, set(members))
        for member in members:
            current = self._name_of(member)
            if current is not None:
                raise CrossConnectConflict(
                    f"{member.interface} on {member.node} is already connected to Cross-connect "
                    f"{current}; disconnect it from {current} first"
                )
        refuse_duplicates(preview, unconfirmed, confirm, seen_duplicates)
        await self._join_each(name, members)

    async def _join_each(self, name: CrossConnectName, members: List[Member]) -> None:
        """Join each External Interface to ``name`` in turn, undoing this call's joins if one fails.

        The caller holds the lock and has run every check, so a join that
        fails is the only refusal here. The caller records the membership.

        Args:
            name: The Cross-connect the members join.
            members: The External Interfaces to join, in order.

        Raises:
            LookupError: A member's Lab is not running.
            ValueError: A join failed, naming the member; the joins this call
                made before it are taken off.
        """
        labs = [self._running(member.key) for member in members]
        connected: List[Member] = []
        for lab, member in zip(labs, members):
            try:
                await self._run(
                    member.key,
                    lambda h, m=member: h.join_cross_connect(m.node, m.interface, name, settings.crossconnect_rstp),
                )
                connected.append(member)
                await self._clamp(name, member)
                await self._sync_filter(name, self.members.get(name, set()) | set(connected))
            except Exception as exc:  # any failure of one join undoes the rest
                await self._undo(name, connected)
                raise ValueError(
                    f"Could not connect {lab_name(lab)}/{member.node}/{member.interface}: {exc}; "
                    "nothing was connected"
                ) from exc

    async def _disconnect_each(self, name: CrossConnectName, connected: List[Member], leaving: List[Member]) -> None:
        """Disconnect each External Interface from ``name`` in turn, and undo the whole call if one will not come off.

        A member whose Lab has gone is dropped without a call, as :meth:`remove`
        drops it. When a disconnect fails, the members this call connected come
        off again and the members already disconnected are connected back, so
        the Cross-connect is as it was before the call.

        Args:
            name: The Cross-connect's name.
            connected: The members this call has connected.
            leaving: The members to disconnect, in order.

        Raises:
            ValueError: A member would not come off; the refusal names it and
                nothing is changed.
        """
        taken: List[Member] = []
        was_disabled = {member for member in leaving if member in self._disabled_members}
        for member in leaving:
            lab = self._labs.get(member.key)
            if lab is None:  # its Lab has gone, so there is nothing to take off
                continue
            try:
                await self._leave_member(member)
            except Exception as exc:  # the refusal names the member; the call is undone
                await self._undo(name, connected)
                await self._restore(name, taken, was_disabled)
                raise ValueError(
                    f"Could not disconnect {lab_name(lab)}/{member.node}/{member.interface} from {name}: "
                    f"{exc}; nothing was changed"
                ) from exc
            taken.append(member)
            if name in self.uplinks:  # off the tunnel's segment, so the standard MTU again
                await best_effort(  # the leave stands; the Interface keeps its MTU
                    self._set_mtu(member, STANDARD_MTU),
                    f"restore the MTU of {member.node}/{member.interface}", Exception,
                )
        if taken:
            await best_effort(
                self._sync_filter(name, (self.members.get(name, set()) - set(taken)) | set(connected)),
                f"bring the flows on {name} up to date",
            )

    async def _restore(self, name: CrossConnectName, taken: List[Member], was_disabled: Set[Member]) -> None:
        """Join back the members a failed call had taken off, best effort, logging any that will not return.

        A member that was Disabled before the call is cut off again, as it was.

        Args:
            name: The Cross-connect's name.
            taken: The members the call took off before the failure.
            was_disabled: The members that were Disabled before the call.
        """
        if not taken:
            return
        try:
            await self._join_each(name, taken)
        except Exception as exc:  # the refusal that ends the call is the error to report
            logger.warning(f"Could not reconnect the members disconnected from {name}: {exc}")
            return
        for member in taken:
            if member not in was_disabled:
                continue
            await best_effort(
                self._set_carrier(member, False),
                f"cut the carrier of {member.node}/{member.interface} again", Exception,
            )

    async def _leave_member(self, member: Member) -> None:
        """Take one External Interface off its Cross-connect through its Lab.

        Args:
            member: The External Interface; its Lab must be running.

        Raises:
            Exception: Whatever the Lab's handle raises when the Interface will not come off.
        """
        await self._run(
            member.key,
            lambda h: h.leave_cross_connect(member.node, member.interface),
        )
        self._disabled_members.discard(member)

    async def _undo(self, name: CrossConnectName, joined: List[Member]) -> None:
        """Take off the members a failed create, add or join had joined, best effort, and bring the filter back in line.

        A member that will not come off is logged, not raised, so the refusal
        that ends the call is the error the Instructor sees. A member that does
        come off from an Uplink's Cross-connect goes back to the standard MTU,
        as a leave does.

        Args:
            name: The Cross-connect the members had joined.
            joined: The members the failed call joined before the failure.
        """
        for member in joined:
            try:
                await self._leave_member(member)
            except Exception as exc:  # the refusal that ends the call is the error to report
                logger.warning(
                    f"Could not disconnect {member.node}/{member.interface} after a "
                    f"failed create or add: {exc}"
                )
                continue
            if name in self.uplinks:  # off the tunnel's segment, so the standard MTU again
                await best_effort(  # the leave stands; the Interface keeps its MTU
                    self._set_mtu(member, STANDARD_MTU),
                    f"restore the MTU of {member.node}/{member.interface}", Exception,
                )
        if joined:
            await best_effort(
                self._sync_filter(name, self.members.get(name, set())), f"bring the flows on {name} up to date",
            )

    async def leave(
        self, key: str, node: str, interface: str, *, cross_connect: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Take an External Interface off its Cross-connect, and drop the name when it empties.

        Args:
            key: The Lab the External Interface belongs to.
            node: The Node it is on.
            interface: Its name.
            cross_connect: The Cross-connect it must be on, as the page drew it. None takes
                it off whichever Cross-connect it is on.

        Returns:
            The External Interface, off every Cross-connect.

        Raises:
            LookupError: No Lab is running under ``key``, or the External Interface is on
                another Cross-connect than ``cross_connect``.
        """
        async with self._serial_lock():
            self._running(key)
            member = Member(key, node, interface)
            previous = self._name_of(member)
            if cross_connect is not None and previous not in (None, cross_connect):
                raise LookupError(f"{interface} is on {previous}, not {cross_connect}")
            await self._leave_member(member)
            if previous in self.uplinks:  # off the tunnel's segment, so the standard MTU again
                await best_effort(  # the leave stands; the Interface keeps its MTU
                    self._set_mtu(member, STANDARD_MTU),
                    f"restore the MTU of {member.node}/{member.interface}", Exception,
                )
            for name in list(self.members):
                self.members[name].discard(member)
                if not self.members[name]:
                    del self.members[name]
                    self._hubs.discard(name)
                    await self._remove_uplinks_even_if_refused(name)
            if previous is not None:
                await best_effort(
                    self._sync_filter(previous, self.members.get(previous, set())),
                    f"bring the flows on {previous} up to date",
                )
                await self._publish_changed([previous], [key])
        return {"key": key, "node": node, "interface": interface, "connected": False}

    async def remove(self, name: str) -> Dict[str, Any]:
        """Take every member off a Cross-connect, and the Cross-connect with them.

        A member whose Lab has stopped is dropped without a call. A member that
        will not come off stays on the Cross-connect, and the others still come
        off; the refusal then names the members that stayed.

        Args:
            name: The Cross-connect's name.

        Returns:
            ``name``, and ``labs_disconnected``: how many distinct Labs had a
            member come off through their Lab. A Lab with two members on the
            Cross-connect counts once.

        Raises:
            LookupError: No Cross-connect is named ``name``.
            PartialRemoval: Some members would not come off; the refusal names
                them and the Labs that did come off.
        """
        async with self._serial_lock():
            name = self._known(name)
            if name in self.uplinks:  # first, so a refusal leaves every member as it was
                try:
                    await self._remove_uplinks_of(name)
                except LinkError as exc:
                    raise ValueError(
                        f"Could not remove the Uplink from {name}: {exc}; nothing was removed"
                    ) from exc
            labs_off: Set[str] = set()
            stuck: List[str] = []
            for member in sorted(self.members[name]):
                lab = self._labs.get(member.key)
                if lab is None:  # its Lab has gone, so there is nothing to take off
                    self.members[name].discard(member)
                    self._disabled_members.discard(member)
                    continue
                try:
                    await self._leave_member(member)
                except Exception as exc:  # keep going: the other members still come off
                    logger.warning(
                        f"Could not disconnect {member.node}/{member.interface} from {name}: {exc}"
                    )
                    stuck.append(f"{lab_name(lab)}/{member.node}/{member.interface}")
                    continue
                self.members[name].discard(member)
                labs_off.add(member.key)
            if not self.members[name]:
                del self.members[name]
                self._hubs.discard(name)
            await self._publish_changed([], labs_off)
            labs = len(labs_off)
            if stuck:
                raise PartialRemoval(
                    f"Disconnected {labs} {'Lab' if labs == 1 else 'Labs'} from {name}; "
                    f"{', '.join(stuck)} would not disconnect",
                    labs,
                )
            return {"name": name, "labs_disconnected": labs}

    async def drop_lab(self, key: str) -> None:
        """Forget every member of a Lab that has stopped or exited, and the Cross-connects it empties.

        The Lab's own process has already removed its ends and any empty
        bridge, so no handle is called here.

        Args:
            key: The Lab's key.
        """
        async with self._serial_lock():
            self._disabled_members = {m for m in self._disabled_members if m.key != key}
            changed: List[CrossConnectName] = []
            for name in list(self.members):
                held = self.members[name]
                self.members[name] = {m for m in held if m.key != key}
                if not self.members[name]:
                    del self.members[name]
                    self._hubs.discard(name)
                    await self._remove_uplinks_even_if_refused(name)
                elif len(self.members[name]) != len(held):
                    await best_effort(
                        self._sync_filter(name, self.members[name]), f"bring the flows on {name} up to date",
                    )
                    changed.append(name)
            await self._publish_changed(changed)

    async def list_cross_connects(self) -> Dict[str, Any]:
        """Describe every Group and Cross-connect, and the Labs that can connect to one.

        Returns:
            ``cross_connects``: each name, sorted, with its members' Group, Lab
            Example, key, Node, Interface, ``disabled`` and ``far_end`` (``up``
            or ``down``), its ``member_mtu`` (the smallest MTU among its Uplinks, or
            None with none), and its ``uplinks`` (a list, sorted by VNI, empty when it has
            none): each one's kind, far end, VNI,
            port, MTU, ``far_end_state`` (``up``, ``down``, or ``no_frames_yet``
            for equipment), ``last_heard_seconds`` (or None), ``disabled``,
            ``far_end_window_seconds`` (how long a server Uplink's far end may stay
            silent before it reads DOWN), the DHCP and RA flag, and for equipment
            the config snippets. Its ``duplicates`` are the duplicates among its
            members, each with ``source`` ``groups`` (see :meth:`_group_duplicates`),
            and the addresses seen over the Uplink that a member holds, each with
            ``source`` ``far_end`` (see :meth:`_far_end_duplicates`).
            ``groups``: every Group that can log in, and every running Lab's
            Group, sorted by name, each with its Lab Example, ``status``
            (``running`` or ``stopped``), key and External Interfaces, which are
            empty when no Lab runs. Each External Interface carries its Lab's
            Autonomous Systems as ``asns``. ``uplink_address``: this server's Uplink
            address, or None.
        """
        async with self._serial_lock():
            for name in sorted(self.members):
                for vni in sorted(self.uplinks.get(name, {})):
                    try:  # the counting flows follow the addresses the Labs hold now
                        await self._sync_counters(name, vni, self.members[name])
                    except LinkError as exc:
                        logger.warning(f"Could not bring the counting flows on {name} up to date: {exc}")
        entries_by_key: Dict[str, List[Dict[str, Any]]] = {}
        lab_of_group: Dict[str, RunningLab] = {}
        for lab in self._labs.labs():
            entries = await self._run(lab.key, lambda h: h.external_interfaces())
            entries_by_key[lab.key] = entries
            if lab.group is not None:
                lab_of_group.setdefault(lab.group, lab)
        roles = {name: await self._rstp_role(name) for name in sorted(self.members)}
        # Built without a wait, so none is removed from the table halfway through.
        cross_connects = [
            {**self._cross_connect_summary(name),
             "rstp": settings.crossconnect_rstp,
             "hub": name in self._hubs,
             "rstp_role": roles.get(name),
             "uplinks": [self._uplink_view(name, vni) for vni in sorted(self.uplinks.get(name, {}))],
             "member_mtu": self._members_mtu(name) if self.uplinks.get(name) else None,
             "duplicates": self._group_duplicates(name, entries_by_key) + self._far_end_duplicates(name)}
            for name in sorted(self.members)
        ]
        groups: List[Dict[str, Any]] = []
        for group in sorted(set(self._group_names()) | set(lab_of_group)):
            group_lab = lab_of_group.get(group)
            if group_lab is None:
                groups.append({"group": group, "example": None, "status": "stopped",
                               "key": None, "external_interfaces": []})
            else:
                groups.append({
                    "group": group,
                    "example": group_lab.example,
                    "status": "running",
                    "key": group_lab.key,
                    "external_interfaces": [
                        self._listed_interface(group_lab.key, e)
                        for e in entries_by_key[group_lab.key]
                    ],
                })
        return {
            "cross_connects": cross_connects,
            "groups": groups,
            "uplink_address": settings.uplink_address,
        }

    def _cross_connect_summary(self, name: CrossConnectName) -> Dict[str, Any]:
        """Describe one Cross-connect by its name and its members, each by its Lab and Interface."""
        rows = [self._listed_member(member) for member in sorted(self.members[name])]
        return {"name": name, "members": [r for r in rows if r is not None]}

    def _listed_interface(self, key: str, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Describe one External Interface of a running Lab, with the Cross-connect it is on."""
        member = Member(key, entry["node"], entry["interface"])
        return {
            "node": entry["node"],
            "interface": entry["interface"],
            "addresses": entry["addresses"],
            "asns": entry["asns"],
            "connected": entry["joined"],
            "cross_connect": self._name_of(member),
        }

    def _listed_member(self, member: Member) -> Optional[Dict[str, Any]]:
        """Describe one member by its Lab, whether its carrier is cut, and its far end; None when that Lab is no longer running."""
        lab = self._labs.get(member.key)
        if lab is None:
            return None
        return {
            **self._member_identity(lab, member),
            "disabled": member in self._disabled_members,
            "far_end": self._member_far_end(member),
        }

    def _member_far_end(self, member: Member) -> str:
        """Say whether a member's far end is up.

        It is up when another member of its Cross-connect belongs to a running
        Lab and is not disabled, or when any of the Cross-connect's Uplinks is not
        disabled and its far end is up.

        Args:
            member: The External Interface; its own carrier does not count.

        Returns:
            ``up``, or ``down`` when nothing there is known to be alive.
        """
        name = self._name_of(member)
        if name is None:
            return "down"
        for other in self.members[name]:
            if other != member and other not in self._disabled_members and self._labs.get(other.key) is not None:
                return "up"
        for vni, uplink in self.uplinks.get(name, {}).items():
            if vni not in self.disabled_uplinks and self.sampler.far_end(vni, uplink)[0] == "up":
                return "up"
        return "down"

    def _group_duplicates(
        self, name: CrossConnectName, entries_by_key: Dict[str, List[Dict[str, Any]]],
    ) -> List[Dict[str, Any]]:
        """Describe the duplicates among a Cross-connect's members, by the Labs that hold them.

        The rule is the dialog's own, :func:`~mniplab.webserver.cross_connect.duplicates.find_duplicates`: an address on two
        members, or an Autonomous System on two Labs. Each names the Labs that
        hold it, by Group, each once, and its ``source`` is ``groups``. A
        disabled member is cut off from the others, so it clashes with none
        and is left out, as it is from the far-end duplicates.

        Args:
            name: The Cross-connect's name.
            entries_by_key: Each running Lab's External Interfaces, by its key.

        Returns:
            One duplicate per address, then per Autonomous System, each with
            ``kind``, ``value``, ``members`` (the Groups, sorted) and ``source``.
        """
        rows: Dict[Member, Dict[str, Any]] = {}
        for member in sorted(self.members.get(name, set())):
            lab = self._labs.get(member.key)
            entry = next(
                (e for e in entries_by_key.get(member.key, [])
                 if e["node"] == member.node and e["interface"] == member.interface),
                None,
            )
            if lab is None or entry is None:
                continue
            rows[member] = {"name": lab_name(lab), "key": member.key,
                            "addresses": entry["addresses"], "asns": entry["asns"]}
        found = find_reviewed_duplicates(rows, self._disabled_members, lambda row: row["name"])
        return [{**duplicate, "members": sorted(set(duplicate["members"])), "source": "groups"}
                for duplicate in found]

    def _far_end_duplicates(self, name: CrossConnectName) -> List[Dict[str, Any]]:
        """Describe the addresses a far end has been seen using that a member of a Cross-connect holds.

        Each names the Lab that holds the address (its Group, or its Lab Example's
        name when no Group owns it), and the far end it was seen over. It never
        names a Group or Lab on the far side: this server does not know them. An
        address is listed while its counting flows' count grew within
        three keepalive intervals, the window the far end's
        state uses, and it clears at once when its member leaves or is disabled,
        its address leaves its Lab, or the Uplink is disabled, removed or blocked by RSTP. A
        disabled member is cut off from the far end, so its address clashes with
        nothing there.

        Args:
            name: The Cross-connect's name.

        Returns:
            One duplicate per listed member and address, in Uplink, Lab, Node and
            Interface order, each with ``kind`` ``address``, ``value``, ``members``
            (its Lab's name), ``source`` ``far_end``, ``far_end`` and ``vni``
            (its Uplink's).
        """
        found: List[Dict[str, Any]] = []
        for vni, uplink in sorted(self.uplinks.get(name, {}).items()):
            if self.ring_guard.rstp_blocked(vni):
                continue
            for member, address in self.sampler.seen(vni):
                lab = self._labs.get(member.key)
                if lab is None or member not in self.members.get(name, set()) or member in self._disabled_members:
                    continue
                found.append({"kind": "address", "value": address, "members": [lab_name(lab)],
                              "source": "far_end", "far_end": uplink.far_end.address, "vni": vni})
        return found

    async def set_member_enabled(self, key: str, node: str, interface: str, enabled: bool) -> Dict[str, Any]:
        """Disable or enable one External Interface, keeping it on its Cross-connect.

        The Lab's host-side end is brought down or up, so its Node sees no
        carrier while it is disabled, as a pulled cable shows. Repeating the call
        changes nothing.

        Args:
            key: The Lab the External Interface belongs to.
            node: The Node it is on.
            interface: Its name.
            enabled: True to restore the carrier (Enable), False to cut it (Disable).

        Returns:
            ``key``, ``node``, ``interface``, and ``disabled``: whether the carrier is cut now.

        Raises:
            LookupError: No Lab is running under ``key``, or the External Interface is on no Cross-connect.
            ValueError: The Lab or the Host machine refused the change.
        """
        async with self._serial_lock():
            self._running(key)
            member = Member(key, node, interface)
            name = self._name_of(member)
            if name is None:
                raise LookupError(f"{interface} on {node} is not on a Cross-connect")
            await self._set_carrier(member, enabled)
            await self._publish_changed([name])
        return {"key": key, "node": node, "interface": interface, "disabled": not enabled}

    async def _set_carrier(self, member: Member, enabled: bool) -> None:
        """Cut or restore one External Interface's carrier through its Lab, and record the mark.

        The mark is recorded only once the Lab has done it.

        Args:
            member: The External Interface; its Lab must be running.
            enabled: True to restore the carrier, False to cut it.

        Raises:
            Exception: Whatever the Lab's handle raises when the carrier will not change.
        """
        await self._run(member.key, lambda h: h.set_external_carrier(member.node, member.interface, enabled))
        if enabled:
            self._disabled_members.discard(member)
        else:
            self._disabled_members.add(member)

    async def annotate_externals(self, key: str, entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Give a Lab's External Interface entries their connection state, the same for every viewer.

        Each entry gains ``state``: ``no_carrier`` when its External Interface is on no
        Cross-connect, ``disabled`` when its carrier is cut, else ``link_up``. With
        ``link_up`` it gains ``far_end``, ``up`` or ``down``. With ``link_up`` or
        ``disabled`` it also gains ``cross_connect``, the name it is on, and
        ``far_end_window_seconds``, how long a far end may stay silent before it reads
        ``down``. No Group, Lab or count is ever named.

        Args:
            key: The Lab's key.
            entries: The Lab's External Interfaces, each with ``node``, ``interface``
                and ``addresses``.

        Returns:
            The entries, in the same order, with those fields added.
        """
        if not entries:
            return []
        window = round(self.sampler.window)
        annotated = []
        for entry in entries:
            member = Member(key, entry["node"], entry["interface"])
            name = self._name_of(member)
            if name is None:
                view = {**entry, "state": "no_carrier"}
            elif member in self._disabled_members:
                view = {**entry, "state": "disabled", "cross_connect": name,
                        "far_end_window_seconds": window}
            else:
                view = {**entry, "state": "link_up", "far_end": self._member_far_end(member),
                        "cross_connect": name, "far_end_window_seconds": window}
            annotated.append(view)
        return annotated
