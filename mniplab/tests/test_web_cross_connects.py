"""Web-tier tests for Cross-connects: the Instructor's joins on the Class Overview.

Seam B, as ``test_web_multi_lab``: the test client over the real app, with the
child-process launch faked. Each Lab is a :class:`FakeLabChild` whose handle is
a real :class:`LocalLabHandle` over a fake Lab that declares one External
Interface. The root namespace's ``ip`` and ``ovs-vsctl`` are fakes, so a join makes the
same state a real join would, and no command runs. Every rule is pinned by what
the Instructor's and the Learner's routes answer.
"""

import asyncio
import ipaddress
import tempfile
import time
import unittest
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, patch
from urllib.parse import unquote

import pytest

from mniplab.crossconnect.values import HostEnd
from mniplab.errors import LinkError
from mniplab.net import ExternalInterface, external_interfaces_state
from mniplab.netutils import RoutingQueryService
from mniplab.tests.fakes import (
    FakeIntf,
    FakeIp,
    FakeLab,
    FakeNode,
    FakeTerminalCloserMixin,
    LoginClientMixin,
    fake_root_namespace,
    use_fresh_cross_connects,
)
from mniplab.tests.test_web_multi_lab import FakeLabChild, FakeLauncher, MultiLabModeMixin
from mniplab.webserver import registry
from mniplab.webserver.config import settings

#: Each Lab Example's External Interface: its address, and the Autonomous System
#: its Router runs BGP in. The Groups' Labs get these unless a test changes them.
DEFAULT_PLAN: Dict[str, Any] = {
    "ospf-lab": ("10.77.0.1/24", 65001),
    "static-lab": ("10.77.0.2/24", 65002),
    "bgp-lab": ("10.77.0.3/24", 65003),
}


def _running_config(lab: Any, node_name: str, command: str) -> Dict[str, Any]:
    """Answer ``show running-config`` from the fake Lab's own configurations."""
    del command
    config = lab.running_configs.get(node_name)
    if config is None:
        return {"success": False, "detail": "not an FRR router"}
    return {"success": True, "output": config}


class _ExternalLab(FakeLab):
    """A fake Lab with one External Interface on r1, reported as mnIPLab reports it.

    Attributes:
        running_configs: Each Node's running configuration, which the handle
            reads for the Lab's Autonomous Systems.
    """


    def external_interfaces_state(self) -> List[Dict[str, Any]]:
        """Report the External Interfaces as mnIPLab does."""
        return external_interfaces_state(self.external_interfaces)

    def __init__(self, address: str, asn: int, key: str) -> None:
        """Build a Lab whose r1 has its External Interface at ``address``.

        Args:
            address: The External Interface's address, with its prefix length.
            asn: The Autonomous System r1 runs BGP in.
            key: The Lab's key.
        """
        r1 = FakeNode.with_addresses("r1", "10.0.0.1")
        r2 = FakeNode.with_addresses("r2", "10.0.0.2")
        super().__init__(r1, r2, lab_key=key)
        iface = ipaddress.ip_interface(address)
        end = FakeIntf(
            "r1-eth1", r1, ip=str(iface.ip), prefix_len=str(iface.network.prefixlen)
        )
        r1.addIntf(end)
        self.external_interfaces = [
            ExternalInterface(node=r1, intf=end, host_end=HostEnd(f"{key}-xi0")),
        ]
        self.running_configs = {"r1": f"router bgp {asn}\n", "r2": ""}


class _ExternalLauncher(FakeLauncher):
    """Launches a fake Lab with an External Interface, placed by its Lab Example's plan.

    Attributes:
        plan: Each Lab Example's External Interface address and Autonomous System.
            A test may change it before a start, and the next Lab follows it.
        kernel: The root namespace's fake ``ip``, where each Lab's host-side end is made.
    """

    def __init__(self, plan: Dict[str, Any], kernel: FakeIp) -> None:
        super().__init__()
        self.plan = plan
        self.kernel = kernel

    async def __call__(
        self,
        example_id: str,
        lab_file: str,
        config_copy: Optional[str] = None,
        timeout: Optional[float] = None,
        cwd: Optional[str] = None,
    ) -> FakeLabChild:
        del lab_file, config_copy, timeout, cwd
        key = next(self._keys)
        address, asn = self.plan[example_id]
        lab = _ExternalLab(address, asn, key)
        self.kernel.add_host_end(lab.external_interfaces[0].host_end)
        child = FakeLabChild(key, example_id, lab)
        self.children.append(child)
        return child


class CrossConnectCase(MultiLabModeMixin, LoginClientMixin, FakeTerminalCloserMixin, unittest.TestCase):
    """Multi-Lab Mode with three Groups, each assigned one Lab Example with an External Interface.

    Attributes:
        kernel: The root namespace's fake ``ip``.
        ovs: The root namespace's fake ``ovs-vsctl``, which also holds each bridge's flows.
        plan: The External Interface plan the launcher follows.
    """

    def setUp(self) -> None:
        super().setUp()
        self.kernel, self.ovs = fake_root_namespace(self)
        self.plan = dict(DEFAULT_PLAN)
        self.launcher = _ExternalLauncher(self.plan, self.kernel)
        launcher = patch.object(registry.lab_service, "launcher", self.launcher)
        launcher.start()
        self.addCleanup(launcher.stop)
        vtysh = patch.object(RoutingQueryService, "run_vtysh", side_effect=_running_config)
        vtysh.start()
        self.addCleanup(vtysh.stop)
        # Members, Uplinks and the Disabled flags live in the registry's service, not in a Lab, so no test may inherit any.
        use_fresh_cross_connects(self)

        self.open_session(role="instructor")
        for group, example in (("learner1", "ospf-lab"), ("learner2", "static-lab"),
                               ("instructor1", "bgp-lab")):
            self.client.put(f"/api/admin/assignments/{group}", json={"example_ids": [example]})

    def start_for(self, group: str, example: str) -> str:
        """Start a Group's Lab as the Instructor and return its key."""
        response = self.start(example, group=group)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["key"]

    def listing(self) -> Dict[str, Any]:
        """The Overview's Cross-connects listing, as the Instructor reads it."""
        return self.client.get("/api/admin/cross-connects").json()

    def member(self, key: str, node: str = "r1", interface: str = "r1-eth1") -> Dict[str, str]:
        """A join or leave body naming one External Interface."""
        return {"key": key, "node": node, "interface": interface}

    def join(self, name: str, key: str, confirm: Optional[bool] = None,
             node: str = "r1", interface: str = "r1-eth1",
             seen_duplicates: Optional[List[Dict[str, Any]]] = None) -> Any:
        """Connect an External Interface to the named Cross-connect as the Instructor: add, or create when absent."""
        body: Dict[str, Any] = {"members": [self.member(key, node, interface)]}
        if confirm is not None:
            body["confirm"] = confirm
        if seen_duplicates is not None:
            body["seen_duplicates"] = seen_duplicates
        names = {c["name"] for c in self.listing().get("cross_connects", [])}
        if name in names:
            return self.client.post(f"/api/admin/cross-connects/{name}/members", json=body)
        return self.client.post("/api/admin/cross-connects", json={"name": name, **body})

    def disconnect(self, name: str, key: str, node: str = "r1", interface: str = "r1-eth1") -> Any:
        """Disconnect an External Interface from the named Cross-connect as the Instructor."""
        return self.client.post(f"/api/admin/cross-connects/{name}/disconnect",
                                json=self.member(key, node, interface))

    def preview(self, name: str, key: str, node: str = "r1", interface: str = "r1-eth1") -> Any:
        """Preview a join of one External Interface to the named Cross-connect, as the Instructor."""
        return self.preview_new([self.member(key, node, interface)], name=name)

    def member_groups(self, name: str) -> List[str]:
        """The Groups on a Cross-connect, as the listing names them."""
        (entry,) = [c for c in self.listing()["cross_connects"] if c["name"] == name]
        return sorted(m["group"] for m in entry["members"])

    def joined_state(self, group: str) -> bool:
        """Whether a Group's External Interface is joined, as the Overview shows it."""
        return self.group_entry(group)["external_interfaces"][0]["connected"]

    def group_entry(self, group: str) -> Dict[str, Any]:
        """One Group's entry in the Overview's listing, with its Lab and External Interfaces."""
        (entry,) = [g for g in self.listing()["groups"] if g["group"] == group]
        return entry

    def create(self, members: List[Dict[str, str]], name: Optional[str] = None,
               confirm: Optional[bool] = None, seen_duplicates: Optional[List[Dict[str, Any]]] = None) -> Any:
        """Create a Cross-connect over the members, as the Instructor."""
        body: Dict[str, Any] = {"name": name, "members": members}
        if confirm is not None:
            body["confirm"] = confirm
        if seen_duplicates is not None:
            body["seen_duplicates"] = seen_duplicates
        return self.client.post("/api/admin/cross-connects", json=body)

    def preview_new(self, members: List[Dict[str, str]], name: Optional[str] = None,
                    create: bool = False, replace: bool = False) -> Any:
        """Preview a Cross-connect over the members, as the Instructor."""
        return self.client.post("/api/admin/cross-connects/preview",
                                json={"name": name, "members": members,
                                      "create": create, "replace": replace})

    def add_second_interface(self, key: str) -> None:
        """Give a running fake Lab a second External Interface on r1, as a Lab with two exits has."""
        child = next(c for c in self.launcher.children if c.key == key)
        lab = child.handle.net
        r1 = lab.external_interfaces[0].node
        end = FakeIntf("r1-eth2", r1, ip="10.77.0.9", prefix_len="24")
        r1.addIntf(end)
        lab.external_interfaces.append(ExternalInterface(node=r1, intf=end, host_end=HostEnd(f"{key}-xi1")))
        self.kernel.add_host_end(f"{key}-xi1")

    def add(self, name: str, members: List[Dict[str, str]], confirm: Optional[bool] = None,
            seen_duplicates: Optional[List[Dict[str, Any]]] = None) -> Any:
        """Add members to the named Cross-connect, as the Instructor."""
        body: Dict[str, Any] = {"members": members}
        if confirm is not None:
            body["confirm"] = confirm
        if seen_duplicates is not None:
            body["seen_duplicates"] = seen_duplicates
        return self.client.post(f"/api/admin/cross-connects/{name}/members", json=body)

    def set_members(self, name: str, members: List[Dict[str, str]], confirm: Optional[bool] = None,
                    seen_duplicates: Optional[List[Dict[str, Any]]] = None) -> Any:
        """Set the named Cross-connect's members to exactly these, as the Instructor."""
        body: Dict[str, Any] = {"members": members}
        if confirm is not None:
            body["confirm"] = confirm
        if seen_duplicates is not None:
            body["seen_duplicates"] = seen_duplicates
        return self.client.put(f"/api/admin/cross-connects/{name}/members", json=body)

    def remove(self, name: str) -> Any:
        """Remove the named Cross-connect, taking every member off, as the Instructor."""
        return self.client.delete(f"/api/admin/cross-connects/{name}")


