"""Web-tier tests for a Cross-connect's Uplink: the Instructor's routes, each member's MTU, and the Uplink's lifetime.

The fixtures are those of ``test_web_cross_connects``: the test client over the
real app, each Lab a fake child over a fake Lab, and the root namespace's
``ip``, ``ovs-vsctl`` and firewall tools faked, so an Uplink makes the state a
real one would and no command runs. No keepalive, sampler or ring probe task
is started, so none outlives the test client's event loop; the keepalive is
tested in ``test_cross_connect_uplink_service``.
"""

import asyncio
import unittest
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import patch

import pytest

from mniplab.crossconnect.values import CrossConnectName
from mniplab.crossconnect import flows
from mniplab.errors import LinkError
from mniplab.tests.fakes import FakeClock, use_fresh_cross_connects
from mniplab.tests.test_web_cross_connects import CrossConnectCase
from mniplab.webserver import registry
from mniplab.webserver.config import settings


#: This server's Uplink address, set for every test that gives an Uplink.
OWN_ADDRESS = "192.0.2.1"


class UplinkCase(CrossConnectCase):
    """Cross-connects with no background task started, and no Uplink held over from an earlier test."""

    def setUp(self) -> None:
        super().setUp()
        use_fresh_cross_connects(self, background_tasks=False)  # no task outlives the test client's loop
        address = patch.object(settings, "uplink_address", OWN_ADDRESS)
        address.start()
        self.addCleanup(address.stop)

    def add_uplink(self, name: str = "lab1", far_end: str = "192.0.2.2", kind: str = "server",
                   vni: Any = 4242, port: Optional[Any] = None, mtu: Optional[Any] = None,
                   pass_dhcp_ra: Optional[Any] = None) -> Any:
        """Give a Cross-connect an Uplink, as the Instructor."""
        body: dict = {"kind": kind, "far_end": far_end, "vni": vni}
        if port is not None:
            body["port"] = port
        if mtu is not None:
            body["mtu"] = mtu
        if pass_dhcp_ra is not None:
            body["pass_dhcp_ra"] = pass_dhcp_ra
        return self.client.post(f"/api/admin/cross-connects/{name}/uplinks", json=body)

    def remove_uplink(self, name: str = "lab1", vni: int = 4242) -> Any:
        """Take a Cross-connect's Uplink off by its VNI, as the Instructor."""
        return self.client.delete(f"/api/admin/cross-connects/{name}/uplinks/{vni}")

    def sample(self) -> None:
        """Take one of the sampler's samples of every Uplink's counters, as the server does every 5 seconds."""
        asyncio.run(registry.cross_connects.sampler.sample())

    def toggle_pass_dhcp_ra(self, value: bool, name: str = "lab1", vni: int = 4242) -> Any:
        """Set whether an equipment Uplink passes DHCP and RA, as the Instructor."""
        return self.client.put(f"/api/admin/cross-connects/{name}/uplinks/{vni}/pass-dhcp-ra",
                               json={"pass_dhcp_ra": value})

    def filter_flows(self, name: str = "lab1") -> List[str]:
        """The DHCP and RA filter's flows on a Cross-connect's bridge, as Open vSwitch was given them."""
        cookie = f"cookie=0x{flows.filter_cookie(CrossConnectName(name)):x},"
        return [spec for spec in self.ovs.flows.get(f"xc-{name}", []) if spec.startswith(cookie)]

    def node_mtu(self, key: str) -> Optional[int]:
        """The MTU last set on a Lab's External Interface, at the Node's end, or None."""
        child = next(c for c in self.launcher.children if c.key == key)
        node = child.handle.net.external_interfaces[0].node
        issued = node.recorder.issued("ip link set r1-eth1 mtu ")
        return int(issued[-1].split()[-1]) if issued else None

    def uplink_listed(self, name: str = "lab1") -> Any:
        """The Uplink the listing shows for a Cross-connect, or None."""
        (entry,) = [c for c in self.listing()["cross_connects"] if c["name"] == name]
        return entry["uplinks"][0] if entry["uplinks"] else None

    def uplinks_listed(self, name: str = "lab1") -> List[Any]:
        """Every Uplink the listing shows for a Cross-connect, in the listing's order."""
        (entry,) = [c for c in self.listing()["cross_connects"] if c["name"] == name]
        return entry["uplinks"]


