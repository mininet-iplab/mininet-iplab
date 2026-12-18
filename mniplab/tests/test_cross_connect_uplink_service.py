"""Unit tests for the Cross-connect service's Uplink lifetime: its keepalive, and its teardown on shutdown and drop.

The service runs on a real event loop, with fake Labs whose handles record the
MTU and join calls, and with the host's Uplink plumbing replaced by recorders.
The keepalive is a real task on a short interval, sending to a recorder, so
the tests see when it starts, how often it sends, and that it stops.
"""

import asyncio
import threading
import unittest
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, cast
from unittest.mock import patch

import pytest

from mniplab.crossconnect.values import CrossConnectName, Vni
from mniplab.errors import LinkError
from mniplab.tests.fakes import FakeClock, FakeCrossConnectHost, join_cross_connect
from mniplab.webserver.config import settings
from mniplab.webserver.cross_connect import CrossConnectService, Member


#: This server's Uplink address, set for every service test that gives an Uplink.
SERVER_ADDRESS = "198.51.100.1"


class FakeHandle:
    """A Lab handle that records the External Interface calls the service makes.

    Attributes:
        address: The External Interface's address, with its prefix length.
        mtus: Each MTU set on the Interface, in order.
        joined: Whether the Interface is joined to a Cross-connect.
        cross_connect: The Cross-connect the Interface is joined to, or None.
        rstp: The ``rstp`` its last join was given, or None before one.
        asns: The Autonomous Systems the Lab's Routers run BGP in.
    """

    def __init__(self, address: str) -> None:
        self.address = address
        self.mtus: List[int] = []
        self.joined = False
        self.cross_connect: Optional[str] = None
        self.rstp: Optional[bool] = None
        self.carrier: List[bool] = []
        self.asns: List[int] = []
        self.refuse_mtu = False

    def external_interfaces(self) -> List[Dict[str, Any]]:
        return [{"node": "r1", "interface": "r1-eth1", "addresses": [self.address],
                 "asns": list(self.asns), "joined": self.joined}]

    def join_cross_connect(self, node: str, interface: str, name: str, rstp: bool = True) -> Dict[str, Any]:
        self.rstp = rstp
        self.joined = True
        self.cross_connect = name
        return {}

    def leave_cross_connect(self, node: str, interface: str) -> Dict[str, Any]:
        self.joined = False
        self.cross_connect = None
        return {}

    def set_external_mtu(self, node: str, interface: str, mtu: int) -> None:
        if self.refuse_mtu:
            raise ValueError("refused")
        self.mtus.append(mtu)

    def set_external_carrier(self, node: str, interface: str, up: bool) -> Dict[str, Any]:
        self.carrier.append(up)
        return {}


class FakeLabs:
    """The manager's table of running Labs, by key."""

    def __init__(self, keys: List[str]) -> None:
        self.running = {key: SimpleNamespace(key=key, group=f"group-{key}", example="ex") for key in keys}
        self.handles = {key: FakeHandle(f"10.77.0.{index}/24")
                        for index, key in enumerate(keys, start=1)}

    def get(self, key: str) -> Optional[SimpleNamespace]:
        return self.running.get(key)

    def labs(self) -> List[SimpleNamespace]:
        return list(self.running.values())

    async def run(self, key: str, fn: Callable[[Any], Any], broadcast_topology: bool = False) -> Any:
        return fn(self.handles[key])


class ServiceCase(unittest.IsolatedAsyncioTestCase):
    """A service over two running Labs, with the host's Uplink plumbing an in-memory fake.

    Attributes:
        labs: The fake Labs.
        host: The fake host the service reaches the Host machine through; it records what the
            service asked of it and answers the reads from its knobs.
        service: The service under test, its keepalive sending to ``host``.
    """

    #: What :meth:`use_service` builds the service with unless a test says otherwise: intervals short enough to see tasks tick.
    service_options: Dict[str, Any] = {}

    async def asyncSetUp(self) -> None:
        self.labs = FakeLabs(["k1", "k2", "k3", "k4"])
        self.host = FakeCrossConnectHost()
        self.use_service()
        address = patch.object(settings, "uplink_address", SERVER_ADDRESS)
        address.start()
        self.addCleanup(address.stop)

    def use_service(self, **options: Any) -> None:
        """Replace the service under test with one built with these options, over the same Labs and host.

        Call before the test gives it any Cross-connect: the new service holds none.

        Args:
            **options: Constructor arguments of the service, over the class's ``service_options`` and the short intervals.
        """
        settings_ = {"keepalive_interval": 0.01, "ring_probe_interval": 0.01, "ring_confirm_seconds": 0.01,
                     **self.service_options, **options}
        self.service = CrossConnectService(
            labs=cast(Any, self.labs), run=self.labs.run, group_names=lambda: [], host=cast(Any, self.host),
            **settings_,
        )

    async def join_both(self, name: str = "lab1", keys: Tuple[str, str] = ("k1", "k2")) -> None:
        await join_cross_connect(self.service, name, keys[0], "r1", "r1-eth1")
        await join_cross_connect(self.service, name, keys[1], "r1", "r1-eth1")

    def keepalives(self) -> Dict[Vni, Any]:
        """Return the keepalive task of every Uplink that has one running, by VNI."""
        return dict(self.service.keepalives)

    async def settle(self, seconds: float = 0.05) -> None:
        await asyncio.sleep(seconds)

    async def listed_entry(self, name: str = "lab1") -> Dict[str, Any]:
        """Return a Cross-connect as the listing shows it."""
        (entry,) = [c for c in (await self.service.list_cross_connects())["cross_connects"] if c["name"] == name]
        return entry

    async def listed_uplink(self, name: str = "lab1") -> Dict[str, Any]:
        """Return a Cross-connect's Uplink as the listing shows it."""
        (entry,) = [c for c in (await self.service.list_cross_connects())["cross_connects"] if c["name"] == name]
        return entry["uplinks"][0]

    async def listed_member_row(self, name: str, key: str) -> Dict[str, Any]:
        """Return one member of a Cross-connect as the listing shows it."""
        (entry,) = [c for c in (await self.service.list_cross_connects())["cross_connects"] if c["name"] == name]
        (row,) = [m for m in entry["members"] if m["key"] == key]
        return row

    async def listed_member(self, name: str, key: str) -> str:
        """Return a member's far end state, up or down, as the listing shows it."""
        return (await self.listed_member_row(name, key))["far_end"]