@pytest.mark.unit
class AccessTests(CrossConnectCase):
    """Only the Instructor reaches the Cross-connect routes, and only in Multi-Lab Mode."""

    def every_route(self, key: str) -> List[Tuple[str, str, Optional[Dict[str, Any]]]]:
        """Every Cross-connect route as ``(method, path, body)``, aimed at Cross-connect ``lab1`` and VNI 4242."""
        base = "/api/admin/cross-connects"
        member = self.member(key)
        return [
            ("GET", base, None),
            ("POST", f"{base}/preview", {"name": "lab1", "members": [member]}),
            ("POST", base, {"name": "lab1", "members": [member]}),
            ("POST", f"{base}/lab1/members", {"members": [member]}),
            ("PUT", f"{base}/lab1/members", {"members": [member]}),
            ("POST", f"{base}/lab1/disconnect", member),
            ("DELETE", f"{base}/lab1", None),
            ("POST", f"{base}/lab1/uplinks", {"kind": "equipment", "far_end": "192.0.2.9", "vni": 4242}),
            ("DELETE", f"{base}/lab1/uplinks/4242", None),
            ("PUT", f"{base}/lab1/uplinks/4242/pass-dhcp-ra", {"pass_dhcp_ra": True}),
            ("PUT", f"{base}/lab1/hub", {"hub": True}),
            ("POST", f"{base}/members/disable", member),
            ("POST", f"{base}/members/enable", member),
            ("POST", f"{base}/lab1/uplinks/4242/disable", None),
            ("POST", f"{base}/lab1/uplinks/4242/enable", None),
        ]

    def statuses(self, key: str) -> Dict[str, int]:
        """The status each Cross-connect route answers, keyed by ``METHOD path``."""
        return {
            f"{method} {path}": self.client.request(method, path, json=body).status_code
            for method, path, body in self.every_route(key)
        }

    def test_a_learner_is_refused_on_every_route(self) -> None:
        key = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", key).status_code, 200)
        self.open_session(role="learner")

        refused = self.statuses(key)

        self.assertEqual(set(refused.values()), {403}, refused)
        self.assertEqual(len(refused), 15)
        self.open_session(role="instructor")
        self.assertEqual(self.member_groups("lab1"), ["learner1"])

    def test_single_lab_mode_has_no_such_routes(self) -> None:
        key = self.start_for("learner1", "ospf-lab")

        with patch.object(settings, "lab_mode", "single"):
            missing = self.statuses(key)

        self.assertEqual(set(missing.values()), {404}, missing)

    def test_a_learner_in_single_lab_mode_is_refused_by_the_mode_first(self) -> None:
        key = self.start_for("learner1", "ospf-lab")
        self.open_session(role="learner")

        with patch.object(settings, "lab_mode", "single"):
            missing = self.statuses(key)

        self.assertEqual(set(missing.values()), {404}, missing)