@pytest.mark.unit
class AddUplinkTests(UplinkCase):
    """Adding an Uplink makes the tunnel and clamps every member's MTU."""

    def setUp(self) -> None:
        super().setUp()
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)

    def test_a_server_uplink_clamps_its_members_to_1450_and_is_listed(self) -> None:
        added = self.add_uplink()

        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(added.json(), {"name": "lab1", "uplink": {
            "kind": "server", "far_end": "192.0.2.2", "vni": 4242, "port": 4789,
            "mtu": 1450, "far_end_state": "down", "last_heard_seconds": None,
            "far_end_window_seconds": 45, "disabled": False, "disabled_reason": None,
            "rstp_blocked": False, "pass_dhcp_ra": False, "snippets": None,
        }})
        self.assertIn("xu-4242", self.kernel.devices)
        self.assertEqual(self.node_mtu(self.key1), 1450)

    def test_an_optional_mtu_replaces_the_default_for_every_member(self) -> None:
        added = self.add_uplink(mtu=1390)

        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(added.json()["uplink"]["mtu"], 1390)
        self.assertEqual(self.node_mtu(self.key1), 1390)

    def test_the_port_defaults_to_4789_and_a_given_port_is_kept(self) -> None:
        self.assertEqual(self.add_uplink().json()["uplink"]["port"], 4789)
        self.assertEqual(self.remove_uplink().status_code, 200)

        self.assertEqual(self.add_uplink(port=14789).json()["uplink"]["port"], 14789)

    def test_the_listing_shows_the_far_end_state_and_this_servers_address(self) -> None:
        self.add_uplink()
        self.assertEqual(self.listing()["uplink_address"], OWN_ADDRESS)

        with patch("mniplab.crossconnect.flows.keepalive_count", return_value=2):
            self.sample()
            listing = self.listing()

        (entry,) = [c for c in listing["cross_connects"] if c["name"] == "lab1"]
        self.assertEqual(entry["uplinks"][0]["far_end_state"], "up")

    def test_a_second_uplink_to_the_same_far_end_is_refused_with_the_reason(self) -> None:
        self.assertEqual(self.add_uplink().status_code, 200)

        second = self.add_uplink(vni=4243, port=14789)

        self.assertEqual(second.status_code, 400, second.text)
        self.assertEqual(second.json()["detail"], "lab1 already has an Uplink to 192.0.2.2 (VNI 4242)")
        self.assertNotIn("xu-4243", self.kernel.devices)
        self.assertEqual([u["vni"] for u in self.uplinks_listed()], [4242])

    def test_a_vni_already_used_on_another_cross_connect_is_refused_and_leaves_nothing_on_the_host(self) -> None:
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab2", key2).status_code, 200)
        self.assertEqual(self.add_uplink().status_code, 200)
        devices = set(self.kernel.devices)
        ports = set(self.ovs.members("xc-lab2"))

        refused = self.add_uplink(name="lab2", far_end="192.0.2.9")

        self.assertEqual(refused.status_code, 400, refused.text)
        self.assertIn("VNI 4242 is already used by the Uplink on lab1", refused.json()["detail"])
        self.assertEqual(set(self.kernel.devices), devices)
        self.assertEqual(set(self.ovs.members("xc-lab2")), ports)
        self.assertIsNone(self.uplink_listed("lab2"))

        other_vni = self.add_uplink(name="lab2", far_end="192.0.2.2", vni=4243)
        self.assertEqual(other_vni.status_code, 200, other_vni.text)
        self.assertIn("xu-4243", self.kernel.devices)

    def test_the_listing_gives_a_list_of_uplinks_by_vni_and_the_single_uplink_routes_are_gone(self) -> None:
        self.assertEqual(self.add_uplink().status_code, 200)

        (entry,) = [c for c in self.listing()["cross_connects"] if c["name"] == "lab1"]
        old = [
            self.client.post("/api/admin/cross-connects/lab1/uplink", json={"kind": "server", "far_end": "192.0.2.2", "vni": 4244}),
            self.client.delete("/api/admin/cross-connects/lab1/uplink"),
            self.client.post("/api/admin/cross-connects/lab1/uplink/disable"),
        ]

        self.assertNotIn("uplink", entry)
        self.assertEqual([u["vni"] for u in entry["uplinks"]], [4242])
        self.assertEqual({r.status_code for r in old}, {404})

    def test_an_uplink_with_a_vni_the_cross_connect_does_not_hold_is_not_found_on_every_route(self) -> None:
        self.assertEqual(self.add_uplink().status_code, 200)

        responses = [
            self.remove_uplink(vni=4243),
            self.toggle_pass_dhcp_ra(True, vni=4243),
            self.client.post("/api/admin/cross-connects/lab1/uplinks/4243/disable"),
            self.client.post("/api/admin/cross-connects/lab1/uplinks/4243/enable"),
        ]

        self.assertEqual([r.status_code for r in responses], [404, 404, 404, 404])
        self.assertIsNotNone(self.uplink_listed())

    def test_refused_values_are_named_and_make_nothing(self) -> None:
        refusals = [
            ({"kind": "router", "far_end": "192.0.2.2", "vni": 4242}, "kind"),
            ({"kind": "server", "far_end": "not-an-address", "vni": 4242}, "not an IPv4 or IPv6 address"),
            ({"kind": "server", "far_end": "192.0.2.2", "vni": 0}, "VNI must be between 1 and 16777215"),
            ({"kind": "server", "far_end": "192.0.2.2", "vni": 16777216}, "VNI must be between 1 and 16777215"),
            ({"kind": "server", "far_end": "192.0.2.2", "vni": 4242, "port": 0}, "port must be between 1 and 65535"),
            ({"kind": "server", "far_end": "192.0.2.2", "vni": 4242, "port": 65536}, "port must be between 1 and 65535"),
            ({"kind": "server", "far_end": "192.0.2.2", "vni": 4242, "mtu": 1500}, "between 1280 and 1450"),
            ({"kind": "server", "far_end": "192.0.2.2", "vni": 4242, "mtu": 1279}, "between 1280 and 1450"),
            ({"kind": "server", "far_end": "2001:db8::2", "vni": 4242, "mtu": 1450}, "between 1280 and 1430"),
        ]

        for body, reason in refusals:
            with self.subTest(body=body):
                response = self.client.post("/api/admin/cross-connects/lab1/uplinks", json=body)

                self.assertEqual(response.status_code, 400, response.text)
                self.assertIn(reason, response.json()["detail"])
        self.assertIsNone(self.uplink_listed())
        self.assertNotIn("xu-4242", self.kernel.devices)

    def test_a_host_that_refuses_the_uplink_is_named_and_nothing_is_kept(self) -> None:
        with patch("mniplab.crossconnect.uplink.add_uplink", side_effect=LinkError("no vxlan")):
            response = self.add_uplink()

        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("Could not make the Uplink on lab1: no vxlan", response.json()["detail"])
        self.assertIsNone(self.uplink_listed())

    def test_a_member_whose_mtu_is_refused_is_undone_and_the_uplink_is_not_kept(self) -> None:
        handle = registry.lab(self.key1).handle

        def refuse_the_clamp(node: str, interface: str, mtu: int) -> None:
            if mtu != 1500:
                raise ValueError("the Node refused the MTU")

        with patch.object(handle, "set_external_mtu", side_effect=refuse_the_clamp):
            response = self.add_uplink()

        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("Could not set the MTU of r1/r1-eth1", response.json()["detail"])
        self.assertIsNone(self.uplink_listed())
        self.assertNotIn("xu-4242", self.kernel.devices)


