"""Unit tests for the counter sampler on its own: what it hears of each far end and the addresses it sees, with no service around it.

The sampler is given a fake host, the Uplinks it reads, and a clock the tests move.
Each sample is taken by hand.
"""

import unittest
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Set, cast
from unittest.mock import patch

import pytest

from mniplab.constants import KEEPALIVE_INTERVAL
from mniplab.crossconnect.values import CrossConnectName, FarEnd, MemberAddress, Mtu, UplinkKind, Vni
from mniplab.tests.fakes import FakeClock, FakeCrossConnectHost
from mniplab.webserver.cross_connect.sampler import CounterSampler
from mniplab.webserver.cross_connect.values import Member, Uplink, UplinkContext

SERVER = Uplink(kind=UplinkKind.SERVER, far_end=FarEnd("192.0.2.2", 4789), vni=Vni(4242), mtu=Mtu(1450))
EQUIPMENT = Uplink(kind=UplinkKind.EQUIPMENT, far_end=FarEnd("192.0.2.3", 4789), vni=Vni(4243), mtu=Mtu(1450))
MEMBER = Member("k1", "r1", "r1-eth1")
ADDRESS = MemberAddress("10.77.0.1")


@pytest.mark.unit
class CounterSamplerTests(unittest.IsolatedAsyncioTestCase):
    """The sampler dates growth at each sample and reads the far end's state from it.

    Attributes:
        host: The fake host whose counters the sampler reads.
        clock: The clock the sampler reads.
        silenced: The VNIs of Uplinks that are switched off.
        blocked: The VNIs of Uplinks RSTP blocks.
    """

    async def asyncSetUp(self) -> None:
        self.host = FakeCrossConnectHost()
        self.clock = FakeClock(1000.0)
        self.uplinks: Dict[CrossConnectName, Dict[Vni, Uplink]] = {
            CrossConnectName("lab1"): {Vni(4242): SERVER, Vni(4243): EQUIPMENT}}
        self.silenced: Set[int] = set()
        self.blocked: Set[int] = set()
        self.sampler = self.make_sampler()

    def make_sampler(self, **options: Any) -> CounterSampler:
        """Build a sampler over the test's Uplinks, clock and switches."""
        context = UplinkContext(cast(Any, self.host), self.uplinks, self.silenced, self.serial, self.clock)
        return CounterSampler(context, self.blocked.__contains__, **options)

    @asynccontextmanager
    async def serial(self) -> AsyncIterator[None]:
        yield

    def test_the_interval_is_a_third_of_the_keepalive_interval_and_the_window_is_three_of_them(self) -> None:
        self.assertEqual(self.sampler.interval, KEEPALIVE_INTERVAL / 3)
        self.assertEqual(self.sampler.window, KEEPALIVE_INTERVAL * 3)
        slow = self.make_sampler(keepalive_interval=20.0)
        self.assertEqual((slow.interval, slow.window), (20.0 / 3, 60.0))
        self.assertEqual(self.make_sampler(interval=0.2).interval, 0.2)

    async def test_a_server_uplink_is_down_before_it_is_heard_up_while_it_grows_and_down_after_the_window(self) -> None:
        self.assertEqual(self.sampler.far_end(Vni(4242), SERVER), ("down", None))
        await self.sampler.zero(CrossConnectName("lab1"), Vni(4242), SERVER)
        self.host.keepalives = {"lab1": 1}
        await self.sampler.sample()
        self.assertEqual(self.sampler.far_end(Vni(4242), SERVER), ("up", 0))

        self.clock.now += self.sampler.window
        self.assertEqual(self.sampler.far_end(Vni(4242), SERVER), ("up", 45))
        self.clock.now += 1
        self.assertEqual(self.sampler.far_end(Vni(4242), SERVER), ("down", 46))

    async def test_equipment_reads_no_frames_yet_then_up_for_good(self) -> None:
        self.assertEqual(self.sampler.far_end(Vni(4243), EQUIPMENT), ("no_frames_yet", None))
        await self.sampler.zero(CrossConnectName("lab1"), Vni(4243), EQUIPMENT)
        self.host.frames = {"xu-4243": 1}
        await self.sampler.sample()
        self.clock.now += 600

        self.assertEqual(self.sampler.far_end(Vni(4243), EQUIPMENT), ("up", 600))

    async def test_a_count_that_falls_is_a_new_baseline_not_growth(self) -> None:
        self.host.keepalives = {"lab1": 5}
        await self.sampler.sample()
        self.host.keepalives = {"lab1": 0}
        await self.sampler.sample()

        self.assertEqual(self.sampler.far_end(Vni(4242), SERVER), ("down", None))

    async def test_a_failed_sample_is_logged_and_the_next_one_still_comes(self) -> None:
        with patch.object(self.host, "rx_packets", side_effect=[OSError("the host refused")] + [0] * 10):
            with self.assertLogs("mniplab.webserver.cross_connect.sampler", level="WARNING") as logs:
                await self.sampler.sample()
            self.host.keepalives = {"lab1": 1}
            await self.sampler.sample()
            self.host.keepalives = {"lab1": 2}
            await self.sampler.sample()

        self.assertIn("the host refused", "\n".join(logs.output))
        self.assertEqual(self.sampler.far_end(Vni(4242), SERVER)[0], "up")

    async def test_counted_addresses_are_seen_while_they_grow_and_for_the_window_after(self) -> None:
        pairs = {(MEMBER, ADDRESS)}
        self.assertTrue(await self.sampler.count(CrossConnectName("lab1"), Vni(4242), pairs))
        self.assertEqual(self.sampler.addresses(Vni(4242)), ["10.77.0.1"])
        self.host.address_hits = {4242: {"10.77.0.1": 4}}
        await self.sampler.sample()
        self.assertEqual(self.sampler.seen(Vni(4242)), [(MEMBER, ADDRESS)])

        self.clock.now += self.sampler.window
        self.assertEqual(len(self.sampler.seen(Vni(4242))), 1)
        self.clock.now += 1
        self.assertEqual(self.sampler.seen(Vni(4242)), [])

    async def test_a_rebuild_of_the_flows_keeps_growth_seen_and_drops_pairs_no_longer_counted(self) -> None:
        other = Member("k2", "r1", "r1-eth1")
        await self.sampler.count(CrossConnectName("lab1"), Vni(4242), {(MEMBER, ADDRESS), (other, MemberAddress("10.77.0.2"))})
        self.host.address_hits = {4242: {"10.77.0.1": 4, "10.77.0.2": 3}}
        await self.sampler.sample()

        self.host.address_hits = {4242: {"10.77.0.1": 0}}  # the rebuilt flows count from zero
        rebuilt = await self.sampler.count(CrossConnectName("lab1"), Vni(4242), {(MEMBER, ADDRESS)})

        self.assertTrue(rebuilt)
        self.assertEqual(self.sampler.seen(Vni(4242)), [(MEMBER, ADDRESS)])
        self.assertFalse(await self.sampler.count(CrossConnectName("lab1"), Vni(4242), {(MEMBER, ADDRESS)}))

    async def test_growth_on_a_switched_off_or_blocked_uplink_is_not_news(self) -> None:
        await self.sampler.count(CrossConnectName("lab1"), Vni(4242), {(MEMBER, ADDRESS)})
        for off in (self.silenced, self.blocked):
            off.add(4242)
            self.host.address_hits = {4242: {"10.77.0.1": self.host.address_hits.get(4242, {}).get("10.77.0.1", 0) + 1}}
            await self.sampler.sample()
            self.assertEqual(self.sampler.seen(Vni(4242)), [])
            off.discard(4242)

    async def test_clearing_and_forgetting_drop_what_was_seen_and_heard(self) -> None:
        await self.sampler.count(CrossConnectName("lab1"), Vni(4242), {(MEMBER, ADDRESS)})
        self.host.address_hits = {4242: {"10.77.0.1": 1}}
        self.host.keepalives = {"lab1": 1}
        await self.sampler.zero(CrossConnectName("lab1"), Vni(4242), SERVER)
        self.host.keepalives = {"lab1": 2}
        await self.sampler.sample()

        self.sampler.clear_seen(Vni(4242))
        self.assertEqual(self.sampler.seen(Vni(4242)), [])
        self.assertEqual(self.sampler.far_end(Vni(4242), SERVER)[0], "up")
        self.sampler.forget(Vni(4242))
        self.assertEqual(self.sampler.far_end(Vni(4242), SERVER), ("down", None))
        self.assertEqual(self.sampler.addresses(Vni(4242)), [])
