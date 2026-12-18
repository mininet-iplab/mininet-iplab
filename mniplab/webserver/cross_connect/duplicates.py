"""The duplicates the Instructor reviews: addresses and Autonomous Systems that two members of a Cross-connect would share."""

from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from mniplab.crossconnect.values import MemberAddress

from ..repositories import resolve_lab_name
from ..services import RunningLab
from .values import CrossConnectConflict, Member


def lab_name(lab: RunningLab) -> str:
    """Name a running Lab by its Group, or by its Lab Example's name when no Group owns it.

    Args:
        lab: The running Lab.

    Returns:
        The Group's name, or the Lab Example's catalogue or Preview name.
    """
    return lab.group if lab.group is not None else resolve_lab_name(lab.example)


def label_of(row: Dict[str, Any]) -> str:
    """Name one member in a duplicate, as its Lab's name, Node and Interface."""
    return f"{row['name']}/{row['node']}/{row['interface']}"


def duplicate_keys(duplicates: List[Dict[str, Any]]) -> Set[Tuple[str, str, Tuple[str, ...]]]:
    """Return duplicates as comparable keys: kind, value as text, and sorted members.

    Args:
        duplicates: Duplicates, as the preview returns them.

    Returns:
        One key per duplicate; two lists with the same keys name the same duplicates.
    """
    return {(flag["kind"], str(flag["value"]), tuple(sorted(flag["members"]))) for flag in duplicates}


def find_duplicates(
    rows: List[Dict[str, Any]], label: Callable[[Dict[str, Any]], str] = label_of,
) -> List[Dict[str, Any]]:
    """Return the duplicates among would-be members, as text the Instructor can read.

    An address is a duplicate when more than one member carries it, prefix length
    ignored. An Autonomous System is one when members of more than one Lab
    carry it.

    Args:
        rows: The would-be members, each with its ``addresses``, ``asns`` and Lab ``key``.
        label: Names one member in a duplicate's ``members``; by default its
            Group, Node and Interface.

    Returns:
        One duplicate per duplicated address, then per duplicated Autonomous System.
    """
    found: List[Dict[str, Any]] = []
    by_address: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        for address in row["addresses"]:
            by_address.setdefault(MemberAddress(address), []).append(row)
    for value, holders in by_address.items():
        if len(holders) > 1:
            found.append({"kind": "address", "value": value,
                          "members": [label(r) for r in holders]})
    by_asn: Dict[int, List[Dict[str, Any]]] = {}
    for row in rows:
        for asn in row["asns"]:
            by_asn.setdefault(asn, []).append(row)
    for asn, holders in sorted(by_asn.items()):
        if len({r["key"] for r in holders}) > 1:
            found.append({"kind": "asn", "value": asn,
                          "members": [label(r) for r in holders]})
    return found


def find_reviewed_duplicates(
    rows: Dict[Member, Dict[str, Any]], disabled: Set[Member],
    label: Callable[[Dict[str, Any]], str],
) -> List[Dict[str, Any]]:
    """Return the duplicates among the members not disabled.

    Every member not disabled takes part in duplicate review. A disabled member is
    cut off from the others, so it clashes with none. The preview and the listing
    both review through here, so they cannot drift.

    Args:
        rows: Each member's row, as the preview or the listing describes it.
        disabled: The members whose carrier is cut, which are left out.
        label: Names one member in a duplicate's ``members``.

    Returns:
        The duplicates :func:`find_duplicates` finds among the reviewed members.
    """
    return find_duplicates(
        [row for member, row in rows.items() if member not in disabled], label=label,
    )


def refuse_duplicates(
    preview: Dict[str, Any],
    unconfirmed: str,
    confirm: bool,
    seen_duplicates: Optional[List[Dict[str, Any]]],
) -> None:
    """Refuse a connect or create whose duplicates are unconfirmed, or have changed since the page's preview.

    Args:
        preview: The would-be members, with ``name``, ``members`` and ``duplicates``.
        unconfirmed: The refusal's message when the duplicates are not confirmed.
        confirm: Whether the Instructor has confirmed the duplicates.
        seen_duplicates: The duplicates the page's preview showed, or None when it
            showed none or sent none.

    Raises:
        CrossConnectConflict: The duplicates are unconfirmed, or differ from the ones the page showed.
    """
    duplicates, members = preview["duplicates"], preview["members"]
    if duplicates and not confirm:
        raise CrossConnectConflict(unconfirmed, duplicates, members)
    if duplicates and duplicate_keys(seen_duplicates or []) != duplicate_keys(duplicates):
        raise CrossConnectConflict(
            f"The Labs on {preview['name']} have changed since this preview; check the duplicates "
            "again, then confirm",
            duplicates, members,
        )