@pytest.mark.unit
class UplinkAddressRequiredTests(UplinkCase):
    """*Add Uplink* is refused with its reason while this server has no Uplink address; a Cross-connect without one never needs it."""

    def setUp(self) -> None:
        super().setUp()
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)

    def test_add_uplink_is_refused_with_the_reason_and_makes_nothing(self) -> None:
        with patch.object(settings, "uplink_address", None):
            added = self.add_uplink()

        self.assertEqual(added.status_code, 400, added.text)
        self.assertEqual(added.json()["detail"], "Set this server's Uplink address in Server settings first")
        self.assertNotIn("xu-4242", self.kernel.devices)
        self.assertIsNone(self.uplink_listed())

    def test_the_same_add_goes_through_once_the_address_is_set(self) -> None:
        with patch.object(settings, "uplink_address", None):
            self.assertEqual(self.add_uplink().status_code, 400)

        with patch.object(settings, "uplink_address", OWN_ADDRESS):
            self.assertEqual(self.add_uplink().status_code, 200)
        self.assertEqual(self.uplink_listed()["far_end"], "192.0.2.2")


@pytest.mark.unit
class LaterJoinTests(UplinkCase):
    """An External Interface joined after the Uplink gets the Uplink's MTU, and a join that cannot be clamped is undone."""

    def setUp(self) -> None:
        super().setUp()
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)
        self.assertEqual(self.add_uplink().status_code, 200)

    def test_a_later_join_gets_the_clamped_mtu(self) -> None:
        joined = self.join("lab1", self.key2)

        self.assertEqual(joined.status_code, 200, joined.text)
        self.assertEqual(self.node_mtu(self.key2), 1450)

    def test_a_later_add_gets_the_clamped_mtu(self) -> None:
        added = self.add("lab1", [self.member(self.key2)])

        self.assertEqual(added.status_code, 200, added.text)
        self.assertEqual(self.node_mtu(self.key2), 1450)

    def test_a_join_whose_mtu_is_refused_is_undone_and_names_the_failure(self) -> None:
        handle = registry.lab(self.key2).handle

        with patch.object(handle, "set_external_mtu", side_effect=ValueError("the Node refused the MTU")):
            joined = self.join("lab1", self.key2)

        self.assertEqual(joined.status_code, 400, joined.text)
        self.assertIn("nothing was connected", joined.json()["detail"])
        self.assertFalse(self.joined_state("learner2"))
        self.assertEqual(self.member_groups("lab1"), ["learner1"])


