"""``examples/labs.json`` is the catalogue every Lab Example is listed in.

The Web UI reads it to list what a Learner can start, and each entry names
the script, its protocols and a ``node_count``; a Layout and a Guide may sit
beside the script. One walk over the catalogue checks all of that for every
Example, so a new Lab is covered the moment it is catalogued.

The unprivileged half reads files. The privileged half starts each Example
once, the way a Learner does: a Lab Example is content built from the
Services, which Test Labs prove, so starting is all the suite asks of it.
"""

from __future__ import annotations

import ast
import ipaddress
import json
import os
import re
from typing import Any, Dict, List, Optional, Set

import pytest

from mniplab.router import FRRouter
from mniplab.tests.labs import EXAMPLES_DIR, built_example, catalogue, load_example
from mniplab.webserver.authoring import shipped_definition
from mniplab.webserver.catalog import AREAS
from mniplab.webserver.repositories import GuideRepository, LayoutRepository
from mniplab.topology import TopologyBuilder

CATALOGUE = catalogue()

#: The two Lab Examples written to meet across a Cross-connect.
TRANSIT_PAIR = ("transit-isp-lab", "transit-customer-lab")


def _example_source(entry: Dict[str, Any]) -> str:
    with open(os.path.join(EXAMPLES_DIR, entry["file"]), "r", encoding="utf-8") as f:
        return f.read()


def _per_example(entry: Dict[str, Any]) -> Any:
    """Parametrise on one entry, marked by what building it needs."""
    source = _example_source(entry)
    marks = []
    if "addSwitch(" in source:
        marks.append(pytest.mark.requires_ovs)
    if "addContainer(" in source:
        marks.append(pytest.mark.requires_docker)
    if any(call in source for call in ("addNAT(", "addTransit(", "addExternalInterface(")):
        marks.append(pytest.mark.shares_host)
    return pytest.param(entry, id=entry["id"], marks=marks)


def _layout(lab_id: str) -> Optional[Dict[str, Any]]:
    """The Example's Authored Layout, validated as the Web UI would; None if it has none."""
    path = os.path.join(EXAMPLES_DIR, "layouts", f"{lab_id}.json")
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        layout = json.load(f)
    LayoutRepository.validate_canonical(layout)
    return layout


def _guide(lab_id: str) -> Optional[str]:
    """The Example's Guide, read as the Web UI would; None if it has none."""
    try:
        return GuideRepository.load(lab_id, EXAMPLES_DIR)
    except FileNotFoundError:
        return None


def test_every_example_script_is_catalogued_once() -> None:
    """Each ``examples/*.py`` has exactly one entry, whose id is the script's stem."""
    scripts = {
        os.path.splitext(name)[0]
        for name in os.listdir(EXAMPLES_DIR)
        if name.endswith(".py") and not name.startswith("_")
    }
    ids = [entry["id"] for entry in CATALOGUE]

    assert sorted(ids) == sorted(set(ids)), "duplicate ids in examples/labs.json"
    assert set(ids) == scripts
    for entry in CATALOGUE:
        assert entry["file"] == f"{entry['id']}.py"


@pytest.mark.parametrize("entry", [pytest.param(e, id=e["id"]) for e in CATALOGUE])
def test_catalogue_entry_names_a_lab_example(entry: Dict[str, Any]) -> None:
    """The entry describes a script that loads, and the assets beside it are well-formed."""
    assert entry["name"].strip()
    assert entry["description"].strip()
    assert entry["protocols"] and all(isinstance(p, str) for p in entry["protocols"])
    assert isinstance(entry["node_count"], int) and entry["node_count"] > 0

    load_example(entry["id"])

    _layout(entry["id"])

    guide = _guide(entry["id"])
    if guide is not None:
        assert guide.startswith(f"## {entry['name']} Guide\n"), guide.splitlines()[0]