@pytest.mark.unit
class OverviewTests(CrossConnectCase):
    """The Overview lists every running Lab with an External Interface, joined or not."""

    def test_the_listing_answers_groups_and_cross_connects_only(self) -> None:
        self.start_for("learner1", "ospf-lab")

        listed = self.listing()

        self.assertEqual(sorted(listed), ["cross_connects", "groups", "uplink_address"])

    def test_every_running_lab_external_interface_is_listed_in_its_group_unjoined(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")

        listed = self.listing()

        self.assertEqual(listed["cross_connects"], [])
        self.assertEqual(
            [(g["group"], g["key"], g["external_interfaces"]) for g in listed["groups"]
             if g["status"] == "running"],
            [
                ("learner1", key1, [{"node": "r1", "interface": "r1-eth1",
                                     "addresses": ["10.77.0.1/24"], "asns": [65001],
                                     "connected": False, "cross_connect": None}]),
                ("learner2", key2, [{"node": "r1", "interface": "r1-eth1",
                                     "addresses": ["10.77.0.2/24"], "asns": [65002],
                                     "connected": False, "cross_connect": None}]),
            ],
        )

    def test_every_external_interface_is_listed_with_its_labs_autonomous_systems(self) -> None:
        self.start_for("learner1", "ospf-lab")
        self.start_for("learner2", "static-lab")

        groups = {g["group"]: g["external_interfaces"] for g in self.listing()["groups"]}

        self.assertEqual(groups["learner1"][0]["asns"], [65001])
        self.assertEqual(groups["learner2"][0]["asns"], [65002])

    def test_every_group_is_listed_with_its_lab_or_as_stopped(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        self.assertEqual(self.listing()["groups"], [
            {"group": "instructor1", "example": None, "status": "stopped", "key": None,
             "external_interfaces": []},
            {"group": "learner1", "example": "ospf-lab", "status": "running", "key": key1,
             "external_interfaces": [{"node": "r1", "interface": "r1-eth1",
                                      "addresses": ["10.77.0.1/24"], "asns": [65001],
                                      "connected": True, "cross_connect": "lab1"}]},
            {"group": "learner2", "example": None, "status": "stopped", "key": None,
             "external_interfaces": []},
        ])

    def test_a_running_lab_whose_group_is_no_longer_listed_is_still_listed(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")

        with patch.object(registry.groups, "list_groups", return_value=[]):
            groups = self.listing()["groups"]

        self.assertEqual([g["group"] for g in groups], ["learner1"])
        self.assertEqual((groups[0]["status"], groups[0]["key"]), ("running", key1))


@pytest.mark.unit
class JoinAndLeaveTests(CrossConnectCase):
    """The first join makes a Cross-connect, and the last leave takes it away."""

    def test_disconnect_takes_the_member_off_the_named_cross_connect(self) -> None:
        key = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", key).status_code, 200)

        response = self.disconnect("lab1", key)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.listing()["cross_connects"], [])

    def test_disconnect_refuses_a_member_on_another_cross_connect(self) -> None:
        key = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", key).status_code, 200)

        response = self.disconnect("lab2", key)

        self.assertEqual(response.status_code, 404, response.text)
        self.assertIn("is on lab1, not lab2", response.json()["detail"])
        self.assertEqual(self.member_groups("lab1"), ["learner1"])

    def test_the_first_join_makes_the_cross_connect_and_the_last_leave_deletes_it(self) -> None:
        key = self.start_for("learner1", "ospf-lab")

        joined = self.join("lab1", key)

        self.assertEqual(joined.status_code, 200, joined.text)
        self.assertEqual(self.listing()["cross_connects"], [{
            "name": "lab1",
            "members": [{"group": "learner1", "example": "ospf-lab", "key": key,
                         "node": "r1", "interface": "r1-eth1", "disabled": False, "far_end": "down"}],
            "rstp": True, "hub": False, "rstp_role": None, "uplinks": [],
            "member_mtu": None,
            "duplicates": [],
        }])
        self.assertTrue(self.group_entry("learner1")["external_interfaces"][0]["connected"])

        left = self.disconnect("lab1", key)

        self.assertEqual(left.status_code, 200, left.text)
        self.assertEqual(self.listing()["cross_connects"], [])
        self.assertFalse(self.group_entry("learner1")["external_interfaces"][0]["connected"])


@pytest.mark.unit
class PreviewTests(CrossConnectCase):
    """A preview shows the Labs that would share the segment, and flags a duplicate without changing anything."""

    def test_a_duplicate_address_is_flagged_whatever_the_prefix_lengths(self) -> None:
        self.plan["static-lab"] = ("10.77.0.1/16", 65002)
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        preview = self.preview("lab1", key2)

        self.assertEqual(preview.status_code, 200, preview.text)
        body = preview.json()
        self.assertEqual(
            [(f["kind"], f["value"], sorted(f["members"])) for f in body["duplicates"]],
            [("address", "10.77.0.1", ["learner1/r1/r1-eth1", "learner2/r1/r1-eth1"])],
        )
        members = {m["group"]: m for m in body["members"]}
        self.assertEqual((members["learner1"]["connecting"], members["learner2"]["connecting"]),
                         (False, True))
        self.assertEqual(members["learner2"]["addresses"], ["10.77.0.1/16"])
        self.assertEqual(members["learner2"]["asns"], [65002])
        self.assertEqual(self.member_groups("lab1"), ["learner1"])

    def test_an_autonomous_system_on_two_labs_is_flagged(self) -> None:
        self.plan["static-lab"] = ("10.77.0.2/24", 65001)
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        body = self.preview("lab1", key2).json()

        self.assertEqual(
            [(f["kind"], f["value"], sorted(f["members"])) for f in body["duplicates"]],
            [("asn", 65001, ["learner1/r1/r1-eth1", "learner2/r1/r1-eth1"])],
        )

    def test_a_duplicate_names_a_lab_with_no_group_by_its_example(self) -> None:
        self.plan["static-lab"] = ("10.77.0.2/24", 65001)
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)
        registry.lab(key2).group = None

        body = self.preview("lab1", key2).json()

        self.assertEqual(
            [(f["kind"], f["value"], sorted(f["members"])) for f in body["duplicates"]],
            [("asn", 65001, sorted(["learner1/r1/r1-eth1", "Static Routing Lab/r1/r1-eth1"]))],
        )

    def test_distinct_addresses_and_autonomous_systems_are_not_flagged(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        body = self.preview("lab1", key2).json()

        self.assertEqual(body["duplicates"], [])


@pytest.mark.unit
class DuplicateConfirmationTests(CrossConnectCase):
    """Connecting a clashing Lab needs the Instructor's confirmation of the flags the page saw, by every verb that connects.

    learner1 and learner2 share an address. Each verb starts from the same
    state: learner1 on ``lab1``, except for create, where nothing exists yet.
    """

    VERBS = ("join", "create", "add", "set members")

    def setUp(self) -> None:
        super().setUp()
        self.plan["static-lab"] = ("10.77.0.1/24", 65002)
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.key2 = self.start_for("learner2", "static-lab")
        self.both = [self.member(self.key1), self.member(self.key2)]

    def reset(self, verb: str) -> None:
        """Put the Cross-connects back as the verb starts: lab1 holding learner1, or nothing for create."""
        if any(c["name"] == "lab1" for c in self.listing()["cross_connects"]):
            self.assertEqual(self.remove("lab1").status_code, 200)
        if verb != "create":
            self.assertEqual(self.join("lab1", self.key1).status_code, 200)

    def held(self) -> List[str]:
        """The Groups on lab1, or none when it does not exist."""
        return [g for c in self.listing()["cross_connects"] if c["name"] == "lab1" for g in self.member_groups("lab1")]

    def connect(self, verb: str, confirm: Optional[bool] = None,
                seen_duplicates: Optional[List[Dict[str, Any]]] = None) -> Any:
        """Connect learner2 to lab1 by the verb's route."""
        if verb == "join":
            return self.join("lab1", self.key2, confirm=confirm, seen_duplicates=seen_duplicates)
        if verb == "create":
            return self.create(self.both, name="lab1", confirm=confirm, seen_duplicates=seen_duplicates)
        if verb == "add":
            return self.add("lab1", [self.member(self.key2)], confirm=confirm, seen_duplicates=seen_duplicates)
        return self.set_members("lab1", self.both, confirm=confirm, seen_duplicates=seen_duplicates)

    def previewed(self, verb: str) -> List[Dict[str, Any]]:
        """The duplicates the page's preview shows the Instructor for the verb now."""
        if verb in ("join", "add"):
            return self.preview("lab1", self.key2).json()["duplicates"]
        return self.preview_new(self.both, name="lab1", replace=verb == "set members").json()["duplicates"]

    def test_a_flagged_connect_without_confirmation_is_refused_and_connects_nothing(self) -> None:
        for verb in self.VERBS:
            with self.subTest(verb=verb):
                self.reset(verb)
                before = self.held()

                refused = self.connect(verb)

                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertEqual([f["kind"] for f in refused.json()["duplicates"]], ["address"])
                self.assertEqual(self.held(), before)
                self.assertFalse(self.joined_state("learner2"))

    def test_a_confirmed_connect_with_the_flags_it_saw_connects(self) -> None:
        for verb in self.VERBS:
            with self.subTest(verb=verb):
                self.reset(verb)

                connected = self.connect(verb, confirm=True, seen_duplicates=self.previewed(verb))

                self.assertEqual(connected.status_code, 200, connected.text)
                self.assertEqual(self.held(), ["learner1", "learner2"])
                self.assertTrue(self.joined_state("learner2"))

    def test_a_confirmed_connect_whose_flags_are_missing_or_differ_from_those_now_is_refused(self) -> None:
        for verb in self.VERBS:
            for label in ("no flags sent", "none seen", "other flags seen"):
                with self.subTest(verb=verb, seen=label):
                    self.reset(verb)
                    before = self.held()
                    # A preview from before the Lab's address changed: the page saw a flag that is no longer the one now.
                    stale = [dict(flag, value="10.99.0.1") for flag in self.previewed(verb)]
                    seen = {"no flags sent": None, "none seen": [], "other flags seen": stale}[label]

                    refused = self.connect(verb, confirm=True, seen_duplicates=seen)

                    self.assertEqual(refused.status_code, 409, refused.text)
                    self.assertEqual([f["kind"] for f in refused.json()["duplicates"]], ["address"])
                    self.assertEqual(self.held(), before)
                    self.assertFalse(self.joined_state("learner2"))


@pytest.mark.unit
class RefusalTests(CrossConnectCase):
    """A join or a preview the platform refuses changes nothing, and says why."""

    def test_an_interface_already_on_another_cross_connect_is_refused_naming_it(self) -> None:
        key = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", key).status_code, 200)

        refused = self.join("lab2", key)

        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("lab1", refused.json()["detail"])
        self.assertIn("disconnect it from lab1 first", refused.json()["detail"])
        self.assertEqual([c["name"] for c in self.listing()["cross_connects"]], ["lab1"])

    def test_a_name_outside_the_grammar_is_refused_before_anything_changes(self) -> None:
        key = self.start_for("learner1", "ospf-lab")

        joined = self.join("Lab_1", key)
        previewed = self.preview("Lab_1", key)

        self.assertEqual((joined.status_code, previewed.status_code), (400, 400))
        self.assertEqual(self.listing()["cross_connects"], [])

    def test_an_unknown_external_interface_is_refused(self) -> None:
        key = self.start_for("learner1", "ospf-lab")

        joined = self.join("lab1", key, interface="r1-eth9")
        previewed = self.preview("lab1", key, interface="r1-eth9")

        self.assertEqual((joined.status_code, previewed.status_code), (400, 400))
        self.assertIn("No External Interface r1-eth9 on r1", joined.json()["detail"])
        self.assertEqual(self.listing()["cross_connects"], [])

    def test_a_lab_being_stopped_is_left_out_of_a_preview_on_its_cross_connect(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)
        # The stop has taken the Lab off the table, and its drop from the
        # Cross-connects has not yet run.
        asyncio.run(registry.lab_service.stop_lab(key1, registry.terminal_service))

        preview = self.preview("lab1", key2)

        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual([m["group"] for m in preview.json()["members"]], ["learner2"])


@pytest.mark.unit
class LabLifecycleTests(CrossConnectCase):
    """A Lab that stops, or whose process ends, leaves every Cross-connect it was on."""

    def test_stopping_a_lab_drops_its_memberships_and_an_emptied_cross_connect_goes(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)
        self.assertEqual(self.join("lab1", key2).status_code, 200)

        self.assertEqual(self.client.post(f"/api/labs/{key1}/stop").status_code, 200)
        self.assertEqual(self.member_groups("lab1"), ["learner2"])

        self.client.post(f"/api/labs/{key2}/stop")
        self.assertEqual(self.listing()["cross_connects"], [])

    def test_a_lab_whose_process_ends_on_its_own_drops_its_memberships(self) -> None:
        with self.client:  # keeps the server's loop, and the watcher, alive between requests
            key = self.start_for("learner1", "ospf-lab")
            self.assertEqual(self.join("lab1", key).status_code, 200)

            self.launcher.children[0].die("exited with code 1")
            for _ in range(200):
                if not self.listing()["cross_connects"]:
                    break
                time.sleep(0.01)

        self.assertEqual(self.listing()["cross_connects"], [])
        self.assertFalse(any(g["external_interfaces"] for g in self.listing()["groups"]))


@pytest.mark.unit
class TopologyFollowsTests(CrossConnectCase):
    """A join or a take-off changes the Lab's Topology at once, for the Learner's marker."""

    def test_joining_and_leaving_broadcast_that_labs_topology(self) -> None:
        key = self.start_for("learner1", "ospf-lab")

        with patch.object(registry, "broadcast_topology_update", new=AsyncMock()) as broadcast:
            self.assertEqual(self.join("lab1", key).status_code, 200)
            self.assertEqual(self.disconnect("lab1", key).status_code, 200)

        self.assertEqual([c.args for c in broadcast.await_args_list], [(key,), (key,)])


@pytest.mark.unit
class RepeatTests(CrossConnectCase):
    """Joining where a Lab already is, or taking off an Interface not joined, changes nothing and succeeds."""

    def test_taking_off_an_interface_on_no_cross_connect_is_no_error(self) -> None:
        key = self.start_for("learner1", "ospf-lab")

        left = self.disconnect("lab1", key)

        self.assertEqual(left.status_code, 200, left.text)
        self.assertEqual(self.listing()["cross_connects"], [])


@pytest.mark.unit
class NamedPreviewTests(CrossConnectCase):
    """A preview of a set of members names the Cross-connect, its members with the new ones marked, and its duplicates."""

    def test_a_preview_with_a_name_holds_the_current_members_and_the_new_ones(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        preview = self.preview_new([self.member(key2)], name="lab1")

        self.assertEqual(preview.status_code, 200, preview.text)
        body = preview.json()
        self.assertEqual(body["name"], "lab1")
        self.assertEqual([(m["group"], m["connecting"]) for m in body["members"]],
                         [("learner1", False), ("learner2", True)])
        self.assertEqual(body["duplicates"], [])
        self.assertEqual(self.member_groups("lab1"), ["learner1"])

    def test_a_preview_without_a_name_suggests_one_that_is_free(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        key3 = self.start_for("instructor1", "bgp-lab")
        self.assertEqual(self.join("class1", key1).status_code, 200)

        preview = self.preview_new([self.member(key2), self.member(key3)])

        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["name"], "class2")

    def test_a_preview_of_one_new_member_on_a_new_name_is_allowed(self) -> None:
        key = self.start_for("learner1", "ospf-lab")

        preview = self.preview_new([self.member(key)], name="lab1", create=True)

        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual([m["group"] for m in preview.json()["members"]], ["learner1"])

    def test_a_create_preview_under_a_name_in_use_is_refused_with_a_conflict(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        key3 = self.start_for("instructor1", "bgp-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        preview = self.preview_new([self.member(key2), self.member(key3)], name="lab1", create=True)

        self.assertEqual(preview.status_code, 409, preview.text)
        self.assertEqual(preview.json()["detail"], "lab1 already exists; add to it instead")
        self.assertEqual(self.member_groups("lab1"), ["learner1"])

    def test_a_replace_preview_holds_only_the_listed_members(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        key3 = self.start_for("instructor1", "bgp-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        preview = self.preview_new([self.member(key2), self.member(key3)], name="lab1", replace=True)

        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual([(m["group"], m["connecting"]) for m in preview.json()["members"]],
                         [("learner2", True), ("instructor1", True)])
        self.assertEqual(self.member_groups("lab1"), ["learner1"])

    def test_a_replace_preview_of_a_name_not_in_use_is_not_found(self) -> None:
        key = self.start_for("learner1", "ospf-lab")

        preview = self.preview_new([self.member(key)], name="lab9", replace=True)

        self.assertEqual(preview.status_code, 404, preview.text)

    def test_a_replace_preview_of_an_empty_list_holds_no_members_and_no_flags(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        preview = self.preview_new([], name="lab1", replace=True)

        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["members"], [])
        self.assertEqual(preview.json()["duplicates"], [])

    def test_a_create_preview_under_a_free_name_previews_the_new_cross_connect(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")

        preview = self.preview_new([self.member(key1), self.member(key2)], name="lab1", create=True)

        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["name"], "lab1")


@pytest.mark.unit
class CreateTests(CrossConnectCase):
    """Create joins every member of a new Cross-connect at once, under one name, or none of them."""

    def test_create_joins_all_three_members_under_one_name(self) -> None:
        keys = [
            self.start_for("learner1", "ospf-lab"),
            self.start_for("learner2", "static-lab"),
            self.start_for("instructor1", "bgp-lab"),
        ]

        with patch.object(registry, "broadcast_topology_update", new=AsyncMock()) as broadcast:
            created = self.create([self.member(k) for k in keys], name="ixp")

        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["name"], "ixp")
        self.assertEqual(self.member_groups("ixp"), ["instructor1", "learner1", "learner2"])
        self.assertTrue(all(self.joined_state(g) for g in ("learner1", "learner2", "instructor1")))
        self.assertEqual([c.args for c in broadcast.await_args_list], [(k,) for k in keys])

    def test_create_without_a_name_suggests_class1(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")

        created = self.create([self.member(key1), self.member(key2)])

        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["name"], "class1")
        self.assertEqual(self.member_groups("class1"), ["learner1", "learner2"])

    def test_create_without_a_name_skips_a_name_already_in_use(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        key3 = self.start_for("instructor1", "bgp-lab")
        self.assertEqual(self.join("class1", key1).status_code, 200)

        created = self.create([self.member(key2), self.member(key3)])

        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["name"], "class2")
        self.assertEqual(self.member_groups("class2"), ["instructor1", "learner2"])

    def test_a_failing_member_takes_off_the_members_already_joined_and_is_named(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        key3 = self.start_for("instructor1", "bgp-lab")
        handle = registry.lab(key3).handle

        with patch.object(handle, "join_cross_connect", side_effect=LinkError("add-port failed")):
            failed = self.create([self.member(k) for k in (key1, key2, key3)], name="ixp")

        self.assertEqual(failed.status_code, 400, failed.text)
        self.assertIn("Could not connect instructor1/r1/r1-eth1", failed.json()["detail"])
        self.assertIn("nothing was connected", failed.json()["detail"])
        self.assertEqual(self.listing()["cross_connects"], [])
        self.assertFalse(any(self.joined_state(g) for g in ("learner1", "learner2", "instructor1")))


@pytest.mark.unit
class CreateRefusalTests(CrossConnectCase):
    """A create the platform refuses changes nothing, and names the member or the rule that refused it."""

    def test_a_member_on_another_cross_connect_is_refused_naming_it(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        refused = self.create([self.member(key1), self.member(key2)], name="lab2")

        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("disconnect it from lab1 first", refused.json()["detail"])
        self.assertEqual(self.member_groups("lab1"), ["learner1"])
        self.assertEqual([c["name"] for c in self.listing()["cross_connects"]], ["lab1"])

    def test_a_lab_not_running_is_not_found_for_create_and_preview(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        members = [self.member(key1), self.member("k99")]

        created = self.create(members, name="lab1")
        previewed = self.preview_new(members, name="lab1")

        self.assertEqual((created.status_code, previewed.status_code), (404, 404))
        self.assertEqual(self.listing()["cross_connects"], [])

    def test_an_unknown_external_interface_is_refused_and_nothing_joins(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")

        created = self.create([self.member(key1), self.member(key2, interface="r1-eth9")], name="lab1")

        self.assertEqual(created.status_code, 400, created.text)
        self.assertIn("No External Interface r1-eth9 on r1", created.json()["detail"])
        self.assertEqual(self.listing()["cross_connects"], [])
        self.assertFalse(self.joined_state("learner1"))

    def test_a_create_with_no_members_is_refused(self) -> None:
        self.start_for("learner1", "ospf-lab")

        created = self.create([], name="lab1")

        self.assertEqual(created.status_code, 400, created.text)
        self.assertEqual(self.listing()["cross_connects"], [])

    def test_a_single_member_makes_a_one_lab_cross_connect(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")

        created = self.create([self.member(key1)], name="lab1")

        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["name"], "lab1")
        self.assertEqual(self.member_groups("lab1"), ["learner1"])
        self.assertTrue(self.joined_state("learner1"))

    def test_a_refused_name_is_answered_with_its_field_on_create_and_preview(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        invalid_create = self.create([self.member(key2)], name="Bad Name")
        invalid_preview = self.preview_new([self.member(key2)], name="Bad Name", create=True)
        taken_create = self.create([self.member(key2)], name="lab1")
        taken_preview = self.preview_new([self.member(key2)], name="lab1", create=True)

        for refused, status in ((invalid_create, 400), (invalid_preview, 400),
                                (taken_create, 409), (taken_preview, 409)):
            self.assertEqual(refused.status_code, status, refused.text)
            self.assertEqual(refused.json()["field"], "name")

    def test_a_name_with_a_newline_is_refused_and_the_host_sees_no_command(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        before = list(self.ovs.commands)

        for name in ("web\n", "we\nb"):
            with self.subTest(name=name):
                created = self.create([self.member(key1)], name=name)
                previewed = self.preview_new([self.member(key1)], name=name, create=True)

                for refused in (created, previewed):
                    self.assertEqual(refused.status_code, 400, refused.text)
                    self.assertEqual(refused.json()["field"], "name")
        self.assertEqual(self.ovs.commands, before)
        self.assertEqual(self.listing()["cross_connects"], [])

    def test_a_refusal_that_is_not_about_the_name_carries_no_field(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")

        repeated = self.create([self.member(key1), self.member(key1)], name="lab1")

        self.assertEqual(repeated.status_code, 400, repeated.text)
        self.assertNotIn("field", repeated.json())

    def test_a_member_repeated_in_the_list_is_refused(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")

        created = self.create([self.member(key1), self.member(key1)], name="lab1")

        self.assertEqual(created.status_code, 400, created.text)
        self.assertEqual(self.listing()["cross_connects"], [])

    def test_a_name_that_already_exists_is_refused_with_a_conflict(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        key3 = self.start_for("instructor1", "bgp-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        created = self.create([self.member(key2), self.member(key3)], name="lab1")

        self.assertEqual(created.status_code, 409, created.text)
        self.assertIn("lab1 already exists; add to it instead", created.json()["detail"])
        self.assertEqual(self.member_groups("lab1"), ["learner1"])


@pytest.mark.unit
class AddTests(CrossConnectCase):
    """Add joins several External Interfaces to a Cross-connect that already exists."""

    def test_add_joins_a_member_to_an_existing_cross_connect(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        added = self.add("lab1", [self.member(key2)])

        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(self.member_groups("lab1"), ["learner1", "learner2"])
        self.assertTrue(self.joined_state("learner2"))

    def test_add_of_a_member_on_another_cross_connect_is_refused_by_name(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.start_for("instructor1", "bgp-lab")  # a Lab that stays out of every Cross-connect
        self.assertEqual(self.join("lab1", key1).status_code, 200)
        self.assertEqual(self.join("lab2", key2).status_code, 200)

        refused = self.add("lab2", [self.member(key1)])

        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("disconnect it from lab1 first", refused.json()["detail"])
        self.assertEqual(self.member_groups("lab1"), ["learner1"])
        self.assertEqual(self.member_groups("lab2"), ["learner2"])
        self.assertFalse(self.joined_state("instructor1"))

    def test_add_of_a_member_already_on_this_cross_connect_is_refused_as_a_repeat(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        refused = self.add("lab1", [self.member(key1), self.member(key2)])

        self.assertEqual(refused.status_code, 400, refused.text)
        self.assertIn("already connected to lab1", refused.json()["detail"])
        self.assertEqual(self.member_groups("lab1"), ["learner1"])
        self.assertFalse(self.joined_state("learner2"))

    def test_add_with_no_members_is_refused(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        refused = self.add("lab1", [])

        self.assertEqual(refused.status_code, 400, refused.text)
        self.assertEqual(self.member_groups("lab1"), ["learner1"])

    def test_a_failing_member_undoes_the_others_added_and_is_named(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        key3 = self.start_for("instructor1", "bgp-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)
        handle = registry.lab(key3).handle

        with patch.object(handle, "join_cross_connect", side_effect=LinkError("add-port failed")):
            failed = self.add("lab1", [self.member(key2), self.member(key3)])

        self.assertEqual(failed.status_code, 400, failed.text)
        self.assertIn("Could not connect instructor1/r1/r1-eth1", failed.json()["detail"])
        self.assertIn("nothing was connected", failed.json()["detail"])
        self.assertEqual(self.member_groups("lab1"), ["learner1"])
        self.assertFalse(self.joined_state("learner2"))
        self.assertFalse(self.joined_state("instructor1"))


@pytest.mark.unit
class RemoveTests(CrossConnectCase):
    """Remove takes every member off a Cross-connect, and the Cross-connect is gone."""

    def test_remove_takes_every_member_off_and_the_cross_connect_is_gone(self) -> None:
        keys = [
            self.start_for("learner1", "ospf-lab"),
            self.start_for("learner2", "static-lab"),
            self.start_for("instructor1", "bgp-lab"),
        ]
        self.assertEqual(self.create([self.member(k) for k in keys], name="ixp").status_code, 200)

        with patch.object(registry, "broadcast_topology_update", new=AsyncMock()) as broadcast:
            removed = self.remove("ixp")

        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(removed.json(), {"name": "ixp", "labs_disconnected": 3})
        self.assertEqual(self.listing()["cross_connects"], [])
        self.assertFalse(any(self.joined_state(g) for g in ("learner1", "learner2", "instructor1")))
        self.assertEqual(sorted(c.args[0] for c in broadcast.await_args_list), sorted(keys))

    def test_remove_counts_each_lab_once_when_it_has_two_members_on_the_cross_connect(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.add_second_interface(key1)
        self.assertEqual(self.join("ixp", key1).status_code, 200)
        self.assertEqual(self.join("ixp", key1, interface="r1-eth2").status_code, 200)
        self.assertEqual(self.join("ixp", key2).status_code, 200)

        removed = self.remove("ixp")

        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(removed.json(), {"name": "ixp", "labs_disconnected": 2})
        self.assertEqual(self.listing()["cross_connects"], [])

    def test_a_member_that_will_not_come_off_is_named_and_stays(self) -> None:
        keys = [
            self.start_for("learner1", "ospf-lab"),
            self.start_for("learner2", "static-lab"),
            self.start_for("instructor1", "bgp-lab"),
        ]
        self.assertEqual(self.create([self.member(k) for k in keys], name="ixp").status_code, 200)
        handle = registry.lab(keys[2]).handle

        with patch.object(handle, "leave_cross_connect", side_effect=LinkError("del-port failed")):
            removed = self.remove("ixp")

        self.assertEqual(removed.status_code, 400, removed.text)
        self.assertEqual(removed.json(), {
            "detail": "Disconnected 2 Labs from ixp; instructor1/r1/r1-eth1 would not disconnect",
            "labs_disconnected": 2,
        })
        self.assertEqual(self.member_groups("ixp"), ["instructor1"])
        self.assertFalse(self.joined_state("learner1"))
        self.assertFalse(self.joined_state("learner2"))
        self.assertTrue(self.joined_state("instructor1"))


@pytest.mark.unit
class SetMembersTests(CrossConnectCase):
    """Set members makes a Cross-connect hold exactly the External Interfaces listed, in one save."""

    def test_a_newly_listed_lab_joins_and_the_one_held_stays(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)

        saved = self.set_members("lab1", [self.member(key1), self.member(key2)])

        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["name"], "lab1")
        self.assertEqual(self.member_groups("lab1"), ["learner1", "learner2"])
        self.assertTrue(self.joined_state("learner2"))

    def test_an_unlisted_lab_is_taken_off_and_the_listed_one_stays(self) -> None:
        keys = [
            self.start_for("learner1", "ospf-lab"),
            self.start_for("learner2", "static-lab"),
            self.start_for("instructor1", "bgp-lab"),
        ]
        self.assertEqual(self.create([self.member(k) for k in keys], name="ixp").status_code, 200)

        saved = self.set_members("ixp", [self.member(keys[0])])

        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.member_groups("ixp"), ["learner1"])
        self.assertFalse(self.joined_state("learner2"))
        self.assertFalse(self.joined_state("instructor1"))

    def test_a_join_and_a_take_off_happen_in_one_save(self) -> None:
        keys = [
            self.start_for("learner1", "ospf-lab"),
            self.start_for("learner2", "static-lab"),
            self.start_for("instructor1", "bgp-lab"),
        ]
        self.assertEqual(self.create([self.member(keys[0]), self.member(keys[1])], name="ixp").status_code, 200)

        saved = self.set_members("ixp", [self.member(keys[1]), self.member(keys[2])])

        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.member_groups("ixp"), ["instructor1", "learner2"])
        self.assertFalse(self.joined_state("learner1"))
        self.assertTrue(self.joined_state("instructor1"))

    def test_an_empty_list_takes_every_lab_off_and_the_cross_connect_goes(self) -> None:
        keys = [
            self.start_for("learner1", "ospf-lab"),
            self.start_for("learner2", "static-lab"),
        ]
        self.assertEqual(self.create([self.member(k) for k in keys], name="ixp").status_code, 200)

        saved = self.set_members("ixp", [])

        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json(), {"name": "ixp", "members": []})
        self.assertEqual(self.listing()["cross_connects"], [])
        self.assertFalse(any(self.joined_state(g) for g in ("learner1", "learner2")))

    def test_a_join_that_fails_part_way_is_undone_and_named(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        key3 = self.start_for("instructor1", "bgp-lab")
        self.assertEqual(self.join("lab1", key1).status_code, 200)
        handle = registry.lab(key3).handle

        with patch.object(handle, "join_cross_connect", side_effect=LinkError("add-port failed")):
            failed = self.set_members("lab1", [self.member(key1), self.member(key2), self.member(key3)])

        self.assertEqual(failed.status_code, 400, failed.text)
        self.assertIn("Could not connect instructor1/r1/r1-eth1", failed.json()["detail"])
        self.assertIn("nothing was connected", failed.json()["detail"])
        self.assertEqual(self.member_groups("lab1"), ["learner1"])
        self.assertFalse(self.joined_state("learner2"))
        self.assertFalse(self.joined_state("instructor1"))

    def test_a_join_whose_link_will_not_come_up_leaves_the_interface_free_for_another_cross_connect(self) -> None:
        key = self.start_for("learner1", "ospf-lab")
        self.kernel.fail_next("ip", "link", "set", "up")

        failed = self.join("lab1", key)

        self.assertEqual(failed.status_code, 400, failed.text)
        self.assertEqual(self.listing()["cross_connects"], [])
        self.assertFalse(self.joined_state("learner1"))
        self.assertEqual(self.join("lab2", key).status_code, 200)
        self.assertEqual(self.member_groups("lab2"), ["learner1"])

    def test_a_take_off_that_fails_undoes_the_save_and_names_the_member(self) -> None:
        key1 = self.start_for("learner1", "ospf-lab")
        key2 = self.start_for("learner2", "static-lab")
        key3 = self.start_for("instructor1", "bgp-lab")
        self.assertEqual(self.create([self.member(key1), self.member(key2)], name="ixp").status_code, 200)
        handle = registry.lab(key2).handle

        with patch.object(handle, "leave_cross_connect", side_effect=LinkError("del-port failed")):
            failed = self.set_members("ixp", [self.member(key1), self.member(key3)])

        self.assertEqual(failed.status_code, 400, failed.text)
        self.assertEqual(failed.json()["detail"],
                         "Could not disconnect learner2/r1/r1-eth1 from ixp: del-port failed; nothing was changed")
        self.assertEqual(self.member_groups("ixp"), ["learner1", "learner2"])
        self.assertTrue(self.joined_state("learner2"))
        self.assertFalse(self.joined_state("instructor1"))

    def test_members_taken_off_before_a_failed_take_off_are_joined_back(self) -> None:
        keys = [
            self.start_for("learner1", "ospf-lab"),
            self.start_for("learner2", "static-lab"),
            self.start_for("instructor1", "bgp-lab"),
        ]
        self.assertEqual(self.create([self.member(k) for k in keys], name="ixp").status_code, 200)
        handle = registry.lab(keys[2]).handle

        with patch.object(handle, "leave_cross_connect", side_effect=LinkError("del-port failed")):
            failed = self.set_members("ixp", [self.member(keys[0])])

        self.assertEqual(failed.status_code, 400, failed.text)
        self.assertEqual(self.member_groups("ixp"), ["instructor1", "learner1", "learner2"])
        self.assertTrue(all(self.joined_state(g) for g in ("learner1", "learner2", "instructor1")))

    def test_set_members_of_a_name_not_in_use_is_not_found_even_when_empty(self) -> None:
        key = self.start_for("learner1", "ospf-lab")

        listed = self.set_members("lab9", [self.member(key)])
        emptied = self.set_members("lab9", [])

        self.assertEqual((listed.status_code, emptied.status_code), (404, 404))
        self.assertEqual(listed.json()["detail"], "No Cross-connect named lab9")
        self.assertEqual(self.listing()["cross_connects"], [])


@pytest.mark.unit
class PreviewListingTests(CrossConnectCase):
    """An Instructor's Preview of a draft with an External Interface is listed like any Lab."""

    def setUp(self) -> None:
        super().setUp()
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        for target in ("mniplab.webserver.api.authored_labs_root",
                       "mniplab.webserver.repositories.authored_labs_root"):
            authored = patch(target, return_value=storage.name)
            authored.start()
            self.addCleanup(authored.stop)

    def test_a_preview_starts_its_external_interface_down_under_the_instructors_group(self) -> None:
        draft = self.client.post("/api/authoring/drafts", json={}).json()
        draft["catalog"]["name"] = "Canvas external"
        draft["persistent_config"] = False
        draft["topology"]["nodes"] = [{
            "id": "r1", "name": "r1", "type": "router", "protocols": [], "frr_config": "",
            "fast_timers": False, "startup": [],
            "external_interfaces": [{"interface_id": "if-000000000001", "ipv4": "100.64.0.9/29"}],
        }]
        draft["layout"]["nodes"] = {"r1": {"x": 100, "y": 100}}
        url = f"/api/authoring/drafts/{draft['id']}"
        saved = self.client.put(url, json={"revision": draft["revision"], "document": draft})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.plan[f"preview-{draft['id']}"] = ("100.64.0.9/29", 65009)

        preview = self.client.post(f"{url}/preview", json={"revision": saved.json()["revision"]})

        self.assertEqual(preview.status_code, 200, preview.text)
        instructor = next(group for group in self.listing()["groups"]
                          if group["group"] == "instructor1")
        self.assertEqual(instructor["status"], "running")
        self.assertEqual(instructor["key"], preview.json()["key"])
        self.assertEqual(instructor["external_interfaces"], [{
            "node": "r1", "interface": "r1-eth1", "addresses": ["100.64.0.9/29"],
            "asns": [65009], "connected": False, "cross_connect": None,
        }])


@pytest.mark.unit
class CarrierWebTests(CrossConnectCase):
    """Disable and Enable on a member: the host-side end's carrier is cut and restored; the member stays on its Cross-connect."""

    def setUp(self) -> None:
        super().setUp()
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)
        self.assertEqual(self.join("lab1", self.key2).status_code, 200)

    def carrier(self, key: str) -> bool:
        """Whether a Lab's host-side end has its carrier, as the fake root namespace shows it."""
        return f"{key}-xi0" in self.kernel.up

    def disable(self, key: str, route: str = "disable") -> Any:
        """Disable or enable a member as the Instructor, through its route."""
        return self.client.post(f"/api/admin/cross-connects/members/{route}",
                                json=self.member(key))

    def test_disable_and_enable_are_idempotent(self) -> None:
        for route in ("disable", "disable", "enable", "enable"):
            with self.subTest(route=route):
                self.assertEqual(self.disable(self.key1, route=route).status_code, 200)

    def test_disconnecting_a_disabled_member_drops_the_disabled_flag(self) -> None:
        self.disable(self.key1)
        self.assertEqual(self.disconnect("lab1", self.key1).status_code, 200)

        self.assertEqual(self.join("lab1", self.key1).status_code, 200)

        self.assertTrue(self.carrier(self.key1))
        self.assertFalse(self.member_row(self.key1)["disabled"])

    def test_a_take_off_that_fails_leaves_a_disabled_member_disabled_with_its_carrier_cut(self) -> None:
        key3 = self.start_for("instructor1", "bgp-lab")
        self.assertEqual(self.join("lab1", key3).status_code, 200)
        self.disable(self.key1)
        handle = registry.lab(key3).handle

        with patch.object(handle, "leave_cross_connect", side_effect=LinkError("del-port failed")):
            failed = self.set_members("lab1", [self.member(self.key2)])

        self.assertEqual(failed.status_code, 400, failed.text)
        self.assertTrue(self.member_row(self.key1)["disabled"])
        self.assertFalse(self.carrier(self.key1))
        self.assertFalse(self.member_row(self.key2)["disabled"])
        self.assertTrue(self.carrier(self.key2))

    def member_row(self, key: str) -> Dict[str, Any]:
        """The listing's row for one member of lab1."""
        (entry,) = [c for c in self.listing()["cross_connects"] if c["name"] == "lab1"]
        (row,) = [m for m in entry["members"] if m["key"] == key]
        return row

    def member_far_end(self, key: str) -> str:
        """The listing's far end state for one member of lab1."""
        return self.member_row(key)["far_end"]


@pytest.mark.unit
class ExternalStateTests(CrossConnectCase):
    """A Lab's External Interface says its state to each viewer; only an Instructor is told the Cross-connect."""

    def setUp(self) -> None:
        super().setUp()
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.key2 = self.start_for("learner2", "static-lab")

    def entry_as(self, role: str, key: str) -> Dict[str, Any]:
        """The Lab's one External Interface entry, as the viewer of ``role`` is sent it; the Instructor's session is kept after."""
        self.open_session(role=role)
        response = self.client.get(f"/api/labs/{key}/topology")
        self.open_session(role="instructor")
        self.assertEqual(response.status_code, 200, response.text)
        (entry,) = response.json()["external_interfaces"]
        return entry

    def test_an_unconnected_interface_reads_no_carrier_for_both_viewers(self) -> None:
        learner = self.entry_as("learner", self.key1)
        instructor = self.entry_as("instructor", self.key1)

        self.assertEqual(learner["state"], "no_carrier")
        self.assertNotIn("far_end", learner)
        self.assertNotIn("cross_connect", learner)
        self.assertNotIn("far_end_window_seconds", learner)
        self.assertEqual(instructor, learner)

    def test_the_learners_entry_names_the_cross_connect_but_never_its_groups(self) -> None:
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)
        self.assertEqual(self.join("lab1", self.key2).status_code, 200)

        learner = self.entry_as("learner", self.key1)

        self.assertEqual(learner["state"], "link_up")
        self.assertEqual(learner["cross_connect"], "lab1")
        self.assertEqual(learner["far_end_window_seconds"], 45)
        self.assertNotIn("learner2", repr(learner))
        self.assertNotIn("static-lab", repr(learner))

    def test_the_instructors_entry_names_the_cross_connect(self) -> None:
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)

        instructor = self.entry_as("instructor", self.key1)

        self.assertEqual(instructor["state"], "link_up")
        self.assertEqual(instructor["cross_connect"], "lab1")
        self.assertEqual(instructor["far_end"], "down")

    def test_a_disabled_interface_names_its_cross_connect_for_a_learner_and_its_window(self) -> None:
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)
        self.assertEqual(self.client.post("/api/admin/cross-connects/members/disable",
                                          json=self.member(self.key1)).status_code, 200)

        learner = self.entry_as("learner", self.key1)

        self.assertEqual(learner["state"], "disabled")
        self.assertEqual(learner["cross_connect"], "lab1")
        self.assertEqual(learner["far_end_window_seconds"], 45)
        self.assertNotIn("far_end", learner)

    def test_the_broadcast_names_the_cross_connect_and_its_window_to_the_feed(self) -> None:
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)

        class Recorder:
            def __init__(self) -> None:
                self.sent: List[Dict[str, Any]] = []

            async def send_json(self, message: Dict[str, Any]) -> None:
                self.sent.append(message)

        socket = Recorder()
        feed = registry.feed(self.key1)
        asyncio.run(feed.add_subscriber(socket))  # type: ignore[arg-type]
        self.addCleanup(lambda: asyncio.run(feed.remove_subscriber(socket)))  # type: ignore[arg-type]

        asyncio.run(registry.broadcast_topology_update(self.key1))

        entry = socket.sent[0]["data"]["external_interfaces"][0]
        self.assertEqual(entry["cross_connect"], "lab1")
        self.assertEqual(entry["far_end_window_seconds"], 45)

    def test_a_disable_is_broadcast_after_it_is_made(self) -> None:
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)

        class Recorder:
            def __init__(self) -> None:
                self.sent: List[Dict[str, Any]] = []

            async def send_json(self, message: Dict[str, Any]) -> None:
                self.sent.append(message)

        learner_socket = Recorder()
        feed = registry.feed(self.key1)
        asyncio.run(feed.add_subscriber(learner_socket))  # type: ignore[arg-type]
        self.addCleanup(lambda: asyncio.run(feed.remove_subscriber(learner_socket)))  # type: ignore[arg-type]

        self.assertEqual(self.client.post("/api/admin/cross-connects/members/disable",
                                          json=self.member(self.key1)).status_code, 200)

        self.assertEqual(learner_socket.sent[-1]["data"]["external_interfaces"][0]["state"], "disabled")


@pytest.mark.unit
class ConnectWordsTests(CrossConnectCase):
    """The payloads and answers that name a connection use the connect and connected words."""

    def test_leaving_answers_connected_false(self) -> None:
        key = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", key).status_code, 200)

        response = self.disconnect("lab1", key)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["connected"])

    def test_a_preview_row_says_connecting_for_an_interface_about_to_connect(self) -> None:
        key = self.start_for("learner1", "ospf-lab")

        members = self.preview("lab1", key).json()["members"]

        self.assertEqual([(m["group"], m["connecting"]) for m in members], [("learner1", True)])


@pytest.mark.unit
class NotFoundTests(CrossConnectCase):
    """A route that names a Cross-connect, Lab or Uplink that does not exist answers 404 and changes nothing."""

    def setUp(self) -> None:
        super().setUp()
        self.key = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", self.key).status_code, 200)

    def test_every_route_naming_an_unknown_cross_connect_is_not_found(self) -> None:
        base = "/api/admin/cross-connects/nope"
        uplink = {"kind": "equipment", "far_end": "192.0.2.9", "vni": 4242}
        routes = [
            ("POST", f"{base}/members", {"members": [self.member(self.key)]}),
            ("PUT", f"{base}/members", {"members": [self.member(self.key)]}),
            ("POST", f"{base}/disconnect", self.member(self.key)),
            ("DELETE", base, None),
            ("POST", f"{base}/uplinks", uplink),
            ("DELETE", f"{base}/uplinks/4242", None),
            ("PUT", f"{base}/uplinks/4242/pass-dhcp-ra", {"pass_dhcp_ra": True}),
            ("PUT", f"{base}/hub", {"hub": True}),
            ("POST", f"{base}/uplinks/4242/disable", None),
            ("POST", f"{base}/uplinks/4242/enable", None),
        ]

        for method, path, body in routes:
            with self.subTest(route=f"{method} {path}"):
                response = self.client.request(method, path, json=body)

                self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(self.member_groups("lab1"), ["learner1"])
        self.assertEqual([c["name"] for c in self.listing()["cross_connects"]], ["lab1"])

    def test_a_path_name_with_a_newline_is_an_unknown_cross_connect(self) -> None:
        response = self.client.delete("/api/admin/cross-connects/lab1%0A")

        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(self.member_groups("lab1"), ["learner1"])

    def test_a_path_name_outside_the_grammar_answers_as_an_unknown_one_on_every_name_route(self) -> None:
        uplink = {"kind": "equipment", "far_end": "192.0.2.9", "vni": 4242}
        routes = [
            ("POST", "members", {"members": [self.member(self.key)]}),
            ("PUT", "members", {"members": [self.member(self.key)]}),
            ("POST", "disconnect", self.member(self.key)),
            ("DELETE", "", None),
            ("POST", "uplinks", uplink),
            ("DELETE", "uplinks/4242", None),
            ("PUT", "uplinks/4242/pass-dhcp-ra", {"pass_dhcp_ra": True}),
            ("PUT", "hub", {"hub": True}),
            ("POST", "uplinks/4242/disable", None),
            ("POST", "uplinks/4242/enable", None),
        ]

        for method, tail, body in routes:
            for bad in ("web%0A", "Upper", "-dash"):
                with self.subTest(route=f"{method} {bad}/{tail}"):
                    path = "/api/admin/cross-connects/{}/" + tail
                    unknown = self.client.request(method, path.format("nope").rstrip("/"), json=body)
                    invalid = self.client.request(method, path.format(bad).rstrip("/"), json=body)

                    self.assertEqual(invalid.status_code, unknown.status_code, invalid.text)
                    self.assertEqual(invalid.json()["detail"].replace(unquote(bad), "nope"), unknown.json()["detail"])
        self.assertEqual(self.member_groups("lab1"), ["learner1"])

    def test_a_cross_connect_with_no_uplink_is_not_found_on_every_uplink_route(self) -> None:
        base = "/api/admin/cross-connects/lab1/uplinks/4242"
        routes = [
            ("DELETE", base, None),
            ("PUT", f"{base}/pass-dhcp-ra", {"pass_dhcp_ra": True}),
            ("POST", f"{base}/disable", None),
            ("POST", f"{base}/enable", None),
        ]

        for method, path, body in routes:
            with self.subTest(route=f"{method} {path}"):
                self.assertEqual(self.client.request(method, path, json=body).status_code, 404)

    def test_a_member_route_for_a_lab_not_running_or_a_member_off_every_cross_connect_is_not_found(self) -> None:
        self.assertEqual(self.disconnect("lab1", self.key).status_code, 200)
        lone = self.member(self.key)
        gone = self.member("nope")

        for action in ("disable", "enable"):
            for label, body in (("off every Cross-connect", lone), ("Lab not running", gone)):
                with self.subTest(action=action, member=label):
                    response = self.client.post(f"/api/admin/cross-connects/members/{action}", json=body)

                    self.assertEqual(response.status_code, 404, response.text)