@pytest.mark.unit
class EquipmentUplinkTests(UplinkCase):
    """An equipment Uplink carries the DHCP and RA filter and its device's snippets; the flag is set and toggled by the Instructor."""

    def setUp(self) -> None:
        super().setUp()
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)

    def test_the_instructor_toggles_the_flag_on_an_existing_uplink(self) -> None:
        self.assertEqual(self.add_uplink(kind="equipment").status_code, 200)

        lifted = self.toggle_pass_dhcp_ra(True)
        self.assertEqual(lifted.status_code, 200, lifted.text)
        self.assertEqual(lifted.json(), {"name": "lab1", "uplink": self.uplink_listed()})
        self.assertTrue(self.uplink_listed()["pass_dhcp_ra"])
        self.assertEqual(self.filter_flows(), [])

        reapplied = self.toggle_pass_dhcp_ra(False)
        self.assertEqual(reapplied.status_code, 200, reapplied.text)
        self.assertEqual(len(self.filter_flows()), 6)

    def test_the_flag_is_refused_on_a_server_uplink_with_the_reason(self) -> None:
        self.assertEqual(self.add_uplink().status_code, 200)

        toggled = self.toggle_pass_dhcp_ra(True)

        self.assertEqual(toggled.status_code, 400, toggled.text)
        self.assertIn("server Uplink", toggled.json()["detail"])

    def test_a_server_uplink_made_with_the_flag_is_refused_with_the_reason(self) -> None:
        response = self.add_uplink(pass_dhcp_ra=True)

        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("equipment Uplink", response.json()["detail"])
        self.assertIsNone(self.uplink_listed())

    def test_the_snippets_name_this_servers_uplink_address_as_the_remote_end(self) -> None:
        self.assertEqual(self.add_uplink(kind="equipment").status_code, 200)

        with patch.object(settings, "uplink_address", "198.51.100.7"):
            uplink = self.uplink_listed()

        self.assertIn("198.51.100.7", uplink["snippets"][0]["text"])


