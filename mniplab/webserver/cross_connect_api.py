"""The /admin/cross-connects routes: Instructor-only, Multi-Lab Mode only, one refusal policy.

Every route answers a refused Cross-connect operation the same way, so no route
repeats the mapping: 404 for a Lab not running, 400 for a name or Interface
refused, 409 for a conflict, and 400 for members that would not come off.
"""

from typing import Any, Callable, Coroutine, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from mniplab.constants import VXLAN_PORT
from mniplab.crossconnect.values import InvalidCrossConnectName

from .auth import require_role
from .config import settings
from .cross_connect import CrossConnectConflict, Member, PartialRemoval
from .session import registry


class CrossConnectMemberRequest(BaseModel):
    """One External Interface: the Lab it belongs to, its Node and its name."""

    key: str
    node: str
    interface: str


class CrossConnectPreviewRequest(BaseModel):
    """The Cross-connect's name and the External Interfaces that would connect to it.

    Attributes:
        name: The Cross-connect's name, or None to suggest a free one.
        members: The External Interfaces that would connect.
        create: Whether the preview is of a create, which refuses a name in use.
        replace: Whether ``members`` is the Cross-connect's whole intended
            member list, not an addition to its current members.
    """

    name: Optional[str] = None
    members: List[CrossConnectMemberRequest]
    create: bool = False
    replace: bool = False


class CrossConnectCreateRequest(CrossConnectPreviewRequest):
    """A Cross-connect to create, with the Instructor's confirmation of any duplicates.

    Attributes:
        confirm: Whether the Instructor confirmed the duplicates.
        seen_duplicates: The duplicates the page's preview showed, or None when it
            showed none or sent none.
    """

    confirm: bool = False
    seen_duplicates: Optional[List[Dict[str, Any]]] = None


class CrossConnectAddRequest(BaseModel):
    """External Interfaces to add to a Cross-connect, and the Instructor's confirmation of its duplicates.

    Attributes:
        members: The External Interfaces to add.
        confirm: Whether the Instructor confirmed the duplicates.
        seen_duplicates: The duplicates the page's preview showed, or None when it
            showed none or sent none.
    """

    members: List[CrossConnectMemberRequest]
    confirm: bool = False
    seen_duplicates: Optional[List[Dict[str, Any]]] = None


class CrossConnectMembersRequest(CrossConnectAddRequest):
    """Every External Interface a Cross-connect should hold, with the Instructor's confirmation of its duplicates.

    The fields are those of an add: ``members`` is the whole intended list here,
    not an addition to the current members, and an empty list disconnects every Lab.
    """


class CrossConnectUplinkRequest(BaseModel):
    """The Uplink to give a Cross-connect: the far end's kind, address, VNI, UDP port and optional MTU.

    Attributes:
        kind: ``server`` for another Mininet-IPLab server, or ``equipment``.
        far_end: The far end's IPv4 or IPv6 address.
        vni: The VXLAN Network Identifier, 1 to 16777215.
        port: The UDP port both ends use; 4789 by default.
        mtu: The MTU every member is set to, or None for the default by family.
        pass_dhcp_ra: Whether an equipment Uplink passes DHCP and RA; False by default.
    """

    kind: str
    far_end: str
    vni: int
    port: int = VXLAN_PORT
    mtu: Optional[int] = None
    pass_dhcp_ra: bool = False


class CrossConnectHubRequest(BaseModel):
    """Whether a Cross-connect is this server's hub.

    Attributes:
        hub: True to mark it as the hub, False to clear the mark.
    """

    hub: bool


class CrossConnectPassDhcpRaRequest(BaseModel):
    """Whether an equipment Uplink passes DHCP and RA across it.

    Attributes:
        pass_dhcp_ra: True to let DHCP server replies and Router Advertisements cross the Uplink.
    """

    pass_dhcp_ra: bool


def _multi_lab_only() -> None:
    """Refuse a Cross-connect route outside Multi-Lab Mode, where no second Lab exists to connect to.

    Raises:
        HTTPException: 404 in Single-Lab Mode.
    """
    if settings.lab_mode != "multi":
        raise HTTPException(status_code=404, detail="Cross-connects exist only in Multi-Lab Mode")