@pytest.mark.unit
class KeepaliveTests(ServiceCase):
    """An Uplink's keepalive runs on its interval from the add until the Uplink goes."""

    async def test_the_keepalive_sends_to_the_far_end_port_while_the_uplink_exists(self) -> None:
        await self.join_both()

        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.settle()

        self.assertGreaterEqual(len(self.host.sent), 2)
        self.assertEqual(set(self.host.sent), {"lab1"})

    async def test_a_server_uplink_keepalive_sends_the_frame_and_no_datagram(self) -> None:
        await self.join_both()

        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.settle()

        self.assertGreaterEqual(len(self.host.sent), 2)
        self.assertEqual(self.host.datagrams, [])

    async def test_an_equipment_keepalive_sends_the_datagram_to_the_far_end_port_and_no_frame(self) -> None:
        await self.join_both()

        await self.service.add_uplink("lab1", "equipment", "192.0.2.2", 4242, port=4790)
        await self.settle()

        self.assertGreaterEqual(len(self.host.datagrams), 2)
        self.assertEqual(set(self.host.datagrams), {("192.0.2.2", 4790)})
        self.assertEqual(self.host.sent, [])

    async def test_the_keepalive_stops_when_the_uplink_is_removed(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.settle()

        await self.service.remove_uplink("lab1", 4242)
        sent_at_removal = len(self.host.sent)
        await self.settle()

        self.assertEqual(len(self.host.sent), sent_at_removal)
        self.assertEqual(self.keepalives(), {})

    async def test_no_keepalive_runs_for_a_cross_connect_without_an_uplink(self) -> None:
        await self.join_both()

        await self.settle()

        self.assertEqual(self.host.sent, [])
        self.assertEqual(self.keepalives(), {})


@pytest.mark.unit
class RingProbeTests(ServiceCase):
    """The service wires the ring guard to its Uplinks: its probes, its cut in the listing, and the Instructor's changes during a wait.

    The guard's own rules are tested on the guard alone, in ``test_cross_connect_ring_guard``.
    """

    async def hub(self) -> None:
        """Give lab1 two server Uplinks, 4243 the newer."""
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.add_uplink("lab1", "server", "192.0.2.3", 4243)

    async def uplinks_listed(self) -> Dict[int, Dict[str, Any]]:
        (entry,) = [c for c in (await self.service.list_cross_connects())["cross_connects"] if c["name"] == "lab1"]
        return {u["vni"]: u for u in entry["uplinks"]}

    async def tick(self, count: int, confirm: Optional[int] = None) -> None:
        """Take one ring tick by hand, the probes returned so far being ``count``.

        ``confirm`` is the count the confirmation read finds, when growth leads to one.
        """
        self.host.ring_returns["lab1"] = count if confirm is None else [count, confirm]
        await self.service.ring_guard.tick()

    async def test_the_probe_goes_out_on_its_timer_into_each_enabled_uplink_only(self) -> None:
        await self.hub()
        await self.service.set_uplink_enabled("lab1", 4243, False)
        self.host.ring_probes.clear()

        await self.settle()

        self.assertGreaterEqual(len(self.host.ring_probes), 2)
        self.assertEqual(set(self.host.ring_probes), {("lab1", "xu-4242")})

    async def test_the_flows_follow_the_set_of_uplinks_and_go_with_the_last(self) -> None:
        await self.hub()

        self.assertEqual(self.host.ring_flows, [("lab1", ["xu-4242"]), ("lab1", ["xu-4242", "xu-4243"])])

        await self.service.remove_uplink("lab1", 4242)
        await self.service.remove_uplink("lab1", 4243)

        self.assertEqual(self.host.ring_flows[2:], [("lab1", ["xu-4243"]), ("lab1", [])])

    async def test_disabling_an_uplink_leaves_the_flows_as_they_are(self) -> None:
        await self.hub()
        flows = len(self.host.ring_flows)

        await self.service.set_uplink_enabled("lab1", 4243, False)

        self.assertEqual(len(self.host.ring_flows), flows)

    async def test_a_growing_return_count_disables_only_the_newest_enabled_uplink_and_marks_it(self) -> None:
        await self.hub()
        await self.settle()
        self.assertEqual(self.host.downs, [])

        self.host.ring_returns["lab1"] = [1, 2]
        await self.settle()

        self.assertEqual(self.host.downs, [("xu-4243", False)])
        listed = await self.uplinks_listed()
        self.assertEqual((listed[4243]["disabled"], listed[4243]["disabled_reason"]), (True, "ring found"))
        self.assertEqual((listed[4242]["disabled"], listed[4242]["disabled_reason"]), (False, None))

    async def test_it_does_not_enable_the_uplink_again_by_itself_nor_disable_a_second_for_the_same_count(self) -> None:
        await self.hub()
        self.host.ring_returns["lab1"] = [1, 2]

        await self.settle(0.1)

        self.assertEqual(self.host.downs, [("xu-4243", False)])

    async def test_a_second_ring_disables_the_next_newest_enabled_uplink(self) -> None:
        await self.hub()
        self.host.ring_returns["lab1"] = [1, 2]
        await self.settle()

        self.host.ring_returns["lab1"] = [3, 4]
        await self.settle()

        self.assertEqual(self.host.downs, [("xu-4243", False), ("xu-4242", False)])

    async def test_a_cross_connect_with_one_uplink_never_disables_it(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        self.host.ring_returns["lab1"] = [3, 4]
        await self.settle()

        self.assertEqual(self.host.downs, [])

    async def test_the_enabled_uplink_changed_last_is_the_newest_not_the_last_added(self) -> None:
        self.use_service(background_tasks=False)
        await self.hub()
        await self.service.set_uplink_enabled("lab1", 4242, False)
        await self.service.set_uplink_enabled("lab1", 4242, True)
        self.host.downs.clear()

        await self.tick(1)
        await self.tick(2, 3)

        self.assertEqual(self.host.downs, [("xu-4242", False)])

    async def test_an_instructor_disable_or_enable_restarts_the_run_and_makes_the_next_good_read_the_baseline(self) -> None:
        self.use_service(background_tasks=False, ring_fresh_seconds=0.0)
        await self.hub()
        await self.tick(3)
        await self.tick(4)

        await self.service.set_uplink_enabled("lab1", 4242, False)
        await self.service.set_uplink_enabled("lab1", 4242, True)
        self.host.downs.clear()
        await self.tick(9, 10)

        self.assertEqual(self.host.downs, [])

    async def test_enabling_an_uplink_clears_the_reason(self) -> None:
        await self.hub()
        self.host.ring_returns["lab1"] = [1, 2]
        await self.settle()

        enabled = await self.service.set_uplink_enabled("lab1", 4243, True)

        self.assertFalse(enabled["uplink"]["disabled"])
        self.assertIsNone(enabled["uplink"]["disabled_reason"])

    async def test_an_uplink_the_instructor_disabled_has_no_reason(self) -> None:
        await self.hub()

        disabled = await self.service.set_uplink_enabled("lab1", 4243, False)

        self.assertTrue(disabled["uplink"]["disabled"])
        self.assertIsNone(disabled["uplink"]["disabled_reason"])

    async def test_a_removed_uplink_forgets_its_reason(self) -> None:
        await self.hub()
        self.host.ring_returns["lab1"] = [1, 2]
        await self.settle()
        await self.service.remove_uplink("lab1", 4243)
        self.host.ring_returns["lab1"] = 0

        await self.service.add_uplink("lab1", "server", "192.0.2.3", 4243)

        self.assertIsNone((await self.uplinks_listed())[4243]["disabled_reason"])

    async def test_a_removed_cross_connect_keeps_no_run(self) -> None:
        await self.hub()
        await self.service.remove_uplink("lab1", 4242)
        await self.service.remove_uplink("lab1", 4243)

        self.assertEqual(self.host.ring_flows[-1], ("lab1", []))

    async def test_the_confirm_round_goes_into_the_enabled_uplinks_of_that_cross_connect_only(self) -> None:
        self.use_service(background_tasks=False)
        await self.hub()
        await self.join_both("lab2", ("k3", "k4"))
        await self.service.add_uplink("lab2", "server", "192.0.2.4", 4244)
        await self.service.set_uplink_enabled("lab1", 4242, False)
        await self.service.set_uplink_enabled("lab1", 4242, True)
        await self.service.set_uplink_enabled("lab1", 4243, False)
        await self.service.set_uplink_enabled("lab1", 4243, True)
        await self.tick(0)
        self.host.ring_returns["lab1"] = [1, 1]
        self.host.ring_probes.clear()

        await self.service.ring_guard.tick()

        self.assertEqual(sorted(p for p in self.host.ring_probes if p[0] == "lab1"),
                         [("lab1", "xu-4242"), ("lab1", "xu-4243")])

    async def test_an_instructor_disabling_the_candidate_during_the_wait_leaves_nothing_more_to_cut(self) -> None:
        self.use_service(background_tasks=False, ring_confirm_seconds=0.2)
        await self.hub()
        await self.tick(0)
        self.host.ring_returns["lab1"] = [1, 2]

        task = asyncio.create_task(self.service.ring_guard.tick())
        await asyncio.sleep(0.05)
        await self.service.set_uplink_enabled("lab1", 4243, False)
        await task

        self.assertEqual(self.host.downs, [("xu-4243", False)])
        listed = await self.uplinks_listed()
        self.assertIsNone(listed[4243]["disabled_reason"])
        self.assertFalse(listed[4242]["disabled"])

    async def test_an_instructor_removing_the_candidate_during_the_wait_cuts_nothing(self) -> None:
        self.use_service(background_tasks=False, ring_confirm_seconds=0.2)
        await self.hub()
        await self.tick(0)
        self.host.ring_returns["lab1"] = [1, 2]

        task = asyncio.create_task(self.service.ring_guard.tick())
        await asyncio.sleep(0.05)
        await self.service.remove_uplink("lab1", 4243)
        await task

        self.assertEqual([down for down in self.host.downs if not down[1]], [])

    async def test_an_api_call_during_the_wait_is_not_blocked_until_it_ends(self) -> None:
        self.use_service(background_tasks=False, ring_confirm_seconds=0.5)
        await self.hub()
        await self.tick(0)
        self.host.ring_returns["lab1"] = [1, 1]

        task = asyncio.create_task(self.service.ring_guard.tick())
        await asyncio.sleep(0.05)
        await asyncio.wait_for(self.service.list_cross_connects(), 0.2)
        await asyncio.wait_for(self.service.set_uplink_enabled("lab1", 4242, False), 0.2)
        self.assertFalse(task.done())
        await task


@pytest.mark.unit
class RstpServiceTests(ServiceCase):
    """The ring probe leaves out Uplinks RSTP is blocking, and the service hands the RSTP setting to the host."""

    service_options = {"background_tasks": False}

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.counted_with: List[List[str]] = []
        self.per_port = {"xu-4242": 0, "xu-4243": 0}

        def read(name: str, skip: Sequence[str] = ()) -> int:
            self.counted_with.append(list(skip))
            return sum(count for device, count in self.per_port.items() if device not in skip)

        patcher = patch.object(self.host, "ring_return_count", side_effect=read)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def hub(self) -> None:
        """Give lab1 two server Uplinks, 4243 the newer."""
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.add_uplink("lab1", "server", "192.0.2.3", 4243)

    async def test_growth_only_on_a_blocked_uplink_disables_nothing(self) -> None:
        self.use_service(background_tasks=False, ring_fresh_seconds=0.0)
        await self.hub()
        self.host.blocked = {"xu-4242"}

        for count in (0, 1, 2, 3, 4):
            self.per_port["xu-4242"] = count
            await self.service.ring_guard.tick()

        self.assertEqual(self.host.downs, [])
        self.assertEqual(self.counted_with[-1], ["xu-4242"])

    async def test_a_spare_that_takes_over_brings_in_no_probes_from_while_it_was_blocked(self) -> None:
        # The counters only grow: the spare took its own probes back from round the ring the whole time.
        self.use_service(background_tasks=False, ring_fresh_seconds=3600.0)
        await self.hub()
        self.host.blocked = {"xu-4243"}
        for count in (0, 5, 10):
            self.per_port["xu-4243"] = count
            await self.service.ring_guard.tick()

        self.host.blocked = set()  # the path in use went quiet; the spare forwards now
        await self.service.ring_guard.tick()
        await self.service.ring_guard.tick()

        self.assertEqual(self.host.downs, [])
        self.per_port["xu-4243"] = 11  # a probe that comes back after that is a ring again
        self.probes_return_on_4243()
        await self.service.ring_guard.tick()
        self.assertEqual(self.host.downs, [("xu-4243", False)])

    async def test_growth_on_an_unblocked_uplink_disables_as_before(self) -> None:
        await self.hub()
        self.host.blocked = {"xu-4242"}

        await self.service.ring_guard.tick()
        self.per_port["xu-4243"] = 1
        self.probes_return_on_4243()
        await self.service.ring_guard.tick()

        self.assertEqual(self.host.downs, [("xu-4243", False)])

    async def test_a_ring_through_another_uplink_never_cuts_the_blocked_spare(self) -> None:
        # The spare is the newest Uplink, but RSTP has already broken any ring through it.
        await self.hub()
        self.host.blocked = {"xu-4243"}

        await self.service.ring_guard.tick()
        self.probes_return_on("xu-4242")
        for _ in range(4):
            await self.service.ring_guard.tick()

        self.assertNotIn(("xu-4243", False), self.host.downs)
        self.assertEqual(self.host.downs, [("xu-4242", False)])

    async def test_a_candidate_rstp_blocks_during_the_wait_is_not_cut(self) -> None:
        self.use_service(background_tasks=False, ring_confirm_seconds=0.2)
        await self.hub()
        await self.service.ring_guard.tick()
        self.per_port["xu-4243"] = 5

        task = asyncio.create_task(self.service.ring_guard.tick())
        await asyncio.sleep(0.05)
        self.host.blocked = {"xu-4243"}  # RSTP took the port while the cut waited
        await task

        self.assertEqual(self.host.downs, [])

    def probes_return_on_4243(self) -> None:
        """Make each ring probe sent from now on come back through the Uplink 4243, as in a ring."""
        self.probes_return_on("xu-4243")

    def probes_return_on(self, device: str) -> None:
        """Make each ring probe sent from now on come back through ``device``, as in a ring."""
        def send(name: str, sent_on: str, mac: bytes) -> None:
            self.per_port[device] += 1
        sender = patch.object(self.host, "send_ring_probe", side_effect=send)
        sender.start()
        self.addCleanup(sender.stop)

    async def test_with_rstp_off_no_port_state_is_read_and_nothing_is_left_out(self) -> None:
        await self.hub()
        self.host.blocked = {"xu-4242"}

        with patch.object(settings, "crossconnect_rstp", False):
            await self.service.ring_guard.tick()

        self.assertEqual(self.counted_with[-1], [])

    async def test_an_equipment_uplink_is_never_read_for_a_blocked_port(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.add_uplink("lab1", "equipment", "192.0.2.3", 4243)
        self.host.blocked = {"xu-4242", "xu-4243"}

        await self.service.ring_guard.tick()

        self.assertEqual(self.counted_with[-1], ["xu-4242"])

    async def test_the_listing_marks_a_blocked_server_uplink_and_the_cross_connect_runs_rstp(self) -> None:
        await self.hub()
        self.host.blocked = {"xu-4242"}

        await self.service.ring_guard.tick()

        (entry,) = [c for c in (await self.service.list_cross_connects())["cross_connects"] if c["name"] == "lab1"]
        self.assertTrue(entry["rstp"])
        self.assertEqual({u["vni"]: u["rstp_blocked"] for u in entry["uplinks"]}, {4242: True, 4243: False})

        self.host.blocked = set()
        await self.service.ring_guard.tick()

        (entry,) = [c for c in (await self.service.list_cross_connects())["cross_connects"] if c["name"] == "lab1"]
        self.assertEqual([u["rstp_blocked"] for u in entry["uplinks"]], [False, False])

    async def test_an_equipment_uplink_and_a_bridge_without_rstp_list_no_spare(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "equipment", "192.0.2.3", 4243)
        self.host.blocked = {"xu-4243"}

        await self.service.ring_guard.tick()

        self.assertFalse((await self.listed_uplink())["rstp_blocked"])

        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.ring_guard.tick()
        with patch.object(settings, "crossconnect_rstp", False):
            await self.service.ring_guard.tick()
            (entry,) = [c for c in (await self.service.list_cross_connects())["cross_connects"] if c["name"] == "lab1"]
        self.assertFalse(entry["rstp"])
        self.assertEqual([u["rstp_blocked"] for u in entry["uplinks"]], [False, False])

    async def test_a_join_hands_the_rstp_setting_to_the_lab_handle(self) -> None:
        await self.join_both()
        self.assertEqual(self.labs.handles["k1"].rstp, True)

        with patch.object(settings, "crossconnect_rstp", False):
            await join_cross_connect(self.service, "lab2", "k3", "r1", "r1-eth1")

        self.assertEqual(self.labs.handles["k3"].rstp, False)


@pytest.mark.unit
class HubPriorityServiceTests(ServiceCase):
    """A Cross-connect takes hub priority only when the Instructor marks it as the hub; its Uplinks do not count."""

    async def test_two_server_uplinks_alone_make_no_hub(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.add_uplink("lab1", "server", "192.0.2.3", 4243)

        self.assertNotIn(("lab1", True), self.host.hub_calls)

    async def test_marking_gives_hub_priority_and_clearing_gives_it_up(self) -> None:
        await self.join_both()

        await self.service.set_hub("lab1", True)
        self.assertEqual(self.host.hub_calls[-1], ("lab1", True))
        self.assertTrue((await self.listed_entry())["hub"])

        await self.service.set_hub("lab1", False)
        self.assertEqual(self.host.hub_calls[-1], ("lab1", False))
        self.assertFalse((await self.listed_entry())["hub"])

    async def test_a_marked_hub_keeps_its_priority_as_uplinks_come_and_go(self) -> None:
        await self.join_both()
        await self.service.set_hub("lab1", True)

        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.assertEqual(self.host.hub_calls[-1], ("lab1", True))
        await self.service.remove_uplink("lab1", 4242)

        self.assertEqual(self.host.hub_calls[-1], ("lab1", True))

    async def test_with_rstp_off_the_mark_is_refused_and_no_priority_is_set(self) -> None:
        await self.join_both()
        with patch.object(settings, "crossconnect_rstp", False):
            with self.assertRaises(ValueError):
                await self.service.set_hub("lab1", True)
            await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        self.assertEqual(self.host.hub_calls, [])

    async def test_a_refused_priority_leaves_the_mark_as_it_was(self) -> None:
        await self.join_both()
        with patch.object(self.host, "set_hub_priority", side_effect=LinkError("refused")):
            with self.assertRaises(ValueError):
                await self.service.set_hub("lab1", True)

        self.assertFalse((await self.listed_entry())["hub"])

    async def test_the_mark_goes_with_the_cross_connect(self) -> None:
        await self.join_both()
        await self.service.set_hub("lab1", True)

        await self.service.remove("lab1")
        await self.join_both()

        self.assertFalse((await self.listed_entry())["hub"])

    async def test_the_mark_goes_when_the_last_lab_disconnects(self) -> None:
        await self.join_both()
        await self.service.set_hub("lab1", True)

        await self.service.leave("k1", "r1", "r1-eth1")
        await self.service.leave("k2", "r1", "r1-eth1")
        await self.join_both()

        self.assertFalse((await self.listed_entry())["hub"])

    async def test_the_mark_goes_when_the_last_lab_stops(self) -> None:
        await self.join_both()
        await self.service.set_hub("lab1", True)

        await self.service.drop_lab("k1")
        await self.service.drop_lab("k2")
        await self.join_both()

        self.assertFalse((await self.listed_entry())["hub"])


@pytest.mark.unit
class RstpRoleServiceTests(ServiceCase):
    """The listing says what RSTP made of a Cross-connect with a server Uplink: the hub, a spoke, or no hub."""

    async def with_server_uplinks(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.add_uplink("lab1", "server", "192.0.2.3", 4243)

    async def role(self) -> Optional[Dict[str, Any]]:
        return (await self.listed_entry())["rstp_role"]

    async def test_a_marked_hub_that_is_root_is_the_hub(self) -> None:
        await self.with_server_uplinks()
        await self.service.set_hub("lab1", True)
        self.host.rstp_roots["lab1"] = (16384, True)

        self.assertEqual(await self.role(), {"role": "hub", "via": None})

    async def test_a_marked_hub_that_another_bridge_beats_is_told_another_hub_is_root(self) -> None:
        await self.with_server_uplinks()
        await self.service.set_hub("lab1", True)
        self.host.rstp_roots["lab1"] = (16384, False)

        self.assertEqual(await self.role(), {"role": "other_hub", "via": None})

    async def test_a_spoke_names_the_uplink_that_leads_to_the_hub(self) -> None:
        await self.with_server_uplinks()
        self.host.rstp_roots["lab1"] = (16384, False)
        self.host.root_ports.add("xu-4243")

        self.assertEqual(await self.role(), {"role": "spoke", "via": 4243})

    async def test_a_root_at_the_default_priority_is_no_hub(self) -> None:
        await self.with_server_uplinks()
        for root in ((32768, True), (32768, False)):
            with self.subTest(root=root):
                self.host.rstp_roots["lab1"] = root
                self.assertEqual(await self.role(), {"role": "no_hub", "via": None})

    async def test_no_role_without_a_server_uplink_or_a_status(self) -> None:
        await self.join_both()
        self.host.rstp_roots["lab1"] = (32768, True)
        self.assertIsNone(await self.role())
        await self.service.add_uplink("lab1", "equipment", "192.0.2.2", 4242)
        self.assertIsNone(await self.role())

        await self.service.add_uplink("lab1", "server", "192.0.2.3", 4243)
        del self.host.rstp_roots["lab1"]

        self.assertIsNone(await self.role())


@pytest.mark.unit
class ShutdownTests(ServiceCase):
    """The server's shutdown stops every keepalive and takes every Uplink off the host."""

    async def test_shutdown_stops_the_keepalives_and_takes_the_uplinks_down(self) -> None:
        await self.join_both("lab1", ("k1", "k2"))
        await self.join_both("lab2", ("k3", "k4"))
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.add_uplink("lab2", "server", "192.0.2.3", 4243)

        await self.service.shutdown()
        sent_at_shutdown = len(self.host.sent)
        await self.settle()

        self.assertEqual(sorted(self.host.removed), ["lab1", "lab2"])
        self.assertEqual(self.service.uplinks, {})
        self.assertEqual(self.keepalives(), {})
        self.assertEqual(len(self.host.sent), sent_at_shutdown)

    async def test_shutdown_still_stops_a_keepalive_whose_uplink_the_host_would_not_let_go(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        with patch.object(self.host, "remove_uplink", side_effect=LinkError("busy")):
            await self.service.shutdown()

        self.assertEqual(self.keepalives(), {})
        self.assertEqual(self.service.uplinks, {})


@pytest.mark.unit
class DropTests(ServiceCase):
    """A Lab that stops takes its Cross-connect's Uplink down with the last of its members."""

    async def test_dropping_the_last_member_takes_its_uplink_down(self) -> None:
        await join_cross_connect(self.service, "lab1", "k1", "r1", "r1-eth1")
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        await self.service.drop_lab("k1")

        self.assertEqual(self.host.removed, ["lab1"])
        self.assertEqual(self.service.uplinks, {})
        self.assertEqual(self.keepalives(), {})

    async def test_dropping_a_member_while_another_remains_keeps_the_uplink(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        await self.service.drop_lab("k1")

        self.assertEqual(self.host.removed, [])
        self.assertIn("lab1", self.service.uplinks)

    async def test_a_host_that_will_not_let_go_on_a_drop_is_forgotten_and_the_drop_stands(self) -> None:
        await join_cross_connect(self.service, "lab1", "k1", "r1", "r1-eth1")
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        with patch.object(self.host, "remove_uplink", side_effect=LinkError("busy")):
            await self.service.drop_lab("k1")

        self.assertEqual(self.service.members, {})
        self.assertEqual(self.service.uplinks, {})
        self.assertEqual(self.keepalives(), {})


@pytest.mark.unit
class MemberMtuTests(ServiceCase):
    """A member that leaves an uplinked Cross-connect is set back to 1500; the others are left as they are."""

    async def test_a_member_that_leaves_goes_back_to_1500(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.assertEqual(self.labs.handles["k2"].mtus, [1450])

        await self.service.leave("k2", "r1", "r1-eth1")

        self.assertEqual(self.labs.handles["k2"].mtus, [1450, 1500])
        self.assertEqual(self.labs.handles["k1"].mtus, [1450])
        self.assertIn("lab1", self.service.uplinks)

    async def test_the_last_member_leaving_restores_the_standard_mtu_and_takes_the_uplink_down(self) -> None:
        await join_cross_connect(self.service, "lab1", "k1", "r1", "r1-eth1")
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        await self.service.leave("k1", "r1", "r1-eth1")

        self.assertEqual(self.labs.handles["k1"].mtus, [1450, 1500])
        self.assertEqual(self.host.removed, ["lab1"])
        self.assertEqual(self.service.uplinks, {})

    async def test_a_member_joined_then_undone_by_a_failed_add_goes_back_to_1500(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        joining = [Member("k3", "r1", "r1-eth1"), Member("k4", "r1", "r1-eth1")]

        with patch.object(self.labs.handles["k4"], "join_cross_connect", side_effect=LinkError("no port")):
            with self.assertRaises(ValueError):
                await self.service.add("lab1", joining)

        self.assertFalse(self.labs.handles["k3"].joined)
        self.assertEqual(self.labs.handles["k3"].mtus, [1450, 1500])
        self.assertNotIn(joining[0], self.service.members[CrossConnectName("lab1")])
        self.assertIn("lab1", self.service.uplinks)

    async def test_a_1430_uplink_beside_a_1450_one_sets_every_member_to_1430_and_a_later_join_gets_it(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 101)

        await self.service.add_uplink("lab1", "server", "2001:db8::2", 102)

        self.assertEqual(self.labs.handles["k1"].mtus, [1450, 1430])
        await join_cross_connect(self.service, "lab1", "k3", "r1", "r1-eth1")
        self.assertEqual(self.labs.handles["k3"].mtus[-1], 1430)

    async def test_removing_the_1430_uplink_raises_the_members_to_1450_and_the_last_returns_them_to_1500(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 101)
        await self.service.add_uplink("lab1", "server", "2001:db8::2", 102)

        await self.service.remove_uplink("lab1", 102)
        self.assertEqual(self.labs.handles["k1"].mtus[-1], 1450)

        await self.service.remove_uplink("lab1", 101)
        self.assertEqual(self.labs.handles["k1"].mtus[-1], 1500)

    async def test_a_refused_second_uplink_with_a_smaller_mtu_puts_the_members_back_to_the_first_ones(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 101)

        with patch.object(self.host, "install_keepalive_counter", side_effect=LinkError("no flow")):
            with self.assertRaises(ValueError):
                await self.service.add_uplink("lab1", "server", "2001:db8::2", 102)

        self.assertEqual(self.labs.handles["k1"].mtus[-1], 1450)
        self.assertEqual(list(self.service.uplinks), ["lab1"])

    async def test_the_listing_gives_the_members_mtu_or_none_without_an_uplink(self) -> None:
        await self.join_both()
        self.assertIsNone((await self.listed_entry())["member_mtu"])

        await self.service.add_uplink("lab1", "server", "192.0.2.2", 101)
        self.assertEqual((await self.listed_entry())["member_mtu"], 1450)
        await self.service.add_uplink("lab1", "server", "2001:db8::2", 102)
        self.assertEqual((await self.listed_entry())["member_mtu"], 1430)
        await self.service.remove_uplink("lab1", 102)
        self.assertEqual((await self.listed_entry())["member_mtu"], 1450)
        await self.service.remove_uplink("lab1", 101)
        self.assertIsNone((await self.listed_entry())["member_mtu"])


@pytest.mark.unit
class UplinkValueTests(ServiceCase):
    """An Uplink's values are checked before the host is touched."""

    async def test_an_ipv6_far_end_defaults_to_1430_and_is_normalised(self) -> None:
        await self.join_both()

        added = await self.service.add_uplink("lab1", "server", "2001:DB8::0002", 4242)

        self.assertEqual(added["uplink"]["far_end"], "2001:db8::2")
        self.assertEqual(added["uplink"]["mtu"], 1430)
        self.assertEqual(self.labs.handles["k1"].mtus, [1430])


@pytest.mark.unit
class UplinkAddressRequiredServiceTests(ServiceCase):
    """*Add Uplink* needs this server's Uplink address, and a Cross-connect without an Uplink never does."""

    async def test_a_cross_connect_without_an_uplink_joins_with_no_address_set(self) -> None:
        with patch.object(settings, "uplink_address", None):
            await self.join_both()

        self.assertEqual(self.service.members[CrossConnectName("lab1")], {Member("k1", "r1", "r1-eth1"), Member("k2", "r1", "r1-eth1")})


@pytest.mark.unit
class FarEndServiceTests(ServiceCase):
    """A server Uplink is up while its far end's counters grow, down after 45 seconds of silence; equipment is never down.

    Attributes:
        clock: The fake clock the service reads, in seconds.
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.clock = FakeClock(1000.0)
        self.use_service(clock=self.clock, keepalive_interval=15.0)

    async def sample(self) -> None:
        """Take one of the sampler's samples: the only read that stamps growth, at the clock's time."""
        await self.service.sampler.sample()

    async def listed_duplicates(self, name: str = "lab1") -> List[Dict[str, Any]]:
        """Return a Cross-connect's duplicates as the listing shows them."""
        (entry,) = [c for c in (await self.service.list_cross_connects())["cross_connects"] if c["name"] == name]
        return entry["duplicates"]

    async def test_a_server_uplink_reads_down_with_nothing_from_its_far_end_yet(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        uplink = await self.listed_uplink()

        self.assertEqual(uplink["far_end_state"], "down")
        self.assertIsNone(uplink["last_heard_seconds"])

    async def test_a_server_uplink_is_up_while_keepalives_arrive_and_down_once_45_seconds_pass_without_one(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.host.keepalives = {"lab1": 1}
        await self.sample()
        self.assertEqual((await self.listed_uplink())["far_end_state"], "up")

        self.clock.now += 45
        at_the_edge = await self.listed_uplink()
        self.clock.now += 1
        past_the_edge = await self.listed_uplink()

        self.assertEqual((at_the_edge["far_end_state"], at_the_edge["last_heard_seconds"]), ("up", 45))
        self.assertEqual((past_the_edge["far_end_state"], past_the_edge["last_heard_seconds"]), ("down", 46))

    async def test_a_server_uplink_comes_back_up_by_itself_when_its_keepalives_resume(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.host.keepalives = {"lab1": 1}
        await self.sample()
        self.clock.now += 60
        self.assertEqual((await self.listed_uplink())["far_end_state"], "down")

        self.host.keepalives = {"lab1": 2}
        await self.sample()
        resumed = await self.listed_uplink()

        self.assertEqual((resumed["far_end_state"], resumed["last_heard_seconds"]), ("up", 0))

    async def test_equipment_uplink_reads_no_frames_yet_then_up_and_is_never_down(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "equipment", "192.0.2.2", 4242)
        self.assertEqual((await self.listed_uplink())["far_end_state"], "no_frames_yet")

        self.host.frames = {"xu-4242": 1}
        self.clock.now += 5
        await self.sample()
        heard = await self.listed_uplink()
        self.clock.now += 600
        quiet = await self.listed_uplink()

        self.assertEqual((heard["far_end_state"], heard["last_heard_seconds"]), ("up", 0))
        self.assertEqual((quiet["far_end_state"], quiet["last_heard_seconds"]), ("up", 600))

    async def test_equipment_uplink_takes_no_datagram_from_the_sender_filter_as_news(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "equipment", "192.0.2.2", 4242)
        self.host.keepalives = {"lab1": 5}
        await self.sample()

        self.assertEqual((await self.listed_uplink())["far_end_state"], "no_frames_yet")

    async def test_rebuilding_the_sender_filter_does_not_make_a_far_end_heard_a_moment_ago_read_down(self) -> None:
        await self.join_both("lab1", ("k1", "k2"))
        await self.join_both("lab2", ("k3", "k4"))
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.host.keepalives = {"lab1": 1}
        await self.sample()

        self.clock.now += 30
        self.host.keepalives = {}
        await self.service.add_uplink("lab2", "server", "192.0.2.3", 4243)
        self.clock.now += 10

        self.assertEqual((await self.listed_uplink("lab1"))["far_end_state"], "up")

    async def test_removing_an_uplink_forgets_when_its_far_end_was_heard(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.host.keepalives = {"lab1": 1}
        await self.sample()
        await self.service.remove_uplink("lab1", 4242)
        self.host.keepalives = {}

        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        uplink = await self.listed_uplink()
        self.assertEqual((uplink["far_end_state"], uplink["last_heard_seconds"]), ("down", None))

    async def test_one_sample_reads_each_server_uplinks_own_keepalive_flow_once(self) -> None:
        await self.join_both("lab1", ("k1", "k2"))
        await self.join_both("lab2", ("k3", "k4"))
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.add_uplink("lab2", "server", "192.0.2.3", 4243)
        self.host.keepalive_reads.clear()

        await self.sample()

        self.assertEqual(len(self.host.keepalive_reads), 2)

    async def test_a_server_uplink_gets_a_keepalive_flow_and_equipment_does_not(self) -> None:
        await self.join_both("lab1", ("k1", "k2"))
        await self.join_both("lab2", ("k3", "k4"))

        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.add_uplink("lab2", "equipment", "192.0.2.3", 4243)

        self.assertEqual(self.host.keepalive_counters, [("lab1", 4242)])

    async def test_two_uplinks_to_one_far_end_and_port_each_read_their_own_keepalives(self) -> None:
        await self.join_both("lab1", ("k1", "k2"))
        await self.join_both("lab2", ("k3", "k4"))
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4343)
        await self.service.add_uplink("lab2", "server", "192.0.2.2", 4444)
        self.host.keepalives = {"lab1": 1}  # only lab1's far side has sent

        await self.sample()

        listed = {c["name"]: c["uplinks"][0]["far_end_state"] for c in (await self.service.list_cross_connects())["cross_connects"]}
        self.assertEqual(listed, {"lab1": "up", "lab2": "down"})

    async def test_a_cross_connect_removed_during_a_listing_is_left_out_of_it(self) -> None:
        """The listing waits on the host for each RSTP role, and another request may remove one meanwhile."""
        await self.join_both("lab1", ("k1", "k2"))
        await self.join_both("lab2", ("k3", "k4"))
        await self.service.add_uplink("lab1", "server", "192.0.2.9", 7)
        read_role = self.service._rstp_role

        async def role_as_lab2_goes(name: CrossConnectName) -> Optional[Dict[str, Any]]:
            if "lab2" in self.service.members:
                await self.service.remove("lab2")
            return await read_role(name)

        with patch.object(self.service, "_rstp_role", role_as_lab2_goes):
            listing = await self.service.list_cross_connects()

        self.assertEqual([entry["name"] for entry in listing["cross_connects"]], ["lab1"])

    async def test_a_listing_reads_no_keepalive_flow(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.host.keepalive_reads.clear()

        await self.service.list_cross_connects()

        self.assertEqual(self.host.keepalive_reads, [])

    async def test_a_sample_with_no_server_uplink_reads_no_keepalive_flow(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "equipment", "192.0.2.2", 4242)
        self.host.keepalive_reads.clear()

        await self.sample()

        self.assertEqual(self.host.keepalive_reads, [])

    async def test_the_keepalive_flow_is_read_off_the_event_loop(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.host.keepalive_reads.clear()

        await self.sample()

        self.assertTrue(self.host.keepalive_reads)
        for thread in self.host.keepalive_reads:
            self.assertIsNot(thread, threading.main_thread())

    async def test_a_member_is_far_end_up_through_an_uplink_that_is_up(self) -> None:
        await join_cross_connect(self.service, "lab1", "k1", "r1", "r1-eth1")
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.assertEqual(await self.listed_member("lab1", "k1"), "down")

        self.host.keepalives = {"lab1": 1}
        await self.sample()
        self.assertEqual(await self.listed_member("lab1", "k1"), "up")

        self.clock.now += 46
        self.assertEqual(await self.listed_member("lab1", "k1"), "down")

    async def test_a_listing_reads_no_counter_so_growth_waits_for_the_next_sample(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.host.keepalives = {"lab1": 1}
        self.host.keepalive_reads.clear()

        self.assertEqual((await self.listed_uplink())["far_end_state"], "down")
        self.assertEqual(self.host.keepalive_reads, [])

        await self.sample()
        self.assertEqual((await self.listed_uplink())["far_end_state"], "up")

    async def test_a_listing_50_seconds_on_does_not_date_growth_the_sampler_has_not_seen(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.host.keepalives = {"lab1": 1}
        await self.sample()

        self.clock.now += 49
        self.host.keepalives = {"lab1": 2}  # the far end sent again; no sample has seen it yet
        self.clock.now += 1
        uplink = await self.listed_uplink()

        self.assertEqual((uplink["far_end_state"], uplink["last_heard_seconds"]), ("down", 50))

    async def test_a_sample_stamps_growth_at_the_time_it_ran(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.clock.now += 3
        self.host.keepalives = {"lab1": 1}
        await self.sample()

        self.clock.now += 4
        uplink = await self.listed_uplink()

        self.assertEqual((uplink["far_end_state"], uplink["last_heard_seconds"]), ("up", 4))

    async def test_traffic_counted_before_the_uplink_was_made_is_not_growth(self) -> None:
        await self.join_both()
        self.host.keepalives = {"lab1": 5}
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.sample()
        self.assertEqual((await self.listed_uplink())["far_end_state"], "down")

        self.host.keepalives = {"lab1": 6}
        await self.sample()

        self.assertEqual((await self.listed_uplink())["far_end_state"], "up")

    async def test_growth_between_the_uplink_and_its_first_sample_is_counted_from_its_zero_point(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.host.keepalives = {"lab1": 1}

        await self.sample()

        self.assertEqual((await self.listed_uplink())["far_end_state"], "up")

    async def test_a_counting_flow_rebuild_takes_its_zero_point_so_counts_already_there_are_not_growth(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        with patch.object(self.host, "address_counts", side_effect=lambda name, vni: {"10.77.0.1": 7}):
            await join_cross_connect(self.service, "lab1", "k3", "r1", "r1-eth1")  # rebuilds the counting flows
            await self.sample()
        self.assertEqual(await self.listed_duplicates(), [])

        with patch.object(self.host, "address_counts", side_effect=lambda name, vni: {"10.77.0.1": 9}):
            await self.sample()

        self.assertEqual([d["source"] for d in await self.listed_duplicates()], ["far_end"])

    async def test_a_far_end_duplicate_expires_45_seconds_after_its_count_last_grew_on_the_clock_not_on_reads(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        hits = {"10.77.0.1": 4}
        with patch.object(self.host, "address_counts", side_effect=lambda name, vni: dict(hits)):
            await self.sample()
            self.assertEqual(len(await self.listed_duplicates()), 1)

            self.clock.now += 40
            hits["10.77.0.1"] = 5  # the far end used the address again; no sample has seen it yet
            self.clock.now += 5
            self.assertEqual(len(await self.listed_duplicates()), 1)  # 45 seconds after the sampled growth
            self.clock.now += 1

            self.assertEqual(await self.listed_duplicates(), [])


@pytest.mark.unit
class BackgroundTaskTests(ServiceCase):
    """The keepalive, the sampler and the ring guard each run only while an Uplink exists: they start with it and stop with it."""

    #: Each loop's task as the service shows it, for the first Uplink (VNI 4242).
    loops: Dict[str, Callable[[CrossConnectService], Optional["asyncio.Task[Any]"]]] = {
        "keepalive": lambda service: service.keepalives.get(Vni(4242)),
        "sampler": lambda service: service.sample_task,
        "ring guard": lambda service: service.ring_task,
    }

    async def each_loop(self, check: Callable[[Callable[[], Optional["asyncio.Task[Any]"]]], Any]) -> None:
        """Run a check once for each loop, on a fresh service, giving it the way to read that loop's task."""
        for label, task_of in self.loops.items():
            with self.subTest(loop=label):
                self.use_service()
                await check(lambda: task_of(self.service))
                await self.service.shutdown()

    async def test_no_task_runs_while_no_uplink_exists(self) -> None:
        async def check(task: Callable[[], Optional["asyncio.Task[Any]"]]) -> None:
            await self.join_both()
            self.assertIsNone(task())

        await self.each_loop(check)

    async def test_a_shared_task_starts_with_the_first_uplink_and_stops_with_the_last(self) -> None:
        for label, task_of in (("sampler", lambda: self.service.sample_task), ("ring guard", lambda: self.service.ring_task)):
            with self.subTest(loop=label):
                self.use_service()
                await self.join_both("lab1", ("k1", "k2"))
                await self.join_both("lab2", ("k3", "k4"))
                await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
                running = task_of()
                assert running is not None
                await self.service.add_uplink("lab2", "server", "192.0.2.3", 4243)
                await self.service.remove_uplink("lab1", 4242)

                self.assertIs(task_of(), running)
                self.assertFalse(running.done())

                await self.service.remove_uplink("lab2", 4243)
                await asyncio.sleep(0)  # one turn of the loop, for the cancellation to land

                self.assertIsNone(task_of())
                self.assertTrue(running.done())

    async def test_a_keepalive_stops_with_its_uplink(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        running = self.service.keepalives[Vni(4242)]

        await self.service.remove_uplink("lab1", 4242)
        await asyncio.sleep(0)

        self.assertNotIn(4242, self.service.keepalives)
        self.assertTrue(running.done())

    async def test_a_task_that_has_ended_is_replaced_by_the_next_uplink(self) -> None:
        for label, task_of in (("sampler", lambda: self.service.sample_task), ("ring guard", lambda: self.service.ring_task)):
            with self.subTest(loop=label):
                self.use_service()
                await self.join_both("lab1", ("k1", "k2"))
                await self.join_both("lab2", ("k3", "k4"))
                await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
                ended = task_of()
                assert ended is not None
                ended.cancel()
                await asyncio.sleep(0)

                await self.service.add_uplink("lab2", "server", "192.0.2.3", 4243)

                running = task_of()
                assert running is not None
                self.assertIsNot(running, ended)
                self.assertFalse(running.done())
                await self.service.shutdown()

    async def test_dropping_the_last_member_stops_the_tasks(self) -> None:
        async def check(task: Callable[[], Optional["asyncio.Task[Any]"]]) -> None:
            await self.join_both()
            await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

            await self.service.drop_lab("k1")
            self.assertIsNotNone(task())
            await self.service.drop_lab("k2")

            self.assertIsNone(task())

        await self.each_loop(check)

    async def test_shutdown_stops_the_tasks(self) -> None:
        async def check(task: Callable[[], Optional["asyncio.Task[Any]"]]) -> None:
            await self.join_both()
            await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
            running = task()
            assert running is not None

            await self.service.shutdown()
            await asyncio.sleep(0)

            self.assertIsNone(task())
            self.assertTrue(running.done())

        await self.each_loop(check)

    def test_the_sample_interval_is_a_third_of_the_keepalive_interval_unless_given(self) -> None:
        self.assertEqual(CrossConnectService(
            cast(Any, self.labs), self.labs.run, lambda: [], host=cast(Any, self.host), keepalive_interval=15.0,
        ).sampler.interval, 5.0)

    async def test_a_failed_sample_is_logged_and_the_loop_carries_on(self) -> None:
        self.use_service(sample_interval=0.0)  # the loop takes a sample on every turn
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        reads = len(self.host.keepalive_reads)
        failing = [OSError("the host refused")] + [0] * 1000
        with patch.object(self.host, "rx_packets", side_effect=failing):
            with self.assertLogs("mniplab.webserver.cross_connect.sampler", level="WARNING") as logs:
                await self.settle(0.2)  # each sample reads off the loop, in a thread

        self.assertIn("the host refused", "\n".join(logs.output))
        self.assertGreater(len(self.host.keepalive_reads), reads)
        await self.service.shutdown()


@pytest.mark.unit
class UplinkEnableTests(ServiceCase):
    """Disable and Enable cut and restore a member's carrier or an Uplink's device; the flags end with their Uplink or member."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()

    async def test_disabling_an_uplink_takes_its_device_down_and_stops_its_keepalive(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.settle()

        disabled = await self.service.set_uplink_enabled("lab1", 4242, False)

        self.assertEqual(self.host.downs, [("xu-4242", False)])
        self.assertTrue(disabled["uplink"]["disabled"])
        sent = len(self.host.sent)
        await self.settle(0.1)
        self.assertEqual(len(self.host.sent), sent)

    async def test_enabling_an_uplink_brings_its_device_up_and_restarts_its_keepalive(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.set_uplink_enabled("lab1", 4242, False)

        enabled = await self.service.set_uplink_enabled("lab1", 4242, True)

        self.assertEqual(self.host.downs, [("xu-4242", False), ("xu-4242", True)])
        self.assertFalse(enabled["uplink"]["disabled"])
        sent = len(self.host.sent)
        await self.settle()
        self.assertGreater(len(self.host.sent), sent)

    async def test_disabling_or_enabling_twice_changes_nothing_more(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        await self.service.set_uplink_enabled("lab1", 4242, False)
        again = await self.service.set_uplink_enabled("lab1", 4242, False)
        await self.service.set_uplink_enabled("lab1", 4242, True)
        await self.service.set_uplink_enabled("lab1", 4242, True)

        self.assertTrue(again["uplink"]["disabled"])
        self.assertEqual(self.host.downs[-1], ("xu-4242", True))

    async def test_a_disabled_uplink_is_refused_with_the_reason_when_its_device_will_not_go_down(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        with patch.object(self.host, "set_link_up", side_effect=LinkError("no device")):
            with self.assertRaises(ValueError) as refused:
                await self.service.set_uplink_enabled("lab1", 4242, False)

        self.assertIn("Could not disable the Uplink on lab1: no device", str(refused.exception))
        self.assertFalse((await self.listed_uplink())["disabled"])

    async def test_a_disabled_uplink_is_forgotten_when_its_uplink_is_removed(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.set_uplink_enabled("lab1", 4242, False)
        await self.service.remove_uplink("lab1", 4242)

        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        self.assertFalse((await self.listed_uplink())["disabled"])

    async def test_a_disabled_uplink_is_forgotten_when_its_cross_connect_empties(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.set_uplink_enabled("lab1", 4242, False)
        await self.service.leave("k1", "r1", "r1-eth1")
        await self.service.leave("k2", "r1", "r1-eth1")

        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        self.assertFalse((await self.listed_uplink())["disabled"])

    async def test_disabling_a_member_cuts_its_carrier_and_keeps_it_on_its_cross_connect(self) -> None:
        await self.join_both()

        result = await self.service.set_member_enabled("k1", "r1", "r1-eth1", False)

        self.assertEqual(result, {"key": "k1", "node": "r1", "interface": "r1-eth1", "disabled": True})
        self.assertEqual(self.labs.handles["k1"].carrier, [False])
        self.assertIn(Member("k1", "r1", "r1-eth1"), self.service.members[CrossConnectName("lab1")])
        self.assertTrue((await self.listed_member_row("lab1", "k1"))["disabled"])

    async def test_a_disabled_member_makes_its_neighbour_far_end_down_and_its_own_stays_up(self) -> None:
        await self.join_both()
        await self.service.set_member_enabled("k1", "r1", "r1-eth1", False)

        self.assertEqual((await self.listed_member_row("lab1", "k1"))["far_end"], "up")
        self.assertEqual((await self.listed_member_row("lab1", "k2"))["far_end"], "down")

    async def test_enabling_a_member_restores_its_carrier_and_its_neighbour_sees_it_again(self) -> None:
        await self.join_both()
        await self.service.set_member_enabled("k1", "r1", "r1-eth1", False)

        restored = await self.service.set_member_enabled("k1", "r1", "r1-eth1", True)

        self.assertFalse(restored["disabled"])
        self.assertEqual(self.labs.handles["k1"].carrier, [False, True])
        self.assertEqual((await self.listed_member_row("lab1", "k2"))["far_end"], "up")

    async def test_a_member_with_no_neighbour_and_no_uplink_has_its_far_end_down(self) -> None:
        await join_cross_connect(self.service, "lab1", "k1", "r1", "r1-eth1")

        self.assertEqual((await self.listed_member_row("lab1", "k1"))["far_end"], "down")

    async def test_a_disabled_member_is_forgotten_when_it_leaves_its_cross_connect(self) -> None:
        await self.join_both()
        await self.service.set_member_enabled("k1", "r1", "r1-eth1", False)
        await self.service.leave("k1", "r1", "r1-eth1")

        await join_cross_connect(self.service, "lab1", "k1", "r1", "r1-eth1")

        self.assertFalse((await self.listed_member_row("lab1", "k1"))["disabled"])

    async def test_a_disabled_member_is_forgotten_when_its_lab_stops(self) -> None:
        await self.join_both()
        await self.service.set_member_enabled("k1", "r1", "r1-eth1", False)
        await self.service.drop_lab("k1")

        await join_cross_connect(self.service, "lab1", "k1", "r1", "r1-eth1")

        self.assertFalse((await self.listed_member_row("lab1", "k1"))["disabled"])


if __name__ == "__main__":
    unittest.main()


@pytest.mark.unit
class DhcpRaFilterServiceTests(ServiceCase):
    """An equipment Uplink's filter follows its members and its flag: rebuilt on each join, take-off and toggle, and never on a server Uplink."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.host.ports = self.bridge_members
        address = patch.object(settings, "uplink_address", SERVER_ADDRESS)
        address.start()
        self.addCleanup(address.stop)

    def bridge_members(self, name: str) -> List[str]:
        """The host-side ends on a Cross-connect's bridge, as the Labs' handles record them."""
        return [f"{key}-xi0" for key, handle in self.labs.handles.items()
                if handle.cross_connect == name and key in self.labs.running]

    async def equipment(self, **flags: Any) -> None:
        """Join two Labs to lab1 and give it an equipment Uplink."""
        await self.join_both()
        await self.service.add_uplink("lab1", "equipment", "192.0.2.2", 4242, **flags)

    async def test_the_filter_is_installed_over_the_members_and_blocks_the_uplink_when_it_is_made(self) -> None:
        await self.equipment()

        self.assertEqual(self.host.filters[-1], ("lab1", ("k1-xi0", "k2-xi0", "xu-4242"), ("xu-4242",)))

    async def test_a_join_after_the_uplink_rebuilds_the_filter_over_every_member(self) -> None:
        await self.equipment()

        await join_cross_connect(self.service, "lab1", "k3", "r1", "r1-eth1")

        self.assertEqual(self.host.filters[-1], ("lab1", ("k1-xi0", "k2-xi0", "k3-xi0", "xu-4242"), ("xu-4242",)))

    async def test_a_member_leaving_rebuilds_the_filter_over_those_left(self) -> None:
        await self.equipment()

        await self.service.leave("k2", "r1", "r1-eth1")

        self.assertEqual(self.host.filters[-1], ("lab1", ("k1-xi0", "xu-4242"), ("xu-4242",)))

    async def test_a_server_uplink_is_never_blocked(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        await join_cross_connect(self.service, "lab1", "k3", "r1", "r1-eth1")

        self.assertTrue(self.host.filters)
        self.assertTrue(all(blocked == () for _, _, blocked in self.host.filters))
        self.assertIn("xu-4242", self.host.filters[-1][1])

    async def test_lifting_the_flag_blocks_nothing_and_applying_it_again_blocks_the_uplink(self) -> None:
        await self.equipment()

        lifted = await self.service.set_pass_dhcp_ra("lab1", 4242, True)
        self.assertEqual(self.host.filters[-1], ("lab1", ("k1-xi0", "k2-xi0", "xu-4242"), ()))
        reapplied = await self.service.set_pass_dhcp_ra("lab1", 4242, False)

        self.assertEqual(self.host.filters[-1], ("lab1", ("k1-xi0", "k2-xi0", "xu-4242"), ("xu-4242",)))
        self.assertTrue(lifted["uplink"]["pass_dhcp_ra"])
        self.assertFalse(reapplied["uplink"]["pass_dhcp_ra"])

    async def test_two_equipment_uplinks_are_blocked_by_their_own_flags(self) -> None:
        await self.equipment()

        await self.service.add_uplink("lab1", "equipment", "192.0.2.3", 4243, pass_dhcp_ra=True)

        self.assertEqual(self.host.filters[-1],
                         ("lab1", ("k1-xi0", "k2-xi0", "xu-4242", "xu-4243"), ("xu-4242",)))

    async def test_a_second_uplink_added_rebuilds_the_filter_over_both_devices(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        await self.service.add_uplink("lab1", "equipment", "192.0.2.3", 4243)

        self.assertEqual(self.host.filters[-1],
                         ("lab1", ("k1-xi0", "k2-xi0", "xu-4242", "xu-4243"), ("xu-4243",)))

    async def test_removing_an_uplink_rebuilds_the_filter_over_the_uplinks_left(self) -> None:
        await self.equipment()
        await self.service.add_uplink("lab1", "server", "192.0.2.9", 4243)

        await self.service.remove_uplink("lab1", 4242)

        self.assertEqual(self.host.filters[-1], ("lab1", ("k1-xi0", "k2-xi0", "xu-4243"), ()))

    async def test_a_failed_filter_on_the_uplink_takes_the_uplink_back_off(self) -> None:
        await self.join_both()

        with patch.object(self.host, "install_dhcp_ra_filter", side_effect=LinkError("no flows")):
            with self.assertRaises(ValueError) as ctx:
                await self.service.add_uplink("lab1", "equipment", "192.0.2.2", 4242)

        self.assertIn("no flows", str(ctx.exception))
        self.assertEqual(self.service.uplinks, {})
        self.assertEqual(self.host.removed, ["lab1"])
        self.assertEqual(self.keepalives(), {})

    async def test_a_failed_filter_on_a_join_undoes_the_join(self) -> None:
        await self.equipment()

        with patch.object(self.host, "install_dhcp_ra_filter", side_effect=LinkError("no flows")):
            with self.assertRaises(ValueError) as ctx:
                await join_cross_connect(self.service, "lab1", "k3", "r1", "r1-eth1")

        self.assertIn("nothing was connected", str(ctx.exception))
        self.assertFalse(self.labs.handles["k3"].joined)
        self.assertNotIn(Member("k3", "r1", "r1-eth1"), self.service.members[CrossConnectName("lab1")])

    async def test_a_failed_toggle_keeps_the_flag_as_it_was(self) -> None:
        await self.equipment()
        await self.service.set_pass_dhcp_ra("lab1", 4242, True)

        with patch.object(self.host, "install_dhcp_ra_filter", side_effect=LinkError("no flows")):
            with self.assertRaises(ValueError):
                await self.service.set_pass_dhcp_ra("lab1", 4242, False)

        self.assertTrue(self.service.uplinks[CrossConnectName("lab1")][Vni(4242)].pass_dhcp_ra)

    async def test_the_listing_shows_the_flag_and_snippets_for_equipment_only(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await join_cross_connect(self.service, "lab2", "k3", "r1", "r1-eth1")
        await join_cross_connect(self.service, "lab2", "k4", "r1", "r1-eth1")
        await self.service.add_uplink("lab2", "equipment", "192.0.2.3", 4243, pass_dhcp_ra=True)

        listing = await self.service.list_cross_connects()

        by_name = {entry["name"]: entry["uplinks"][0] for entry in listing["cross_connects"]}
        self.assertIsNone(by_name["lab1"]["snippets"])
        self.assertFalse(by_name["lab1"]["pass_dhcp_ra"])
        self.assertTrue(by_name["lab2"]["pass_dhcp_ra"])
        self.assertEqual([s["device"] for s in by_name["lab2"]["snippets"]], ["linux", "routeros", "generic"])
        self.assertIn("192.0.2.3", by_name["lab2"]["snippets"][0]["text"])


@pytest.mark.unit
class SenderFilterSyncTests(ServiceCase):
    """The host's sender filter is rebuilt from every Uplink the server holds, each time one goes or a new one is made alongside."""

    async def add_two_on_one_port(self) -> None:
        """Two Cross-connects, each with an Uplink to its own far end, both on the default port."""
        await self.join_both("lab1", ("k1", "k2"))
        await self.join_both("lab2", ("k3", "k4"))
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.add_uplink("lab2", "server", "192.0.2.3", 4243)

    async def test_the_second_uplink_is_made_alongside_the_first_far_end_and_port(self) -> None:
        await self.add_two_on_one_port()

        self.assertEqual(self.host.others, [[], [("192.0.2.2", 4789)]])

    async def test_removing_one_uplink_rebuilds_the_filter_over_the_one_left(self) -> None:
        await self.add_two_on_one_port()

        await self.service.remove_uplink("lab1", 4242)

        self.assertEqual(self.host.synced[-1], [("192.0.2.3", 4789)])

    async def test_removing_the_last_uplink_rebuilds_the_filter_over_nothing(self) -> None:
        await self.add_two_on_one_port()
        await self.service.remove_uplink("lab1", 4242)

        await self.service.remove_uplink("lab2", 4243)

        self.assertEqual(self.host.synced[-1], [])

    async def test_a_second_uplink_refused_on_its_mtu_leaves_the_filter_over_the_first(self) -> None:
        await self.join_both("lab1", ("k1", "k2"))
        await self.join_both("lab2", ("k3", "k4"))
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        self.labs.handles["k3"].refuse_mtu = True
        with self.assertRaises(ValueError):
            await self.service.add_uplink("lab2", "server", "192.0.2.3", 4243)

        self.assertEqual(self.host.synced[-1], [("192.0.2.2", 4789)])
        self.assertNotIn("lab2", self.service.uplinks)

    async def test_shutdown_rebuilds_the_filter_over_nothing(self) -> None:
        await self.add_two_on_one_port()

        await self.service.shutdown()

        self.assertEqual(self.host.synced[-1], [])


@pytest.mark.unit
class ListedDuplicateTests(ServiceCase):
    """The listing names the duplicates among a Cross-connect's members by the Groups that hold them, and a far-end duplicate by its Lab."""

    async def listed(self, name: str = "lab1") -> Dict[str, Any]:
        """Return a Cross-connect as the listing shows it."""
        (entry,) = [c for c in (await self.service.list_cross_connects())["cross_connects"] if c["name"] == name]
        return entry

    async def test_no_duplicate_is_listed_while_the_members_differ(self) -> None:
        await self.join_both()

        self.assertEqual((await self.listed())["duplicates"], [])

    async def test_two_members_sharing_an_address_are_listed_by_their_groups(self) -> None:
        await self.join_both()
        self.labs.handles["k2"].address = "10.77.0.1/24"

        self.assertEqual((await self.listed())["duplicates"], [
            {"kind": "address", "value": "10.77.0.1", "members": ["group-k1", "group-k2"], "source": "groups"},
        ])

    async def test_a_disabled_member_is_left_out_of_the_duplicates_among_members_until_enabled(self) -> None:
        await self.join_both()
        self.labs.handles["k2"].address = "10.77.0.1/24"

        await self.service.set_member_enabled("k2", "r1", "r1-eth1", False)
        self.assertEqual((await self.listed())["duplicates"], [])

        await self.service.set_member_enabled("k2", "r1", "r1-eth1", True)
        self.assertEqual([d["value"] for d in (await self.listed())["duplicates"]], ["10.77.0.1"])

    async def test_a_disabled_members_shared_address_is_left_out_of_a_preview_until_enabled(self) -> None:
        await self.join_both()
        self.labs.handles["k3"].address = "10.77.0.2/24"  # shares k2's address
        await self.service.set_member_enabled("k2", "r1", "r1-eth1", False)

        preview = await self.service.preview_members("lab1", [Member("k3", "r1", "r1-eth1")])
        self.assertEqual(preview["duplicates"], [])

        await self.service.set_member_enabled("k2", "r1", "r1-eth1", True)
        preview = await self.service.preview_members("lab1", [Member("k3", "r1", "r1-eth1")])
        self.assertEqual([d["value"] for d in preview["duplicates"]], ["10.77.0.2"])

    async def test_two_labs_sharing_an_autonomous_system_are_listed_by_their_groups(self) -> None:
        await self.join_both()
        self.labs.handles["k1"].asns = [65010]
        self.labs.handles["k2"].asns = [65010]

        self.assertEqual((await self.listed())["duplicates"], [
            {"kind": "asn", "value": 65010, "members": ["group-k1", "group-k2"], "source": "groups"},
        ])

    async def far_end_uses(self, address: str) -> None:
        """Have the far end seen using an address, as the counting flows would count it at the next sample."""
        self.host.address_hits = {4242: {address: 4}}
        await self.service.sampler.sample()

    async def test_a_lab_with_no_group_is_named_by_its_lab_example_in_a_far_end_duplicate(self) -> None:
        self.labs.running["k1"].group = None
        self.labs.running["k1"].example = "ospf-lab"
        self.use_service(keepalive_interval=15.0, background_tasks=False)
        await self.join_both()
        self.labs.handles["k1"].address = "10.77.0.9/24"
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.far_end_uses("10.77.0.9")

        with patch("mniplab.webserver.cross_connect.duplicates.resolve_lab_name", return_value="OSPF Ring") as named:
            duplicates = (await self.listed())["duplicates"]

        named.assert_called_with("ospf-lab")
        self.assertEqual(duplicates, [
            {"kind": "address", "value": "10.77.0.9", "members": ["OSPF Ring"],
             "source": "far_end", "far_end": "192.0.2.2", "vni": 4242},
        ])

    async def test_a_disabled_member_has_no_far_end_duplicate_and_its_duplicate_returns_when_enabled(self) -> None:
        self.use_service(keepalive_interval=15.0, background_tasks=False)
        await self.join_both()
        self.labs.handles["k1"].address = "10.77.0.9/24"
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.far_end_uses("10.77.0.9")

        await self.service.set_member_enabled("k1", "r1", "r1-eth1", False)
        self.assertEqual((await self.listed())["duplicates"], [])

        await self.service.set_member_enabled("k1", "r1", "r1-eth1", True)
        self.assertEqual([d["value"] for d in (await self.listed())["duplicates"]], ["10.77.0.9"])

    async def test_the_far_end_window_is_three_keepalive_intervals_and_follows_the_interval(self) -> None:
        for interval, window in ((15.0, 45), (20.0, 60)):
            with self.subTest(keepalive_interval=interval):
                self.use_service(keepalive_interval=interval, background_tasks=False)
                await self.join_both(f"lab{window}")
                await self.service.add_uplink(f"lab{window}", "server", "192.0.2.2", 4242)

                self.assertEqual((await self.listed_uplink(f"lab{window}"))["far_end_window_seconds"], window)


@pytest.mark.unit
class FarEndDuplicateTests(ServiceCase):
    """A far end seen using a member's address is listed for the window after its count last grew; an Uplink or member that goes clears it.

    Attributes:
        clock: The fake clock the service reads, in seconds.
    """

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.clock = FakeClock(1000.0)
        self.use_service(clock=self.clock, keepalive_interval=15.0, background_tasks=False)
        await self.join_both()

    async def hear(self, count: int, address: str = "10.77.0.1") -> None:
        """Have the far end counted using an address ``count`` times, and take a sample of it."""
        self.host.address_hits = {4242: {address: count}}
        await self.service.sampler.sample()

    async def duplicates(self) -> List[Dict[str, Any]]:
        """Return lab1's duplicates as the listing shows them."""
        return (await self.listed_entry())["duplicates"]

    async def test_a_far_end_duplicate_stays_listed_within_the_window_when_its_count_reads_zero(self) -> None:
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.hear(4)
        self.assertEqual(len(await self.duplicates()), 1)

        await self.hear(0)

        self.assertEqual(len(await self.duplicates()), 1)

    async def test_disabling_the_uplink_clears_a_far_end_duplicate_at_once_and_enabling_without_growth_does_not_bring_it_back(self) -> None:
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.hear(4)
        self.assertEqual(len(await self.duplicates()), 1)

        await self.service.set_uplink_enabled("lab1", 4242, False)
        self.assertEqual(await self.duplicates(), [])
        await self.hear(5)
        self.assertEqual(await self.duplicates(), [])

        await self.service.set_uplink_enabled("lab1", 4242, True)
        self.assertEqual(await self.duplicates(), [])

    async def test_a_spare_blocked_by_rstp_lists_no_far_end_duplicate_while_it_is_blocked(self) -> None:
        # A member's own frames come back round a ring to the spare's port, and are counted before RSTP drops them.
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.hear(4)
        self.assertEqual(len(await self.duplicates()), 1)

        self.host.blocked = {"xu-4242"}
        await self.service.ring_guard.tick()  # a ring tick reads it off the bridge
        self.assertEqual(await self.duplicates(), [])
        await self.hear(5)
        self.assertEqual(await self.duplicates(), [])

        self.host.blocked = set()
        await self.service.ring_guard.tick()  # the spare takes over
        self.assertEqual(await self.duplicates(), [])

    async def test_a_far_end_duplicate_is_cleared_when_its_member_disconnects(self) -> None:
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.hear(4)
        self.assertEqual(len(await self.duplicates()), 1)

        await self.service.leave("k1", "r1", "r1-eth1")

        self.assertEqual(await self.duplicates(), [])

    async def test_a_far_end_duplicate_is_cleared_when_the_uplink_is_removed_and_not_kept_for_a_new_one(self) -> None:
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.hear(4)
        self.assertEqual(len(await self.duplicates()), 1)

        await self.service.remove_uplink("lab1", 4242)
        self.assertEqual(await self.duplicates(), [])

        self.host.address_hits = {}
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.assertEqual(await self.duplicates(), [])

    async def test_a_far_end_duplicate_is_cleared_when_the_address_leaves_the_lab(self) -> None:
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.hear(4)
        self.assertEqual(len(await self.duplicates()), 1)

        self.labs.handles["k1"].address = "10.77.0.9/24"

        self.assertEqual(await self.duplicates(), [])

    async def test_an_equipment_uplink_reports_its_far_end_duplicates_too(self) -> None:
        await self.service.add_uplink("lab1", "equipment", "192.0.2.2", 4242)

        await self.hear(1)

        self.assertEqual(await self.duplicates(), [
            {"kind": "address", "value": "10.77.0.1", "members": ["group-k1"],
             "source": "far_end", "far_end": "192.0.2.2", "vni": 4242},
        ])


@pytest.mark.unit
class ProbeServiceTests(ServiceCase):
    """An Uplink probes its counted addresses when the counting flows are installed, when it is enabled, and on every keepalive tick; never while it is disabled."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.use_service(keepalive_interval=60.0)  # no tick in the tests that count connect and enable probes

    async def test_adding_an_uplink_probes_the_addresses_of_the_members_already_connected(self) -> None:
        await self.join_both()

        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        self.assertEqual(self.host.probes, [("lab1", ["10.77.0.1", "10.77.0.2"])])

    async def test_a_member_joining_probes_every_address_the_counting_flows_now_count(self) -> None:
        await join_cross_connect(self.service, "lab1", "k1", "r1", "r1-eth1")
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.host.probes.clear()

        await join_cross_connect(self.service, "lab1", "k2", "r1", "r1-eth1")

        self.assertEqual(self.host.probes, [("lab1", ["10.77.0.1", "10.77.0.2"])])

    async def test_a_listing_that_changes_no_counted_address_probes_nothing(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        self.host.probes.clear()

        await self.listed_uplink()

        self.assertEqual(self.host.probes, [])

    async def test_enabling_an_uplink_probes_its_counted_addresses(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.set_uplink_enabled("lab1", 4242, False)
        self.host.probes.clear()

        await self.service.set_uplink_enabled("lab1", 4242, True)

        self.assertEqual(self.host.probes, [("lab1", ["10.77.0.1", "10.77.0.2"])])

    async def test_each_keepalive_tick_probes_the_counted_addresses_until_the_uplink_is_removed(self) -> None:
        self.use_service(keepalive_interval=0.01)
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.settle(0.1)

        self.assertGreaterEqual(len(self.host.probes), 3)
        self.assertEqual({tuple(addresses) for _, addresses in self.host.probes}, {("10.77.0.1", "10.77.0.2")})

        await self.service.remove_uplink("lab1", 4242)
        probed = len(self.host.probes)
        await self.settle(0.1)
        self.assertEqual(len(self.host.probes), probed)

    async def test_an_equipment_keepalive_tick_still_probes_the_counted_addresses(self) -> None:
        self.use_service(keepalive_interval=0.01)
        await self.join_both()
        await self.service.add_uplink("lab1", "equipment", "192.0.2.2", 4242)
        await self.settle(0.1)

        self.assertGreaterEqual(len(self.host.probes), 3)
        self.assertEqual({tuple(addresses) for _, addresses in self.host.probes}, {("10.77.0.1", "10.77.0.2")})

    async def test_a_disabled_uplink_sends_no_probe_on_a_tick_or_on_a_join(self) -> None:
        self.use_service(keepalive_interval=0.01)
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.set_uplink_enabled("lab1", 4242, False)
        self.host.probes.clear()

        await join_cross_connect(self.service, "lab1", "k3", "r1", "r1-eth1")
        await self.settle(0.1)

        self.assertEqual(self.host.probes, [])


@pytest.mark.unit
class UplinkIdentityTests(ServiceCase):
    """An Uplink is named by its VNI: the service refuses a VNI in use and keeps each Uplink's pieces apart."""

    async def test_the_uplinks_are_held_by_cross_connect_and_vni(self) -> None:
        await self.join_both()

        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        self.assertEqual(list(self.service.uplinks), ["lab1"])
        self.assertEqual(list(self.service.uplinks[CrossConnectName("lab1")]), [4242])
        self.assertEqual(list(self.keepalives()), [4242])

    async def test_the_listing_gives_a_list_of_uplinks_empty_without_one(self) -> None:
        await self.join_both("lab1", ("k1", "k2"))
        await self.join_both("lab2", ("k3", "k4"))
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)

        listing = await self.service.list_cross_connects()

        by_name = {entry["name"]: entry for entry in listing["cross_connects"]}
        self.assertNotIn("uplink", by_name["lab1"])
        self.assertEqual([u["vni"] for u in by_name["lab1"]["uplinks"]], [4242])
        self.assertEqual(by_name["lab2"]["uplinks"], [])

    async def test_removing_the_uplink_leaves_no_state_under_its_vni(self) -> None:
        await self.join_both()
        await self.service.add_uplink("lab1", "server", "192.0.2.2", 4242)
        await self.service.set_uplink_enabled("lab1", 4242, False)
        self.assertTrue((await self.listed_uplink())["disabled"])

        await self.service.remove_uplink("lab1", 4242)

        self.assertEqual(self.service.uplinks, {})
        self.assertNotIn(4242, self.service.keepalives)
        self.assertEqual(self.host.removed, ["lab1"])