@pytest.mark.unit
class RemoveUplinkTests(UplinkCase):
    """Removing an Uplink cuts the far end off and returns every member to 1500, and the Cross-connect stays."""

    def setUp(self) -> None:
        super().setUp()
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)
        self.assertEqual(self.join("lab1", self.key2).status_code, 200)
        self.assertEqual(self.add_uplink().status_code, 200)

    def test_removing_returns_each_member_to_1500_and_keeps_the_cross_connect(self) -> None:
        removed = self.remove_uplink()

        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(removed.json(), {"name": "lab1", "uplink": None})
        self.assertEqual(self.node_mtu(self.key1), 1500)
        self.assertEqual(self.node_mtu(self.key2), 1500)
        self.assertNotIn("xu-4242", self.kernel.devices)
        self.assertIsNone(self.uplink_listed())
        self.assertEqual(self.member_groups("lab1"), ["learner1", "learner2"])

    def test_removing_the_cross_connect_takes_its_uplink_off_first(self) -> None:
        removed = self.remove("lab1")

        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertNotIn("xu-4242", self.kernel.devices)
        self.assertEqual(self.listing()["cross_connects"], [])

    def test_a_host_that_will_not_let_go_keeps_the_uplink_and_every_member(self) -> None:
        with patch("mniplab.crossconnect.uplink.remove_uplink", side_effect=LinkError("device busy")):
            removed = self.remove("lab1")

        self.assertEqual(removed.status_code, 400, removed.text)
        self.assertIn("Could not remove the Uplink from lab1", removed.json()["detail"])
        self.assertEqual(self.member_groups("lab1"), ["learner1", "learner2"])
        self.assertEqual(self.uplink_listed()["far_end"], "192.0.2.2")


@pytest.mark.unit
class DisableUplinkWebTests(UplinkCase):
    """Disable and Enable on an Uplink: its device goes down and up, and nothing else about it changes."""

    def setUp(self) -> None:
        super().setUp()
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)
        self.assertEqual(self.add_uplink().status_code, 200)

    def disable(self, name: str = "lab1", vni: int = 4242) -> Any:
        """Disable an Uplink as the Instructor."""
        return self.client.post(f"/api/admin/cross-connects/{name}/uplinks/{vni}/disable")

    def enable(self, name: str = "lab1", vni: int = 4242) -> Any:
        """Enable an Uplink as the Instructor."""
        return self.client.post(f"/api/admin/cross-connects/{name}/uplinks/{vni}/enable")

    def test_a_host_that_will_not_take_the_device_down_is_named_and_the_uplink_stays_enabled(self) -> None:
        with patch("mniplab.crossconnect.bridge.set_link_up", side_effect=LinkError("no device")):
            refused = self.disable()

        self.assertEqual(refused.status_code, 400, refused.text)
        self.assertIn("Could not disable the Uplink on lab1: no device", refused.json()["detail"])
        self.assertFalse(self.uplink_listed()["disabled"])