class _CrossConnectRoute(APIRoute):
    """A route that answers a refused Cross-connect operation with its status.

    404 for a LookupError (a Lab not running), 400 for a ValueError (a name or
    Interface refused), 400 with labs_disconnected for members that would not
    come off, and 409 with duplicates and members for a conflict. A refused
    name adds ``field`` ("name") to its 400 or 409.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """Wrap the route's handler in the refusal mapping.

        Returns:
            The handler, answering each refusal as the class describes.
        """
        handler = super().get_route_handler()

        async def answer(request: Request) -> Response:
            try:
                return await handler(request)
            except CrossConnectConflict as exc:
                content: Dict[str, Any] = {"detail": str(exc), "duplicates": exc.duplicates, "members": exc.members}
                if exc.field:
                    content["field"] = exc.field
                return JSONResponse(status_code=409, content=content)
            except PartialRemoval as exc:
                return JSONResponse(status_code=400, content={
                    "detail": str(exc), "labs_disconnected": exc.labs_disconnected,
                })
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except InvalidCrossConnectName as exc:
                return JSONResponse(status_code=400, content={"detail": str(exc), "field": exc.field})
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        return answer


router = APIRouter(
    prefix="/admin/cross-connects",
    dependencies=[Depends(_multi_lab_only), Depends(require_role("instructor"))],
    route_class=_CrossConnectRoute,
)


def _members_of(rows: List[CrossConnectMemberRequest]) -> List[Member]:
    """Name each External Interface in a request as a Cross-connect member.

    Args:
        rows: The External Interfaces a request names.

    Returns:
        One Member per row, in the same order.
    """
    return [Member(row.key, row.node, row.interface) for row in rows]


@router.get("")
async def list_cross_connects() -> dict:
    """The Groups and Cross-connects with their members (instructor only).

    Returns:
        ``cross_connects`` with each name's members; ``groups``: every Group
        with its Lab Example, Lab status and External Interfaces, each with
        its addresses, whether it is connected and the Cross-connect it is on.
    """
    return await registry.cross_connects.list_cross_connects()


@router.post("/preview")
async def preview_new_cross_connect(
    request: CrossConnectPreviewRequest,
) -> Any:
    """Preview a Cross-connect over the members: the would-be members, and their duplicates (instructor only).

    Args:
        request: The Cross-connect's name, or none to suggest one, the External
            Interfaces that would connect, and whether this previews a create. A
            name already in use previews an add to that Cross-connect, unless
            it is a create. With ``replace``, the External Interfaces are the
            whole intended list of a Cross-connect already in use.

    Returns:
        The would-be members with addresses and Autonomous Systems, and the duplicates.
        JSONResponse: 409 with ``detail``, ``duplicates`` and ``members``, when a
            create's name is already in use.

    Raises:
        HTTPException: 404 for a Lab not running, or ``replace`` on a name not
            in use; 400 for a name, a member or an External Interface refused.
    """
    return await registry.cross_connects.preview_members(
        request.name, _members_of(request.members),
        create=request.create, replace=request.replace,
    )


@router.post("")
async def create_cross_connect(
    request: CrossConnectCreateRequest,
) -> Any:
    """Create a Cross-connect over the members, connecting them all or none (instructor only).

    Duplicates never block a create the Instructor confirms. Without ``confirm``, a
    create with duplicates is refused, and so is a confirmed one whose
    ``seen_duplicates`` are missing or differ from the duplicates now.

    Args:
        request: The Cross-connect's name, or none to suggest one, the External
            Interfaces, whether the duplicates are confirmed, and the duplicates the
            page's preview showed.

    Returns:
        The Cross-connect, with its members.
        JSONResponse: 409 with ``detail``, ``duplicates`` and ``members``, when the
            name is taken, a member is on another Cross-connect, or the duplicates
            are not confirmed or have changed since the preview.

    Raises:
        HTTPException: 404 for a Lab not running, 400 for a name, a member or an
            External Interface refused, or a connect that failed.
    """
    return await registry.cross_connects.create(
        request.name, _members_of(request.members),
        confirm=request.confirm, seen_duplicates=request.seen_duplicates,
    )


@router.post("/{name}/members")
async def add_to_cross_connect(
    name: str,
    request: CrossConnectAddRequest,
) -> Any:
    """Add External Interfaces to a Cross-connect, connecting them all or none (instructor only).

    Duplicates never block an add the Instructor confirms. Without ``confirm``, an
    add with duplicates is refused, and so is a confirmed one whose
    ``seen_duplicates`` are missing or differ from the duplicates now.

    Args:
        name: The Cross-connect's name, which must already exist.
        request: The External Interfaces to add, whether the duplicates are
            confirmed, and the duplicates the page's preview showed.

    Returns:
        The Cross-connect, with its members.
        JSONResponse: 409 with ``detail``, ``duplicates`` and ``members``, when a
            member is on another Cross-connect or the duplicates are not confirmed
            or have changed since the preview.

    Raises:
        HTTPException: 404 for an unknown Cross-connect or a Lab not running,
            400 for a member refused, or a connect that failed.
    """
    return await registry.cross_connects.add(
        name, _members_of(request.members),
        confirm=request.confirm, seen_duplicates=request.seen_duplicates,
    )


@router.put("/{name}/members")
async def set_cross_connect_members(
    name: str,
    request: CrossConnectMembersRequest,
) -> Any:
    """Set a Cross-connect to hold exactly the External Interfaces listed, connecting them all or none (instructor only).

    Duplicates never block a save the Instructor confirms. Without ``confirm``, a
    save with duplicates is refused, and so is a confirmed one whose
    ``seen_duplicates`` are missing or differ from the duplicates now. An empty list
    disconnects every Lab, and the Cross-connect goes.

    Args:
        name: The Cross-connect's name, which must already exist.
        request: Every External Interface the Cross-connect should hold, whether
            the duplicates are confirmed, and the duplicates the page's preview showed.

    Returns:
        The Cross-connect, with its members; for an empty list, its name and no members.
        JSONResponse: 409 with ``detail``, ``duplicates`` and ``members``, when a
            member is on another Cross-connect or the duplicates are not confirmed
            or have changed since the preview; 400 with ``detail`` and
            ``labs_disconnected`` when an empty list leaves a member on.

    Raises:
        HTTPException: 404 for an unknown Cross-connect or a Lab not running,
            400 for a member refused, a connect that failed, or a disconnect that
            failed, which is undone.
    """
    return await registry.cross_connects.set_members(
        name, _members_of(request.members),
        confirm=request.confirm, seen_duplicates=request.seen_duplicates,
    )


@router.post("/{name}/disconnect")
async def disconnect_cross_connect(
    name: str,
    request: CrossConnectMemberRequest,
) -> dict:
    """Disconnect an External Interface from the named Cross-connect (instructor only).

    Args:
        name: The Cross-connect the External Interface is drawn on.
        request: The External Interface to disconnect.

    Returns:
        The External Interface, now off every Cross-connect.

    Raises:
        HTTPException: 404 for a Lab not running, or an External Interface on
            another Cross-connect than ``name``; 400 for an External Interface refused.
    """
    return await registry.cross_connects.leave(
        request.key, request.node, request.interface, cross_connect=name,
    )


@router.delete("/{name}")
async def remove_cross_connect(
    name: str,
) -> Any:
    """Remove a Cross-connect, taking every member off it (instructor only).

    Args:
        name: The Cross-connect's name.

    Returns:
        ``name``, and ``labs_disconnected``: how many distinct Labs were disconnected.
        JSONResponse: 400 with ``detail`` and ``labs_disconnected``, when some
            members were disconnected and others would not.

    Raises:
        HTTPException: 404 for an unknown Cross-connect, 400 for members that
            would not come off; they stay on the Cross-connect.
    """
    return await registry.cross_connects.remove(name)


@router.post("/{name}/uplinks")
async def add_cross_connect_uplink(
    name: str,
    request: CrossConnectUplinkRequest,
) -> dict:
    """Give a Cross-connect an Uplink: a VXLAN tunnel to one far end (instructor only).

    Args:
        name: The Cross-connect's name, which must exist; it may have other Uplinks.
        request: The far end's kind, address, VNI, UDP port, optional MTU and
            DHCP and RA flag.

    Returns:
        ``name`` and the Uplink: kind, far end, VNI, port, MTU, the far end's
        state, how long ago it was last heard, whether it is disabled, the DHCP
        and RA flag and, for equipment, the config snippets.

    Raises:
        HTTPException: 404 for an unknown Cross-connect or a Lab not running,
            400 for a value refused, a second Uplink to a far end the
            Cross-connect already reaches, a VNI another Uplink
            already uses, the flag on a server Uplink, or a host, member or
            filter that refused the Uplink.
    """
    return await registry.cross_connects.add_uplink(
        name, kind=request.kind, far_end=request.far_end, vni=request.vni,
        port=request.port, mtu=request.mtu, pass_dhcp_ra=request.pass_dhcp_ra,
    )


@router.delete("/{name}/uplinks/{vni}")
async def remove_cross_connect_uplink(
    name: str,
    vni: int,
) -> dict:
    """Take a Cross-connect's Uplink off: the far end is cut off and members' MTU follows the smallest Uplink left, 1500 with none (instructor only).

    Args:
        name: The Cross-connect's name.
        vni: The Uplink's VXLAN Network Identifier.

    Returns:
        ``name``, and ``uplink``, which is None now.

    Raises:
        HTTPException: 404 for an unknown Cross-connect or one with no Uplink of this VNI,
            400 when the host would not let go of the Uplink.
    """
    return await registry.cross_connects.remove_uplink(name, vni)


@router.put("/{name}/uplinks/{vni}/pass-dhcp-ra")
async def set_cross_connect_pass_dhcp_ra(
    name: str,
    vni: int,
    request: CrossConnectPassDhcpRaRequest,
) -> dict:
    """Set whether an equipment Uplink passes DHCP and RA across it (instructor only).

    Args:
        name: The Cross-connect's name.
        vni: The Uplink's VXLAN Network Identifier.
        request: True to pass DHCP and RA, False to filter them.

    Returns:
        ``name`` and the Uplink, as the add route answers it.

    Raises:
        HTTPException: 404 for an unknown Cross-connect, one with no Uplink of this
            VNI, or a Lab not running; 400 for a server Uplink, which carries every
            message, or a host that refused the filter change.
    """
    return await registry.cross_connects.set_pass_dhcp_ra(name, vni, request.pass_dhcp_ra)


@router.put("/{name}/hub")
async def set_cross_connect_hub(
    name: str,
    request: CrossConnectHubRequest,
) -> dict:
    """Mark a Cross-connect as this server's hub, or clear the mark (instructor only).

    Args:
        name: The Cross-connect's name.
        request: True to mark it, False to clear the mark.

    Returns:
        ``name`` and ``hub``.

    Raises:
        HTTPException: 404 for an unknown Cross-connect; 400 with RSTP off or a
            host that refused the priority.
    """
    return await registry.cross_connects.set_hub(name, request.hub)


@router.post("/members/disable")
async def disable_cross_connect_member(
    request: CrossConnectMemberRequest,
) -> dict:
    """Disable an External Interface: its carrier is cut, and it stays on its Cross-connect (instructor only).

    Args:
        request: The External Interface to disable.

    Returns:
        ``key``, ``node``, ``interface`` and ``disabled``, which is True now.

    Raises:
        HTTPException: 404 for a Lab not running, or an External Interface on no
            Cross-connect; 400 for an External Interface or host that refused.
    """
    return await registry.cross_connects.set_member_enabled(
        request.key, request.node, request.interface, enabled=False,
    )


@router.post("/members/enable")
async def enable_cross_connect_member(
    request: CrossConnectMemberRequest,
) -> dict:
    """Enable an External Interface: its carrier is restored, and nothing else changes (instructor only).

    Args:
        request: The External Interface to enable.

    Returns:
        ``key``, ``node``, ``interface`` and ``disabled``, which is False now.

    Raises:
        HTTPException: 404 for a Lab not running, or an External Interface on no
            Cross-connect; 400 for an External Interface or host that refused.
    """
    return await registry.cross_connects.set_member_enabled(
        request.key, request.node, request.interface, enabled=True,
    )


@router.post("/{name}/uplinks/{vni}/disable")
async def disable_cross_connect_uplink(
    name: str,
    vni: int,
) -> dict:
    """Disable a Cross-connect's Uplink: its device goes down and its keepalive stops; nothing is lost (instructor only).

    Args:
        name: The Cross-connect's name.
        vni: The Uplink's VXLAN Network Identifier.

    Returns:
        ``name`` and the Uplink, with ``disabled`` True.

    Raises:
        HTTPException: 404 for an unknown Cross-connect or one with no Uplink;
            400 when the host would not change the device.
    """
    return await registry.cross_connects.set_uplink_enabled(name, vni, enabled=False)


@router.post("/{name}/uplinks/{vni}/enable")
async def enable_cross_connect_uplink(
    name: str,
    vni: int,
) -> dict:
    """Enable a Cross-connect's Uplink: its device comes up and its keepalive restarts (instructor only).

    Args:
        name: The Cross-connect's name.
        vni: The Uplink's VXLAN Network Identifier.

    Returns:
        ``name`` and the Uplink, with ``disabled`` False.

    Raises:
        HTTPException: 404 for an unknown Cross-connect or one with no Uplink;
            400 when the host would not change the device.
    """
    return await registry.cross_connects.set_uplink_enabled(name, vni, enabled=True)