@pytest.mark.unit
@pytest.mark.parametrize("entry", [pytest.param(e, id=e["id"]) for e in CATALOGUE])
def test_catalogue_entry_is_complete(entry: Dict[str, Any]) -> None:
    """Every entry has an Area from the fixed list, a Guide, a layout and a Canvas definition."""
    assert entry.get("area") in AREAS, entry.get("area")

    for key, path in (("guide", entry.get("guide")), ("layout", entry.get("layout"))):
        assert path, f"{entry['id']} names no {key}"
        assert os.path.isfile(os.path.join(os.path.dirname(EXAMPLES_DIR), path)), path
    assert _guide(entry["id"]), "the Guide is empty"
    assert _layout(entry["id"]), "the layout is empty"

    definition = shipped_definition(entry["id"], EXAMPLES_DIR)
    assert definition["topology"]["nodes"], "the Canvas definition has no Nodes"


@pytest.mark.integration
@pytest.mark.requires_root
@pytest.mark.parametrize("entry", [_per_example(e) for e in CATALOGUE])
def test_catalogue_entry_starts_as_it_declares(entry: Dict[str, Any]) -> None:
    """The Example starts, its Routers run their Protocols' daemons, no Startup
    command failed, and ``node_count`` and the Layout match the Topology shown."""
    with built_example(entry["id"]) as net:
        net.start()
        shown: List[str] = sorted(node["id"] for node in TopologyBuilder.build(net)["nodes"])
        missing: Dict[str, List[str]] = {}
        for router in (node for node in net.hosts if isinstance(node, FRRouter)):
            running = router.cmd('vtysh -c "show daemons"')
            absent = [daemon for daemon in router.frr_daemons if daemon not in running]
            if absent:
                missing[router.name] = absent
        warnings = list(net.startup_warnings)

    assert missing == {}
    assert warnings == []
    assert entry["node_count"] == len(shown), shown

    layout = _layout(entry["id"])
    if layout is not None:
        assert sorted(layout["nodes"]) == shown


def _external_addresses(lab_id: str) -> Set[str]:
    """The addresses a shipped Lab Example declares on its External Interfaces."""
    with open(os.path.join(EXAMPLES_DIR, f"{lab_id}.py"), "r", encoding="utf-8") as f:
        tree = ast.parse(f.read())
    addresses: Set[str] = set()
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and getattr(call.func, "attr", None) == "addExternalInterface":
            params = next(kw.value for kw in call.keywords if kw.arg == "params")
            assert isinstance(params, ast.Dict), "params must be a literal dict"
            for value in params.values:
                assert isinstance(value, ast.Constant) and isinstance(value.value, str), \
                    "addresses must be literal strings"
                addresses.add(str(ipaddress.ip_interface(value.value).ip))
    return addresses


def _autonomous_systems(lab_id: str) -> Set[str]:
    """The Autonomous Systems of a shipped Lab Example's BGP Routers, read from their Seeds."""
    seeds = os.path.join(os.path.dirname(EXAMPLES_DIR), "frr-config", lab_id)
    ases: Set[str] = set()
    for router in os.listdir(seeds):
        with open(os.path.join(seeds, router, "frr.conf"), "r", encoding="utf-8") as f:
            ases.update(re.findall(r"^router bgp (\d+)", f.read(), re.MULTILINE))
    return ases


@pytest.mark.unit
def test_the_transit_pair_has_no_duplicate_external_address_or_autonomous_system() -> None:
    """The shipped pair raises no duplicate when the Instructor connects it.

    A join flags an address carried by two members, or an Autonomous System
    carried by two Labs, so the two Examples as shipped must share neither.
    """
    isp, customer = TRANSIT_PAIR
    assert _external_addresses(isp) and _external_addresses(customer)
    assert _autonomous_systems(isp) and _autonomous_systems(customer)
    assert not _external_addresses(isp) & _external_addresses(customer)
    assert not _autonomous_systems(isp) & _autonomous_systems(customer)
