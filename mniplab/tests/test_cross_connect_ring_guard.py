"""Unit tests for the ring guard on its own: its rule for cutting an Uplink that closed a ring, with no service around it.

The guard is given a fake host, two server Uplinks on one Cross-connect (4243 the
newer), a clock the tests move, and a ``disable`` that records the cut as the
service's does. Each tick is taken by hand.
"""

import asyncio
import unittest
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional, Set, Tuple, cast
from unittest.mock import patch

import pytest

from mniplab.crossconnect.values import CrossConnectName, FarEnd, Mtu, UplinkKind, Vni
from mniplab.tests.fakes import FakeClock, FakeCrossConnectHost
from mniplab.webserver.cross_connect.ring_guard import RingGuard
from mniplab.webserver.cross_connect.values import Uplink, UplinkContext


def server(vni: int) -> Uplink:
    """Return a server Uplink with this VNI."""
    return Uplink(kind=UplinkKind.SERVER, far_end=FarEnd(f"192.0.2.{vni - 4240}", 4789), vni=Vni(vni), mtu=Mtu(1450))


#: Count the probes returned as ``(read, confirm)``; ``None`` reads fail; a bare int has no confirming read.
Read = Optional[int]


@pytest.mark.unit
class RingGuardTests(unittest.IsolatedAsyncioTestCase):
    """The guard reads the returned probes each tick and cuts the newest enabled Uplink by the run of suspect intervals.

    Attributes:
        host: The fake host; its ``ring_returns`` are what the probes returned.
        clock: The clock the guard reads.
        uplinks: The Uplinks the guard watches.
        disabled: The VNIs cut so far.
    """

    async def asyncSetUp(self) -> None:
        self.host = FakeCrossConnectHost()
        self.clock = FakeClock(1000.0)
        self.uplinks: Dict[CrossConnectName, Dict[Vni, Uplink]] = {
            CrossConnectName("lab1"): {Vni(4242): server(4242), Vni(4243): server(4243)}}
        self.disabled: Set[int] = set()
        self.cut: List[int] = []
        self.guard = self.make_guard()
        for vni in (4242, 4243):
            self.guard.touch(Vni(vni))
        await self.guard.sync_flows(CrossConnectName("lab1"))

    def make_guard(self, **options: Any) -> RingGuard:
        """Build a guard over the test's Uplinks, with its confirm wait short unless given."""
        options.setdefault("confirm_seconds", 0.0)
        options.setdefault("on_blocked", lambda vni: None)
        context = UplinkContext(cast(Any, self.host), self.uplinks, self.disabled, self.serial, self.clock)
        return RingGuard(context, self.disable, rstp=lambda: True, **options)

    async def fresh_guard(self, **options: Any) -> RingGuard:
        """Build a guard as :meth:`make_guard` does, with both Uplinks just changed and their ring flows made."""
        guard = self.make_guard(**options)
        for vni in (4242, 4243):
            guard.touch(Vni(vni))
        await guard.sync_flows(CrossConnectName("lab1"))
        return guard

    @asynccontextmanager
    async def serial(self) -> AsyncIterator[None]:
        yield

    async def disable(self, name: str, vni: int) -> None:
        """Cut an Uplink as the service does: switch it off and start the Cross-connect's run again."""
        self.disabled.add(vni)
        self.cut.append(vni)
        self.guard.restart(CrossConnectName(name))

    async def tick(self, count: Read, confirm: Optional[Read] = ...) -> None:  # type: ignore[assignment]
        """Take one tick, the probes returned so far being ``count``; ``confirm`` is what the confirming read finds, if growth leads to one."""
        self.host.ring_returns["lab1"] = count if confirm is ... else [count, confirm]
        await self.guard.tick()

    # The rule, as sequences of ticks

    async def test_the_run_of_intervals_decides_the_cut(self) -> None:
        # (label, fresh seconds, ticks as (count, confirm), VNIs cut)
        cases: List[Tuple[str, float, List[Tuple[Read, Any]], List[int]]] = [
            ("a new Uplink is cut when the count first grows and the confirming read grows", 60.0,
             [(0, ...), (1, 2)], [4243]),
            ("an old Uplink is left when growth stops first", 0.0,
             [(1, ...), (2, ...), (2, ...), (2, ...)], []),
            ("an old Uplink is cut after three growing intervals", 0.0,
             [(1, ...), (2, ...), (3, 4)], [4243]),
            ("a pause in the growth restarts the wait", 0.0,
             [(1, ...), (2, ...), (2, ...), (3, ...), (4, ...)], []),
            ("a new Uplink is cut on the second unread interval", 60.0,
             [(None, ...), (None, ...)], [4243]),
            ("an old Uplink is cut on the third suspect interval, unread or growing", 0.0,
             [(None, ...), (1, ...), (None, ...)], [4243]),
            ("a good read with no growth ends a run of unread intervals", 60.0,
             [(None, ...), (0, ...), (None, ...)], []),
            ("growth that does not grow again after the wait cuts nothing and ends the run", 60.0,
             [(0, ...), (1, 1)], []),
            ("a confirming read that fails counts as confirmation", 60.0,
             [(0, ...), (1, None)], [4243]),
            ("a steady count cuts nothing", 60.0,
             [(5, ...), (5, ...), (5, ...)], []),
            ("a count that falls with a rebuild is not a ring", 60.0,
             [(5, ...), (0, ...)], []),
        ]
        for label, fresh, ticks, cut in cases:
            with self.subTest(label):
                await self.asyncSetUp()
                self.guard = await self.fresh_guard(fresh_seconds=fresh)
                for count, confirm in ticks:
                    await self.tick(count, confirm)
                self.assertEqual(self.cut, cut)

    async def test_failed_reads_alone_cut_an_old_uplink_at_patience_with_no_confirm_probes(self) -> None:
        self.guard = await self.fresh_guard(fresh_seconds=0.0, confirm_seconds=5.0)  # a confirm round would overrun
        self.host.ring_probes.clear()

        for _ in range(3):
            await asyncio.wait_for(self.tick(None), 1)

        self.assertEqual(self.cut, [4243])
        self.assertEqual(self.host.ring_probes, [])

    async def test_an_unread_count_keeps_the_baseline_counts_as_suspect_and_sends_no_probe(self) -> None:
        self.guard = await self.fresh_guard(fresh_seconds=0.0)
        await self.tick(1)
        probes = len(self.host.ring_probes)

        await self.tick(None)

        self.assertEqual(len(self.host.ring_probes), probes)
        self.assertEqual(self.cut, [])

        await self.tick(None)

        self.assertEqual(self.cut, [4243])

    async def test_the_count_is_read_before_the_intervals_probes_are_sent(self) -> None:
        order: List[str] = []

        def read(name: str, skip: Any = ()) -> int:
            order.append("read")
            return 0

        with patch.object(self.host, "ring_return_count", read), patch.object(
                self.host, "send_ring_probe", side_effect=lambda *args: order.append("send")):
            await self.guard.tick()

        self.assertEqual(order, ["read", "send", "send"])

    async def test_the_probe_goes_into_each_enabled_uplink_only(self) -> None:
        self.disabled.add(4243)
        self.host.ring_probes.clear()

        await self.guard.tick()

        self.assertEqual(self.host.ring_probes, [("lab1", "xu-4242")])

    # What the service tells it

    async def test_freshness_is_judged_at_the_first_suspect_interval_of_the_run(self) -> None:
        self.guard = await self.fresh_guard(fresh_seconds=30.0)
        self.clock.now += 25.0

        await self.tick(None)
        self.clock.now += 100.0  # long past the window when the run reaches its second interval
        await self.tick(None)

        self.assertEqual(self.cut, [4243])

    async def test_enabling_an_uplink_makes_it_fresh_again(self) -> None:
        self.guard = await self.fresh_guard(fresh_seconds=30.0)
        self.clock.now += 60.0
        await self.tick(1)
        self.assertEqual(self.cut, [])

        self.guard.touch(Vni(4243))  # Enabled just now
        self.guard.restart(CrossConnectName("lab1"))
        await self.tick(2)
        await self.tick(3, 4)

        self.assertEqual(self.cut, [4243])

    async def test_the_uplink_changed_last_is_the_newest_not_the_last_added(self) -> None:
        self.clock.now += 1.0
        self.guard.touch(Vni(4242))

        await self.tick(1)
        await self.tick(2, 3)

        self.assertEqual(self.cut, [4242])

    async def test_a_restart_makes_the_next_good_read_the_baseline_and_ends_the_run(self) -> None:
        self.guard = await self.fresh_guard(fresh_seconds=0.0)
        await self.tick(1)
        await self.tick(2)

        self.guard.restart(CrossConnectName("lab1"))
        await self.tick(9)

        self.assertEqual(self.cut, [])

    async def test_after_a_cut_the_next_good_read_is_the_baseline_not_growth(self) -> None:
        self.guard = await self.fresh_guard(fresh_seconds=0.0)
        reads = iter([1, 2, 3, 4, 40])

        with patch.object(self.host, "ring_return_count", lambda name, skip=(): next(reads)):
            for _ in range(3):
                await self.guard.tick()

        self.assertEqual(self.cut, [4243])
        self.assertTrue(self.guard.ring_found(Vni(4243)))

    async def test_a_failed_reread_after_a_cut_does_not_lead_to_a_second_cut(self) -> None:
        reads = iter([4, 5, None, 9])

        with patch.object(self.host, "ring_return_count", lambda name, skip=(): next(reads)):
            await self.guard.tick()
            await self.guard.tick()

        self.assertEqual(self.cut, [4243])

    async def test_a_blocked_server_uplink_is_never_cut_and_its_probes_are_left_out_of_the_count(self) -> None:
        skipped: List[Any] = []
        self.host.blocked.add("xu-4243")
        seen: List[int] = []
        self.guard = self.make_guard(on_blocked=seen.append)

        def read(name: str, skip: Any = ()) -> int:
            skipped.append(list(skip))
            return 0

        with patch.object(self.host, "ring_return_count", read):
            await self.guard.tick()

        self.assertEqual(skipped, [["xu-4243"]])
        self.assertTrue(self.guard.rstp_blocked(Vni(4243)))
        self.assertFalse(self.guard.rstp_blocked(Vni(4242)))
        self.assertEqual(seen, [4243])
        self.host.blocked.clear()
        await self.guard.tick()
        self.assertFalse(self.guard.rstp_blocked(Vni(4243)))

    async def test_a_cross_connect_with_one_uplink_is_never_cut(self) -> None:
        del self.uplinks[CrossConnectName("lab1")][Vni(4243)]

        await self.tick(3)
        await self.tick(4)
        await self.tick(5)

        self.assertEqual(self.cut, [])

    async def test_a_candidate_disabled_during_the_wait_leaves_nothing_more_to_cut(self) -> None:
        self.guard = self.make_guard(confirm_seconds=0.2)
        await self.tick(0)
        self.host.ring_returns["lab1"] = [1, 2]

        task = asyncio.create_task(self.guard.tick())
        await asyncio.sleep(0.05)
        self.disabled.add(4243)
        await task

        self.assertEqual(self.cut, [])

    async def test_forgetting_an_uplink_and_a_cross_connect_drops_what_was_kept(self) -> None:
        await self.tick(1, 2)
        self.assertTrue(self.guard.ring_found(Vni(4243)))

        self.guard.forget_uplink(Vni(4243))
        self.guard.forget(CrossConnectName("lab1"))

        self.assertFalse(self.guard.ring_found(Vni(4243)))

    async def test_the_flows_follow_the_uplinks_and_a_cross_connect_with_none_has_no_run(self) -> None:
        self.assertEqual(self.host.ring_flows, [("lab1", ["xu-4242", "xu-4243"])])

        self.uplinks[CrossConnectName("lab1")].clear()
        await self.guard.sync_flows(CrossConnectName("lab1"))

        self.assertEqual(self.host.ring_flows[-1], ("lab1", []))