@pytest.mark.unit
class FarEndDuplicateWebTests(UplinkCase):
    """A far end seen using a member's address is a duplicate naming the member's Group and the far end, while its counts keep growing.

    The counting flows are faked: ``hits`` holds each Cross-connect's packet
    count per address, as the host's flows would report it.

    Attributes:
        hits: Each Cross-connect's packet count per address, as the counting flows report.
    """

    def setUp(self) -> None:
        super().setUp()
        self.hits: Dict[str, Dict[str, int]] = {}
        self.clock = FakeClock(1000.0)
        use_fresh_cross_connects(self, clock=self.clock, background_tasks=False)
        for patcher in (
            patch(
                "mniplab.crossconnect.flows.address_counts",
                side_effect=lambda name, vni: dict(self.hits.get(name, {})),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)

    def duplicates_listed(self, name: str = "lab1") -> List[Any]:
        """The duplicates the listing gives a Cross-connect."""
        (entry,) = [c for c in self.listing()["cross_connects"] if c["name"] == name]
        return entry["duplicates"]

    def test_a_far_end_using_a_member_address_is_a_duplicate_naming_the_group_and_the_far_end(self) -> None:
        self.assertEqual(self.add_uplink().status_code, 200)

        self.hits = {"lab1": {"10.77.0.1": 4}}
        self.sample()

        self.assertEqual(self.duplicates_listed(), [{
            "kind": "address", "value": "10.77.0.1", "members": ["learner1"],
            "source": "far_end", "far_end": "192.0.2.2", "vni": 4242,
        }])


@pytest.mark.unit
class HubUplinksTests(UplinkCase):
    """A Cross-connect holds several Uplinks, each with its own state, and the others carry on when one goes."""

    def setUp(self) -> None:
        super().setUp()
        self.clock = FakeClock(1000.0)
        use_fresh_cross_connects(self, clock=self.clock, background_tasks=False, ring_confirm_seconds=0.01)
        self.accepted: Dict[int, int] = {}
        self.hits: Dict[int, Dict[str, int]] = {}
        self.returned = 0
        for patcher in (
            patch("mniplab.crossconnect.uplink.rx_packets", return_value=0),
            patch("mniplab.crossconnect.flows.keepalive_count", side_effect=lambda name, vni: self.accepted.get(vni, 0)),
            patch("mniplab.crossconnect.flows.address_counts", side_effect=lambda name, vni: dict(self.hits.get(vni, {}))),
            patch("mniplab.crossconnect.flows.ring_return_count", side_effect=lambda name, skip=(): self.returned),
            patch("mniplab.crossconnect.stp.uplink_blocked", return_value=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)

    def add_three(self) -> None:
        """Give lab1 Uplinks to three far ends, added out of VNI order."""
        for vni, far_end in ((103, "192.0.2.13"), (101, "192.0.2.11"), (102, "192.0.2.12")):
            self.assertEqual(self.add_uplink(far_end=far_end, vni=vni).status_code, 200)

    def by_vni(self, vni: int) -> Any:
        """The listing of one Uplink of lab1."""
        return next(u for u in self.uplinks_listed() if u["vni"] == vni)

    def member_far_end(self) -> str:
        """The far end state the listing gives the one member of lab1."""
        (entry,) = [c for c in self.listing()["cross_connects"] if c["name"] == "lab1"]
        return entry["members"][0]["far_end"]

    def test_two_and_three_uplinks_are_listed_sorted_by_vni_each_with_its_device(self) -> None:
        self.assertEqual(self.add_uplink(far_end="192.0.2.12", vni=102).status_code, 200)
        self.assertEqual(self.add_uplink(far_end="192.0.2.11", vni=101).status_code, 200)
        self.assertEqual([u["vni"] for u in self.uplinks_listed()], [101, 102])

        self.assertEqual(self.add_uplink(far_end="192.0.2.13", vni=103).status_code, 200)

        self.assertEqual([u["far_end"] for u in self.uplinks_listed()], ["192.0.2.11", "192.0.2.12", "192.0.2.13"])
        for vni in (101, 102, 103):
            self.assertIn(f"xu-{vni}", self.kernel.devices)
        self.assertEqual(self.node_mtu(self.key1), 1450)

    def test_a_far_end_the_cross_connect_reaches_is_refused_whatever_its_port_but_another_cross_connect_may_use_it(self) -> None:
        self.add_three()
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab2", key2).status_code, 200)

        again = self.add_uplink(far_end="192.0.2.12", vni=104, port=14789)
        elsewhere = self.add_uplink(name="lab2", far_end="192.0.2.12", vni=104)

        self.assertEqual(again.status_code, 400, again.text)
        self.assertEqual(again.json()["detail"], "lab1 already has an Uplink to 192.0.2.12 (VNI 102)")
        self.assertEqual(elsewhere.status_code, 200, elsewhere.text)
        self.assertEqual(len(self.uplinks_listed()), 3)

    def test_a_vni_used_by_another_uplink_of_the_same_cross_connect_is_refused(self) -> None:
        self.add_three()

        refused = self.add_uplink(far_end="192.0.2.99", vni=102)

        self.assertEqual(refused.status_code, 400, refused.text)
        self.assertIn("VNI 102 is already used by the Uplink on lab1", refused.json()["detail"])

    def test_disable_enable_and_remove_of_one_uplink_leave_the_others_listed_as_they_were(self) -> None:
        self.add_three()
        base = "/api/admin/cross-connects/lab1/uplinks"

        self.assertEqual(self.client.post(f"{base}/102/disable").status_code, 200)
        self.assertEqual([u["disabled"] for u in self.uplinks_listed()], [False, True, False])
        self.assertIn("xu-101", self.kernel.up)
        self.assertNotIn("xu-102", self.kernel.up)

        self.assertEqual(self.client.post(f"{base}/102/enable").status_code, 200)
        self.assertEqual([u["disabled"] for u in self.uplinks_listed()], [False, False, False])

        self.assertEqual(self.remove_uplink(vni=102).status_code, 200)
        self.assertEqual([u["vni"] for u in self.uplinks_listed()], [101, 103])
        self.assertNotIn("xu-102", self.kernel.devices)
        self.assertIn("xu-101", self.kernel.devices)
        self.assertIn("xu-103", self.kernel.devices)

    def test_members_keep_the_uplink_mtu_until_the_last_uplink_goes(self) -> None:
        self.add_three()

        self.remove_uplink(vni=101)
        self.remove_uplink(vni=102)
        self.assertEqual(self.node_mtu(self.key1), 1450)

        self.remove_uplink(vni=103)
        self.assertEqual(self.node_mtu(self.key1), 1500)

    def test_a_1430_uplink_beside_a_1450_one_sets_every_member_to_1430_and_a_later_join_gets_it(self) -> None:
        self.assertEqual(self.add_uplink(vni=101, far_end="192.0.2.11").status_code, 200)

        self.assertEqual(self.add_uplink(vni=102, far_end="2001:db8::2").status_code, 200)

        self.assertEqual(self.node_mtu(self.key1), 1430)
        key2 = self.start_for("learner2", "static-lab")
        self.assertEqual(self.join("lab1", key2).status_code, 200)
        self.assertEqual(self.node_mtu(key2), 1430)

    def test_a_far_end_duplicate_is_reported_on_the_uplink_it_was_seen_beyond(self) -> None:
        self.add_three()

        self.hits = {102: {"10.77.0.1": 3}}
        self.sample()

        (entry,) = [c for c in self.listing()["cross_connects"] if c["name"] == "lab1"]
        self.assertEqual([(d["far_end"], d["vni"]) for d in entry["duplicates"]], [("192.0.2.12", 102)])

    def ring_tick(self) -> None:
        """Take one of the ring probe's ticks, as the server does every 2 seconds."""
        asyncio.run(registry.cross_connects.ring_guard.tick())


@pytest.mark.unit
class HubMarkWebTests(UplinkCase):
    """The Instructor marks a Cross-connect as this server's hub, and its bridge takes hub priority."""

    def setUp(self) -> None:
        super().setUp()
        self.key1 = self.start_for("learner1", "ospf-lab")
        self.assertEqual(self.join("lab1", self.key1).status_code, 200)

    def mark(self, hub: bool, name: str = "lab1") -> Any:
        """Mark a Cross-connect as the hub, or clear the mark, as the Instructor."""
        return self.client.put(f"/api/admin/cross-connects/{name}/hub", json={"hub": hub})

    def listed_hub(self) -> bool:
        (entry,) = [c for c in self.listing()["cross_connects"] if c["name"] == "lab1"]
        return entry["hub"]

    def test_rstp_off_is_refused(self) -> None:
        with patch.object(settings, "crossconnect_rstp", False):
            self.assertEqual(self.mark(True).status_code, 400)


if __name__ == "__main__":
    unittest.main()
