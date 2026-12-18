"""Unit tests for a Cross-connect's Uplink: its VXLAN device, rules and keepalive.

An Uplink is a Linux ``vxlan`` device added as a port on the Cross-connect's
bridge, with an nftables table that sets the outer source port and an iptables
or ip6tables rule that drops datagrams from any address but the far end. These
tests drive the module against fakes for ``ip``, ``ovs-vsctl``, ``nft``,
``iptables``, ``ip6tables`` and ``ethtool``, so what is asserted is what the host
would be left holding. The keepalive is a frame sent by packet-out and counted by a flow.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import socket
import subprocess
import unittest
import zlib
from typing import List, Tuple
from unittest.mock import MagicMock, patch

import pytest

from mniplab.crossconnect import bridge, firewall, flows, frames, naming, stp, uplink
from mniplab.constants import VNI_MAX
from mniplab.crossconnect.values import CrossConnectName, FarEnd, HostEnd, MemberAddress, Mtu, UplinkSpec, Vni
from mniplab.errors import LinkError
from mniplab.tests.fakes import FakeEthtool, FakeFirewall, fake_raw_frames, fake_root_namespace
from mniplab.webserver.cross_connect import keepalive_loop


#: The VNI each test Cross-connect's Uplink gets from ``add``, so Uplinks made together never share one.
VNIS = {'lab1': 4242, 'lab2': 4243, 'lab10': 42420, 'ix-1': 4245}


class UplinkCase(unittest.TestCase):
    """Runs each test against a fresh fake host, with one Cross-connect ``lab1`` joined by one end.

    Attributes:
        firewall: The fake ``nft``, ``iptables`` and ``ip6tables``.
        ethtool: The fake ``ethtool``, which records the offload changes made.
        kernel: The fake ``ip``.
        ovs: The fake ``ovs-vsctl``.
    """

    def setUp(self) -> None:
        self.firewall = FakeFirewall()
        self.ethtool = FakeEthtool()
        self.kernel, self.ovs = fake_root_namespace(self, firewall=self.firewall, ethtool=self.ethtool)
        self.kernel.add_host_end('ab12-xi0')
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

    def add(self, name: str = 'lab1', far_end: str = '192.0.2.2', vni: int | None = None,
            port: int = 4789, mtu: int = 1450, local: str | None = None,
            others: List[FarEnd] | None = None, equipment: bool = False, rstp: bool = True) -> None:
        spec = UplinkSpec(Vni(vni or VNIS.get(name, 4242)), FarEnd(far_end, port), Mtu(mtu), local)
        uplink.add_uplink(CrossConnectName(name), spec, others=others or [], equipment=equipment, rstp=rstp)

    def chain(self, command: str = 'iptables') -> List[List[str]]:
        """Return the sender filter's rules on one firewall tool, in order, or [] when it holds none."""
        return [list(rule) for rule in self.firewall.chains[command].get('MNIPLAB-XU', [])]

    def accept(self, far_end: str, port: int = 4789) -> List[str]:
        """Return the sender filter's ACCEPT for one far end's port, as the chain holds it."""
        return ['-p', 'udp', '--dport', str(port), '-s', far_end, '-j', 'ACCEPT']

    def drop(self, port: int = 4789) -> List[str]:
        """Return the sender filter's DROP for one UDP port, as the chain holds it."""
        return ['-p', 'udp', '--dport', str(port), '-j', 'DROP']

    def jump(self) -> List[str]:
        """Return the INPUT rule that sends UDP to the sender filter's chain, as the firewall lists it."""
        return ['-p', 'udp', '-j', 'MNIPLAB-XU']


@pytest.mark.unit
class NameTests(unittest.TestCase):
    """An Uplink's device takes its VNI behind the prefix, and fits the interface name limit."""

    def test_the_device_name_carries_the_vni_behind_the_prefix(self) -> None:
        self.assertEqual(naming.uplink_device(Vni(4242)), 'xu-4242')

    def test_the_largest_vni_is_still_a_legal_device_name(self) -> None:
        self.assertLessEqual(len(naming.uplink_device(Vni(VNI_MAX))), 15)

    def test_each_purpose_has_its_own_cookie_per_vni(self) -> None:
        cookies = {
            flows.counter_cookie(Vni(4242)), flows.keepalive_cookie(Vni(4242)),
            flows.counter_cookie(Vni(4243)), flows.keepalive_cookie(Vni(4243)),
        }

        self.assertEqual(len(cookies), 4)
        self.assertEqual(flows.keepalive_cookie(Vni(4242)), zlib.crc32(b'keepalive 4242'))


@pytest.mark.unit
class AddUplinkTests(UplinkCase):
    """Adding an Uplink makes a VXLAN port on the bridge, with its rewrite and its sender filter."""

    def test_the_device_is_a_vxlan_port_on_the_bridge_with_no_learning_and_its_mtu(self) -> None:
        self.add()

        self.assertEqual(self.kernel.vxlans['xu-4242'], [
            'id', '4242', 'remote', '192.0.2.2', 'dstport', '4789', 'nolearning',
        ])
        self.assertEqual(self.kernel.mtus['xu-4242'], 1450)
        self.assertIn('xu-4242', self.ovs.members('xc-lab1'))
        self.assertIn('xu-4242', self.kernel.up)

    def test_transmit_checksum_offload_is_turned_off_on_the_device_before_it_is_brought_up(self) -> None:
        self.add()

        self.assertEqual(self.ethtool.attempts, [(('-K', 'xu-4242', 'tx', 'off'), False)])

    def test_a_refused_offload_change_takes_the_uplink_back_down(self) -> None:
        self.ethtool.refuse = True

        with self.assertRaisesRegex(LinkError, 'ethtool -K xu-4242 tx off'):
            self.add()

        self.assertNotIn('xu-4242', self.kernel.devices)
        self.assertNotIn('xu-4242', self.kernel.up)
        self.assertEqual(self.firewall.tables, {})
        self.assertEqual(self.ovs.members('xc-lab1'), ['ab12-xi0'])

    def test_the_local_end_is_given_when_the_host_holds_the_address(self) -> None:
        self.add(local='192.0.2.1')

        self.assertEqual(self.kernel.vxlans['xu-4242'][-2:], ['local', '192.0.2.1'])

    def test_the_rewrite_sets_the_outer_source_port_for_datagrams_to_the_far_end(self) -> None:
        self.add()

        script = self.firewall.tables[('ip', 'mniplab_xu_4242')]
        self.assertIn('hook output priority raw', script)
        self.assertIn('ip daddr 192.0.2.2 udp dport 4789 udp sport set 4789', script)
        self.assertIn('comment "mniplab-xu-4242"', script)

    def test_the_sender_filter_drops_port_datagrams_from_any_address_but_the_far_end(self) -> None:
        self.add()

        self.assertEqual(self.firewall.rules['iptables'], [self.jump()])
        self.assertEqual(self.chain(), [self.accept('192.0.2.2'), self.drop()])
        self.assertEqual(self.firewall.rules['ip6tables'], [])

    def test_an_ipv6_far_end_uses_the_ip6_table_and_ip6tables(self) -> None:
        self.add(far_end='2001:db8::2', mtu=1430)

        self.assertIn(('ip6', 'mniplab_xu_4242'), self.firewall.tables)
        self.assertIn('ip6 daddr 2001:db8::2 udp dport 4789', self.firewall.tables[('ip6', 'mniplab_xu_4242')])
        self.assertEqual(self.firewall.rules['iptables'], [])
        self.assertEqual(self.firewall.rules['ip6tables'], [self.jump()])
        self.assertEqual(self.chain('ip6tables'), [self.accept('2001:db8::2'), self.drop()])
        self.assertEqual(self.kernel.mtus['xu-4242'], 1430)

    def test_a_hyphenated_name_leaves_the_table_and_device_named_by_the_vni(self) -> None:
        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('ix-1'))

        self.add(name='ix-1')

        self.assertIn(('ip', 'mniplab_xu_4245'), self.firewall.tables)
        self.assertEqual(self.kernel.vxlans['xu-4245'][0:2], ['id', '4245'])

    def test_an_uplink_on_a_cross_connect_with_no_bridge_is_refused(self) -> None:
        with self.assertRaises(LinkError):
            self.add(name='nobridge')

        self.assertEqual(self.firewall.tables, {})

    def test_a_failure_part_way_takes_back_everything_the_uplink_made(self) -> None:
        with patch('mniplab.crossconnect.firewall.sync_sender_filter', side_effect=LinkError('filter refused')):
            with self.assertRaises(LinkError):
                self.add()

        self.assertNotIn('xu-4242', self.kernel.devices)
        self.assertEqual(self.firewall.tables, {})
        self.assertEqual(self.firewall.rules['iptables'], [])
        self.assertEqual(self.firewall.chains['iptables'], {})
        self.assertEqual(self.ovs.members('xc-lab1'), ['ab12-xi0'])

    def test_a_failed_cleanup_still_rebuilds_the_filter_and_the_first_failure_is_reported(self) -> None:
        rebuilt: List[List[FarEnd]] = []
        others = [FarEnd('192.0.2.2', 4789)]

        def refuse_the_new(uplinks: List[FarEnd]) -> None:
            if len(uplinks) > len(others):
                raise LinkError('filter refused')
            rebuilt.append(list(uplinks))

        with patch('mniplab.crossconnect.firewall.sync_sender_filter', side_effect=refuse_the_new), \
                patch('mniplab.crossconnect.uplink.remove_uplink',
                      side_effect=[None, LinkError('cleanup refused')]):
            with self.assertRaises(LinkError) as caught:
                self.add(others=others)

        self.assertIn('filter refused', str(caught.exception))
        self.assertEqual(rebuilt, [others])

    def test_a_leftover_uplink_from_a_server_that_stopped_is_taken_down_before_the_new_one(self) -> None:
        self.add(far_end='192.0.2.2')
        self.kernel.devices.pop('xu-4242')  # the server stopped without removing it
        self.ovs.ports.pop('xu-4242')
        self.kernel.vxlans.pop('xu-4242')

        self.add(far_end='192.0.2.9')

        self.assertEqual(list(self.firewall.tables), [('ip', 'mniplab_xu_4242')])
        self.assertIn('ip daddr 192.0.2.9 ', self.firewall.tables[('ip', 'mniplab_xu_4242')])
        self.assertEqual(self.chain(), [self.accept('192.0.2.9'), self.drop()])

    def test_the_sender_filter_is_in_place_before_the_device_comes_up(self) -> None:
        up_at_sync: List[bool] = []
        real = firewall.sync_sender_filter

        def record(uplinks: List[FarEnd]) -> None:
            up_at_sync.append('xu-4242' in self.kernel.up)
            real(uplinks)

        with patch('mniplab.crossconnect.firewall.sync_sender_filter', side_effect=record):
            self.add()

        self.assertEqual(up_at_sync, [False])
        self.assertIn('xu-4242', self.kernel.up)


@pytest.mark.unit
class UplinkRstpTests(UplinkCase):
    """A server Uplink takes part in RSTP; an equipment Uplink gets a BPDU drop before it is added."""

    def tc_calls(self) -> List[str]:
        return [command for command in self.ovs.commands if command.startswith('tc ')]

    def test_a_server_uplink_gets_no_filter_and_no_port_option(self) -> None:
        self.add()

        self.assertEqual([c for c in self.tc_calls() if 'xu-4242' in c], [])
        self.assertNotIn(('Port', 'xu-4242'), self.ovs.options)

    def test_an_equipment_uplink_has_its_bpdu_drop_before_its_add_port(self) -> None:
        self.add(equipment=True)

        commands = self.ovs.commands
        mine = [i for i, c in enumerate(commands) if c.startswith('tc ') and 'xu-4242' in c]
        added = next(i for i, c in enumerate(commands) if 'add-port' in c and 'xu-4242' in c)
        self.assertEqual(len(mine), 3)
        self.assertLess(max(mine), added)
        self.assertEqual(commands[mine[0]], 'tc qdisc replace dev xu-4242 clsact')
        self.assertIn('flower dst_mac 01:80:c2:00:00:00 action drop', commands[mine[1]])
        self.assertIn(' ingress ', commands[mine[1]])
        self.assertIn(' egress ', commands[mine[2]])

    def test_with_rstp_off_an_equipment_uplink_gets_no_filter(self) -> None:
        self.add(equipment=True, rstp=False)

        self.assertEqual([c for c in self.tc_calls() if 'xu-4242' in c], [])


@pytest.mark.unit
class HubPriorityTests(UplinkCase):
    """The hub's bridge takes RSTP priority 16384 so it is root, and gives it up when it stops being a hub."""

    def priority(self) -> str | None:
        return self.ovs.options.get(('Bridge', 'xc-lab1'), {}).get('other_config:rstp-priority')

    def test_a_hub_gets_priority_16384(self) -> None:
        stp.set_hub_priority(CrossConnectName('lab1'), True)

        self.assertEqual(self.priority(), '16384')

    def test_a_cross_connect_that_is_no_longer_a_hub_has_the_setting_removed(self) -> None:
        stp.set_hub_priority(CrossConnectName('lab1'), True)
        stp.set_hub_priority(CrossConnectName('lab1'), False)

        self.assertIsNone(self.priority())

    def test_removing_the_setting_from_a_bridge_that_never_had_it_is_not_an_error(self) -> None:
        stp.set_hub_priority(CrossConnectName('lab1'), False)

        self.assertIsNone(self.priority())

    def test_a_failed_call_raises_link_error(self) -> None:
        self.ovs.installed = False

        with self.assertRaises(LinkError):
            stp.set_hub_priority(CrossConnectName('lab1'), True)


@pytest.mark.unit
class RstpRootTests(UplinkCase):
    """A bridge's RSTP root reads as the root's priority and whether the bridge is that root."""

    OWN = '8.000.0a0000000001'

    def report(self, bridge_id: str, root_id: str) -> None:
        self.ovs.bridge_rstp['xc-lab1'] = (bridge_id, root_id)

    def test_the_root_reads_as_its_priority_and_whether_this_bridge_is_it_and_nothing_unreadable_reads_at_all(self) -> None:
        for root_id, expected in (
            ('4.000.0a0000000002', (16384, False)),
            (self.OWN, (32768, True)),
            ('unknown', None),
        ):
            with self.subTest(root=root_id):
                self.report(self.OWN, root_id)
                self.assertEqual(stp.rstp_root(CrossConnectName('lab1')), expected)

        with self.subTest(case='no status reported'):
            self.ovs.bridge_rstp.clear()
            self.assertIsNone(stp.rstp_root(CrossConnectName('lab1')))

        with self.subTest(case='failed read'):
            self.report(self.OWN, self.OWN)
            self.kernel.fail_next('ovs-vsctl', error=subprocess.TimeoutExpired('ovs-vsctl', 10))
            self.assertIsNone(stp.rstp_root(CrossConnectName('lab1')))


@pytest.mark.unit
class UplinkIsRootPortTests(UplinkCase):
    """A server Uplink is the root port when RSTP reports its role as Root."""

    def setUp(self) -> None:
        super().setUp()
        self.add()

    def test_only_the_root_role_is_the_root_port(self) -> None:
        for role, expected in (('Root', True), ('Designated', False), ('Alternate', False)):
            with self.subTest(role=role):
                self.ovs.rstp_status['xu-4242'] = (role, 'Forwarding')
                self.assertEqual(stp.uplink_is_root_port('xu-4242'), expected)

        with self.subTest(case='no status reported'):
            self.ovs.rstp_status.clear()
            self.assertFalse(stp.uplink_is_root_port('xu-4242'))


@pytest.mark.unit
class UplinkBlockedTests(UplinkCase):
    """A server Uplink is blocked when RSTP reports it Alternate or Backup and Discarding."""

    def setUp(self) -> None:
        super().setUp()
        self.add()

    def test_only_alternate_and_backup_ports_that_are_discarding_are_blocked(self) -> None:
        for role, state, expected in (
            ('Alternate', 'Discarding', True), ('Backup', 'Discarding', True),
            ('Root', 'Forwarding', False), ('Designated', 'Forwarding', False),
            ('Alternate', 'Forwarding', False), ('Designated', 'Discarding', False),
            ('Disabled', 'Discarding', False),
        ):
            with self.subTest(role=role, state=state):
                self.ovs.rstp_status['xu-4242'] = (role, state)
                self.assertEqual(stp.uplink_blocked('xu-4242'), expected)

        with self.subTest(case='no status reported'):
            self.ovs.rstp_status.clear()
            self.assertFalse(stp.uplink_blocked('xu-4242'))
            self.assertFalse(stp.uplink_blocked('xu-9999'))

        with self.subTest(case='failed read'):
            self.ovs.rstp_status['xu-4242'] = ('Alternate', 'Discarding')
            self.kernel.fail_next('ovs-vsctl', error=subprocess.TimeoutExpired('ovs-vsctl', 10))
            self.assertFalse(stp.uplink_blocked('xu-4242'))


@pytest.mark.unit
class SenderFilterTests(UplinkCase):
    """The sender filter is one chain per firewall tool: an ACCEPT per Uplink, then a DROP per port in use, behind one INPUT jump.

    Each Uplink on the host is passed to the add as ``others``, and a sync to
    the Uplinks given rebuilds the whole chain, so Uplinks to different far
    ends can share a port without either dropping the other's far end.
    """

    def add_second_on(self, far_end: str, port: int = 4789, first: FarEnd = FarEnd('192.0.2.2', 4789)) -> None:
        """Make a second Cross-connect with its own end and Uplink to a far end, the first Uplink passed as ``others``."""
        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab2'))
        self.add(name='lab2', far_end=far_end, port=port, others=[first])

    def test_a_sync_rebuilds_the_chain_from_the_uplinks_given_with_a_drop_for_each_port_in_use(self) -> None:
        self.add(name='lab1', far_end='192.0.2.2')
        self.add_second_on('192.0.2.3')
        self.assertEqual(self.firewall.rules['iptables'], [self.jump()])
        self.assertEqual(self.chain(), [self.accept('192.0.2.2'), self.accept('192.0.2.3'), self.drop()])

        for uplinks, expected in (
            ([FarEnd('192.0.2.2', 4789), FarEnd('192.0.2.3', 4790)],
             [self.accept('192.0.2.2', 4789), self.accept('192.0.2.3', 4790), self.drop(4789), self.drop(4790)]),
            ([FarEnd('192.0.2.3', 4789)], [self.accept('192.0.2.3'), self.drop()]),
            ([FarEnd('192.0.2.2', 4789)], [self.accept('192.0.2.2'), self.drop(4789)]),
            ([FarEnd('192.0.2.9', 4789)], [self.accept('192.0.2.9'), self.drop()]),
        ):
            with self.subTest(uplinks=uplinks):
                firewall.sync_sender_filter(uplinks)

                self.assertEqual(self.chain(), expected)
                self.assertEqual(self.firewall.rules['iptables'], [self.jump()])

        with self.subTest(uplinks=[]):
            uplink.remove_uplink(CrossConnectName('lab1'), Vni(4242))
            uplink.remove_uplink(CrossConnectName('lab2'), Vni(4243))
            firewall.sync_sender_filter([])

            self.assertEqual(self.firewall.chains['iptables'], {})
            self.assertEqual(self.firewall.rules['iptables'], [])

    def test_a_refused_filter_for_a_new_uplink_leaves_the_others_filter_as_it_was(self) -> None:
        self.add(name='lab1', far_end='192.0.2.2')
        real = firewall.sync_sender_filter

        def refuse_the_new(uplinks: List[FarEnd]) -> None:
            if any(far == '192.0.2.3' for far, _ in uplinks):
                raise LinkError('filter refused')
            real(uplinks)

        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab2'))
        with patch('mniplab.crossconnect.firewall.sync_sender_filter', side_effect=refuse_the_new):
            with self.assertRaises(LinkError):
                self.add(name='lab2', far_end='192.0.2.3', others=[FarEnd('192.0.2.2', 4789)])

        self.assertNotIn('xu-4243', self.kernel.devices)
        self.assertEqual(self.chain(), [self.accept('192.0.2.2'), self.drop()])
        self.assertEqual(self.firewall.rules['iptables'], [self.jump()])

    def test_an_ipv6_uplink_gets_its_chain_on_ip6tables_and_leaves_iptables_alone(self) -> None:
        self.add(name='lab1', far_end='2001:db8::2', mtu=1430)

        self.assertEqual(self.firewall.rules['iptables'], [])
        self.assertEqual(self.chain('iptables'), [])
        self.assertEqual(self.chain('ip6tables'), [self.accept('2001:db8::2'), self.drop()])


@pytest.mark.unit
class RemoveUplinkTests(UplinkCase):
    """Removing an Uplink takes its device, table and port down, and a bridge goes with its last member."""

    def test_removing_takes_the_device_the_table_and_the_port_down(self) -> None:
        self.add()

        uplink.remove_uplink(CrossConnectName('lab1'), Vni(4242))

        self.assertNotIn('xu-4242', self.kernel.devices)
        self.assertEqual(self.firewall.tables, {})
        self.assertEqual(self.ovs.members('xc-lab1'), ['ab12-xi0'])

    def test_removing_twice_is_no_error(self) -> None:
        self.add()

        uplink.remove_uplink(CrossConnectName('lab1'), Vni(4242))
        uplink.remove_uplink(CrossConnectName('lab1'), Vni(4242))

        self.assertEqual(self.firewall.tables, {})

    def test_removing_one_uplink_leaves_the_table_of_a_vni_with_the_same_prefix_alone(self) -> None:
        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab10'))
        self.add(name='lab1', far_end='192.0.2.2')
        self.add(name='lab10', far_end='192.0.2.3', others=[FarEnd('192.0.2.2', 4789)])

        uplink.remove_uplink(CrossConnectName('lab1'), Vni(4242))

        self.assertEqual(list(self.firewall.tables), [('ip', 'mniplab_xu_42420')])
        self.assertIn('xu-42420', self.kernel.devices)

    def test_the_last_member_going_takes_every_uplink_on_its_bridge_and_the_filter_with_the_last_uplink(self) -> None:
        self.add(far_end='192.0.2.2', vni=4242)
        self.add(far_end='192.0.2.3', vni=4250, others=[FarEnd('192.0.2.2', 4789)])
        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab2'))
        self.add(name='lab2', far_end='192.0.2.4', others=[FarEnd('192.0.2.2', 4789), FarEnd('192.0.2.3', 4789)])

        bridge.leave(HostEnd('ab12-xi0'))

        self.assertEqual(bridge.bridges(), ['xc-lab2'])
        self.assertEqual([name for name in self.kernel.devices if name.startswith('xu-')], ['xu-4243'])
        self.assertEqual(list(self.firewall.tables), [('ip', 'mniplab_xu_4243')])

        self.ovs('del-port', 'xc-lab2', 'cd34-xi0')
        bridge.delete_empty_bridges()

        self.assertEqual(bridge.bridges(), [])
        self.assertFalse([name for name in self.kernel.devices if name.startswith('xu-')])
        self.assertEqual(self.firewall.tables, {})
        self.assertEqual(self.firewall.chains['iptables'], {})
        self.assertEqual(self.firewall.rules['iptables'], [])

    def test_a_key_sweep_that_leaves_another_uplink_keeps_the_sender_filter_for_it(self) -> None:
        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab2'))
        self.add(name='lab1', far_end='192.0.2.2')
        self.add(name='lab2', far_end='192.0.2.3', others=[FarEnd('192.0.2.2', 4789)])
        self.ovs('del-port', 'xc-lab1', 'ab12-xi0')

        bridge.delete_empty_bridges()

        self.assertEqual(self.firewall.rules['iptables'], [self.jump()])
        self.assertIn(self.accept('192.0.2.3'), self.chain())

    def test_a_bridge_with_a_member_keeps_its_uplink_when_another_member_leaves(self) -> None:
        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab1'))
        self.add()

        bridge.leave(HostEnd('ab12-xi0'))

        self.assertEqual(bridge.bridges(), ['xc-lab1'])
        self.assertIn('xu-4242', self.kernel.devices)
        self.assertEqual(len(self.firewall.tables), 1)


@pytest.mark.unit
class SweepTests(UplinkCase):
    """Cleanup takes down every Uplink on the host, and a key's sweep only the Uplinks with no member left."""

    def test_the_sweep_takes_down_every_uplink_bridge_filter_and_rule_on_both_firewall_tools(self) -> None:
        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab2'))
        self.add(name='lab1')
        self.add(name='lab2', far_end='2001:db8::3', mtu=1430, others=[FarEnd('192.0.2.2', 4789)])
        flows.install_dhcp_ra_filter(CrossConnectName('lab1'), ['ab12-xi0', 'xu-4242'], ['xu-4242'])

        bridge.sweep()

        self.assertEqual(bridge.bridges(), [])
        self.assertFalse([name for name in self.kernel.devices if name.startswith('xu-')])
        self.assertEqual(self.ovs.flows.get('xc-lab1', []), [])
        self.assertEqual(self.firewall.tables, {})
        self.assertEqual(self.firewall.chains, {'iptables': {}, 'ip6tables': {}})
        self.assertEqual(self.firewall.rules, {'iptables': [], 'ip6tables': []})

    def test_the_uplink_sweep_removes_leftovers_and_leaves_other_rules_and_tables_alone(self) -> None:
        self.add()
        self.kernel.devices['xu-ghost'] = None
        self.firewall.tables[('ip6', 'mniplab_xu_ghost')] = 'leftover\n'
        self.firewall.tables[('inet', 'orbstack')] = 'not ours\n'
        self.firewall.rules['iptables'].append(['-p', 'tcp', '--dport', '22', '-j', 'ACCEPT'])

        uplink.sweep_uplinks()

        self.assertNotIn('xu-ghost', self.kernel.devices)
        self.assertEqual(self.firewall.tables, {('inet', 'orbstack'): 'not ours\n'})
        self.assertEqual(self.firewall.chains['iptables'], {})
        self.assertEqual(self.firewall.rules['iptables'], [['-p', 'tcp', '--dport', '22', '-j', 'ACCEPT']])

    def test_a_host_without_the_firewall_tools_holds_no_uplink_rules_to_remove(self) -> None:
        for tool in ('nft', 'iptables', 'ip6tables'):
            self.kernel.fail_next(tool, error=FileNotFoundError(tool), times=None)

        firewall.remove_uplink_tables()
        firewall.remove_sender_filter()


@pytest.mark.unit
class UplinkLinkStateTests(UplinkCase):
    """An Uplink's device is brought down and up in place: its port, rules and table stay, and a device the kernel does not show counts no frames."""

    def test_a_device_brought_down_keeps_its_port_rewrite_table_and_sender_filter(self) -> None:
        self.add()
        table_before, filter_before = self.chain(), self.firewall.tables.copy()

        bridge.set_link_up('xu-4242', False)

        self.assertNotIn('xu-4242', self.kernel.up)
        self.assertIn('xu-4242', self.kernel.devices)
        self.assertIn('xu-4242', self.ovs.members('xc-lab1'))
        self.assertEqual(self.chain(), table_before)
        self.assertEqual(self.firewall.tables, filter_before)

    def test_a_device_brought_back_up_carries_again(self) -> None:
        self.add()
        bridge.set_link_up('xu-4242', False)

        bridge.set_link_up('xu-4242', True)

        self.assertIn('xu-4242', self.kernel.up)

    def test_a_device_the_kernel_does_not_show_counts_as_nothing_received(self) -> None:
        self.assertEqual(uplink.rx_packets('xu-nothere'), 0)


@pytest.mark.unit
class ServerAddressesTests(UplinkCase):
    """The addresses listed under the Uplink address are this host's global ones: never loopback or link-local."""

    def test_only_global_addresses_are_listed(self) -> None:
        for device, cidr in (('lo', '127.0.0.1/8'), ('lo', '::1/128'), ('lo', '0.250.250.65/32'),
                             ('eth0', '172.17.0.2/16'), ('eth0', 'fe80::42/64'), ('eth0', '2001:db8::5/64')):
            self.kernel.add_address(device, cidr)

        self.assertEqual(uplink.server_addresses(), ['172.17.0.2', '2001:db8::5'])

    def test_a_failed_listing_lists_nothing(self) -> None:
        self.kernel.add_address('eth0', '172.17.0.2/16')
        self.kernel.fail_next('ip', 'addr')

        self.assertEqual(uplink.server_addresses(), [])


@pytest.mark.unit
class LocalAddressTests(UplinkCase):
    """The configured Uplink address is the device's local end only when this host holds it, of the far end's family."""

    def test_the_address_is_the_local_end_only_when_this_host_holds_it_in_the_far_ends_family(self) -> None:
        self.kernel.add_address('eth0', '192.0.2.1/24')
        self.kernel.add_address('eth0', '2001:db8::1/64')

        for configured, far_end, expected in (
            ('192.0.2.1', '192.0.2.2', '192.0.2.1'),
            ('203.0.113.7', '192.0.2.2', None),
            ('2001:db8::1', '192.0.2.2', None),
            (None, '192.0.2.2', None),
        ):
            with self.subTest(configured=configured):
                self.assertEqual(uplink.local_address(configured, FarEnd(far_end, 4789)), expected)


@pytest.mark.unit
class KeepaliveDatagramTests(unittest.TestCase):
    """An equipment Uplink's keepalive is one byte to the far end's port: it keeps a NAT's entry open, and no frame reaches the device."""

    def test_the_datagram_is_one_byte_to_the_far_end_and_port(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
            listener.bind(('127.0.0.1', 0))
            listener.settimeout(5)
            port = listener.getsockname()[1]

            frames.send_keepalive_datagram(FarEnd('127.0.0.1', port))

            data, _ = listener.recvfrom(64)
        self.assertEqual(data, b'\x00')


@pytest.mark.unit
class RingProbeTests(UplinkCase):
    """A ring probe is a frame every server's flows pass from Uplink to Uplink, never to a Lab, and counted where it returns."""

    PROBE_MAC = bytes.fromhex('024d4c010203')

    def uplink_ports(self, *vnis: int) -> List[int]:
        return [self.ovs.ofports[f'xu-{vni}'] for vni in vnis]  # type: ignore[misc]

    def probe_flows(self, cookie: int) -> List[str]:
        prefix = f'cookie=0x{cookie:x},'
        return [spec.split(',', 1)[1] for spec in self.ovs.flows.get('xc-lab1', []) if spec.startswith(prefix)]

    def install(self, *vnis: int) -> None:
        flows.install_ring_probe_flows(CrossConnectName('lab1'), [f'xu-{vni}' for vni in vnis], self.PROBE_MAC)

    def test_the_probe_frame_is_a_padded_frame_to_the_probe_mac_from_the_servers_own_mac(self) -> None:
        self.add()

        frames.send_ring_probe(CrossConnectName('lab1'), 'xu-4242', self.PROBE_MAC)

        (bridge, spec), = self.ovs.packet_outs
        (field,) = [item for item in spec.split(',') if item.startswith('packet=')]
        frame = bytes.fromhex(field[len('packet='):])
        self.assertEqual(bridge, 'xc-lab1')
        self.assertEqual(frame[:14], bytes.fromhex('034d4c505200' '024d4c010203' '88b6'))
        self.assertEqual(frame[14:], b'mniplab-ring-probe'.ljust(46, b'\x00'))
        self.assertEqual(spec.split(',')[0], 'in_port=CONTROLLER')
        self.assertEqual(spec.split(',')[-1], f'actions=output:{self.uplink_ports(4242)[0]}')

    def test_a_probe_out_of_a_port_with_no_openflow_port_is_refused(self) -> None:
        with self.assertRaises(LinkError):
            frames.send_ring_probe(CrossConnectName('lab1'), 'xu-9999', self.PROBE_MAC)

    def test_a_servers_probe_mac_is_a_locally_administered_unicast_address_with_the_mniplab_prefix(self) -> None:
        mac = frames.ring_probe_mac()

        self.assertEqual(len(mac), 6)
        self.assertEqual(mac[:3], bytes.fromhex('024d4c'))

    def test_the_two_cookies_differ_from_each_other_and_from_the_other_flows(self) -> None:
        cookies = {flows.ring_probe_cookie(CrossConnectName('lab1')), flows.ring_return_cookie(CrossConnectName('lab1')),
                   flows.filter_cookie(CrossConnectName('lab1')), flows.ring_probe_cookie(CrossConnectName('lab2'))}

        self.assertEqual(len(cookies), 4)
        self.assertEqual(flows.ring_probe_cookie(CrossConnectName('lab1')), zlib.crc32(b'probe lab1'))
        self.assertEqual(flows.ring_return_cookie(CrossConnectName('lab1')), zlib.crc32(b'probe-return lab1'))

    def test_one_uplink_counts_its_own_probe_and_drops_every_other_probe(self) -> None:
        self.add()
        (port,) = self.uplink_ports(4242)

        self.install(4242)

        self.assertEqual(self.probe_flows(flows.ring_return_cookie(CrossConnectName('lab1'))),
                         [f'priority=360,in_port={port},dl_type=0x88b6,dl_src=02:4d:4c:01:02:03,actions=drop'])
        self.assertEqual(self.probe_flows(flows.ring_probe_cookie(CrossConnectName('lab1'))), [
            f'priority=350,in_port={port},dl_type=0x88b6,actions=drop',
            'priority=340,dl_type=0x88b6,actions=drop',
        ])

    def test_each_uplink_passes_a_probe_to_every_other_uplink_for_two_and_three_uplinks(self) -> None:
        self.add(far_end='192.0.2.2', vni=4242)
        self.add(far_end='192.0.2.3', vni=4243)
        self.add(far_end='192.0.2.4', vni=4244)
        a, b, c = self.uplink_ports(4242, 4243, 4244)

        self.install(4242, 4243)
        self.assertEqual(self.probe_flows(flows.ring_probe_cookie(CrossConnectName('lab1'))), [
            f'priority=350,in_port={a},dl_type=0x88b6,actions=output:{b}',
            f'priority=350,in_port={b},dl_type=0x88b6,actions=output:{a}',
            'priority=340,dl_type=0x88b6,actions=drop',
        ])

        self.install(4242, 4243, 4244)
        self.assertEqual(self.probe_flows(flows.ring_probe_cookie(CrossConnectName('lab1'))), [
            f'priority=350,in_port={a},dl_type=0x88b6,actions=output:{b},output:{c}',
            f'priority=350,in_port={b},dl_type=0x88b6,actions=output:{a},output:{c}',
            f'priority=350,in_port={c},dl_type=0x88b6,actions=output:{a},output:{b}',
            'priority=340,dl_type=0x88b6,actions=drop',
        ])
        self.assertEqual(len(self.probe_flows(flows.ring_return_cookie(CrossConnectName('lab1')))), 3)

    def test_installing_again_replaces_the_flows_and_none_installs_nothing(self) -> None:
        self.add()
        self.install(4242)
        self.install(4242)

        self.assertEqual(len(self.probe_flows(flows.ring_return_cookie(CrossConnectName('lab1')))), 1)

        flows.install_ring_probe_flows(CrossConnectName('lab1'), [], self.PROBE_MAC)

        self.assertEqual(self.probe_flows(flows.ring_return_cookie(CrossConnectName('lab1'))), [])
        self.assertEqual(self.probe_flows(flows.ring_probe_cookie(CrossConnectName('lab1'))), [])

    def test_removing_deletes_both_cookies_and_leaves_the_keepalive_flow(self) -> None:
        self.add()
        flows.install_keepalive_counter(CrossConnectName('lab1'), Vni(4242))
        self.install(4242)

        flows.remove_ring_probe_flows(CrossConnectName('lab1'))

        self.assertEqual(len(self.ovs.flows['xc-lab1']), 1)
        self.assertTrue(self.ovs.flows['xc-lab1'][0].startswith(f'cookie=0x{flows.keepalive_cookie(Vni(4242)):x},'))

    def test_the_probes_returned_are_the_return_flows_packet_count(self) -> None:
        self.add(far_end='192.0.2.2', vni=4242)
        self.add(far_end='192.0.2.3', vni=4243)
        self.install(4242, 4243)
        returns = [spec for spec in self.ovs.flows['xc-lab1']
                   if spec.startswith(f'cookie=0x{flows.ring_return_cookie(CrossConnectName("lab1")):x},')]
        self.ovs.packets[returns[0]] = 2
        self.ovs.packets[returns[1]] = 3

        self.assertEqual(flows.ring_return_count(CrossConnectName('lab1')), 5)

    def test_ports_left_out_add_nothing_to_the_probes_returned(self) -> None:
        self.add(far_end='192.0.2.2', vni=4242)
        self.add(far_end='192.0.2.3', vni=4243)
        self.install(4242, 4243)
        port = {vni: self.uplink_ports(vni)[0] for vni in (4242, 4243)}
        for spec in self.ovs.flows['xc-lab1']:
            if spec.startswith(f'cookie=0x{flows.ring_return_cookie(CrossConnectName("lab1")):x},'):
                self.ovs.packets[spec] = 2 if f'in_port={port[4242]},' in spec else 3

        self.assertEqual(flows.ring_return_count(CrossConnectName('lab1')), 5)
        self.assertEqual(flows.ring_return_count(CrossConnectName('lab1'), skip=['xu-4242']), 3)
        self.assertEqual(flows.ring_return_count(CrossConnectName('lab1'), skip=['xu-4242', 'xu-4243']), 0)

    def test_a_left_out_port_with_no_openflow_port_does_not_drop_the_others(self) -> None:
        self.add(far_end='192.0.2.2', vni=4242)
        self.add(far_end='192.0.2.3', vni=4243)
        self.install(4242, 4243)
        port = {vni: self.uplink_ports(vni)[0] for vni in (4242, 4243)}
        for spec in self.ovs.flows['xc-lab1']:
            if spec.startswith(f'cookie=0x{flows.ring_return_cookie(CrossConnectName("lab1")):x},'):
                self.ovs.packets[spec] = 2 if f'in_port={port[4242]},' in spec else 3

        self.assertEqual(flows.ring_return_count(CrossConnectName('lab1'), skip=['xu-4242', 'xu-9999']), 3)

    def test_a_bridge_with_no_probe_flows_has_seen_none_return_and_one_not_shown_is_unknown(self) -> None:
        self.add()

        self.assertEqual(flows.ring_return_count(CrossConnectName('lab1')), 0)
        self.assertIsNone(flows.ring_return_count(CrossConnectName('nothere')))

    def test_a_failed_read_is_unknown_not_zero(self) -> None:
        self.add()
        self.kernel.fail_next('ovs-ofctl', error=subprocess.TimeoutExpired('ovs-ofctl', 10))
        self.assertIsNone(flows.ring_return_count(CrossConnectName('lab1')))


@pytest.mark.unit
class KeepaliveFrameTests(UplinkCase):
    """A keepalive is an Ethernet frame injected on the bridge and output to the Uplink's port only, counted by a flow on the far bridge."""

    UPLINK_MAC = bytes.fromhex('8a3e5c000042')

    def setUp(self) -> None:
        super().setUp()
        self.frames = fake_raw_frames(self, {'xu-4242': self.UPLINK_MAC}, default=bytes(6))

    def uplink_port(self) -> int:
        port = self.ovs.ofports['xu-4242']
        assert port is not None, 'the Uplink device has no OpenFlow port'
        return port

    def keepalive_flows(self) -> List[str]:
        cookie = f'cookie=0x{flows.keepalive_cookie(Vni(4242)):x},'
        return [spec for spec in self.ovs.flows.get('xc-lab1', []) if spec.startswith(cookie)]

    def send(self) -> MagicMock:
        """Send one keepalive through the faked raw socket, and return the socket."""
        frames.send_keepalive(CrossConnectName('lab1'), Vni(4242))
        self.frames.sockets.assert_called_once_with(socket.AF_PACKET, socket.SOCK_RAW)
        return self.frames.socket

    def test_a_keepalive_is_a_padded_frame_to_the_keepalive_mac_from_the_uplinks_own_mac(self) -> None:
        self.add()

        sock = self.send()

        ((frame,), _), = sock.send.call_args_list
        self.assertEqual(len(frame), 60)
        self.assertEqual(frame[:14], bytes.fromhex('034d4c4b4100' '8a3e5c000042' '88b5'))
        self.assertEqual(frame[14:], b'mniplab-keepalive'.ljust(46, b'\x00'))

    def test_a_keepalive_is_written_to_the_uplink_device_and_not_packed_out_through_the_bridge(self) -> None:
        self.add()

        sock = self.send()

        sock.bind.assert_called_once_with(('xu-4242', 0))
        self.assertEqual(self.ovs.packet_outs, [])

    def test_an_uplink_with_no_device_cannot_send_a_keepalive(self) -> None:
        self.frames.macs.clear()
        self.frames.default = None
        with self.assertRaises(LinkError):
            frames.send_keepalive(CrossConnectName('nothere'), Vni(4242))

        self.frames.sockets.assert_not_called()
        self.assertEqual(self.ovs.packet_outs, [])

    def test_a_keepalive_the_device_refuses_raises_link_error(self) -> None:
        self.add()
        self.frames.socket.send.side_effect = OSError('Network is down')
        with self.assertRaises(LinkError):
            frames.send_keepalive(CrossConnectName('lab1'), Vni(4242))

    def test_the_keepalive_cookie_is_neither_the_filter_nor_the_counting_cookie(self) -> None:
        cookie = flows.keepalive_cookie(Vni(4242))

        self.assertNotIn(cookie, {flows.filter_cookie(CrossConnectName('lab1')), flows.counter_cookie(Vni(4242))})

    def test_the_keepalive_flow_counts_and_drops_keepalives_from_the_uplink_port_above_the_counting_flows(self) -> None:
        self.add()

        flows.install_keepalive_counter(CrossConnectName('lab1'), Vni(4242))

        self.assertEqual(self.keepalive_flows(), [
            f'cookie=0x{flows.keepalive_cookie(Vni(4242)):x},priority=300,in_port={self.uplink_port()},'
            'dl_type=0x88b5,dl_dst=03:4d:4c:4b:41:00,actions=drop',
        ])

    def test_installing_the_keepalive_flow_again_leaves_one(self) -> None:
        self.add()
        flows.install_keepalive_counter(CrossConnectName('lab1'), Vni(4242))

        flows.install_keepalive_counter(CrossConnectName('lab1'), Vni(4242))

        self.assertEqual(len(self.keepalive_flows()), 1)

    def test_the_keepalives_heard_are_the_flows_packet_count(self) -> None:
        self.add()
        flows.install_keepalive_counter(CrossConnectName('lab1'), Vni(4242))
        (spec,) = self.keepalive_flows()
        self.ovs.packets[spec] = 4

        self.assertEqual(flows.keepalive_count(CrossConnectName('lab1'), Vni(4242)), 4)

    def test_a_bridge_with_no_keepalive_flow_has_heard_nothing(self) -> None:
        self.add()

        self.assertEqual(flows.keepalive_count(CrossConnectName('lab1'), Vni(4242)), 0)
        self.assertEqual(flows.keepalive_count(CrossConnectName('nothere'), Vni(4242)), 0)

    def test_the_keepalive_flow_leaves_the_counting_flows_alone_and_goes_with_the_uplink(self) -> None:
        self.add()
        flows.install_address_counters(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.9')])
        counting = [spec for spec in self.ovs.flows['xc-lab1'] if spec.startswith(f'cookie=0x{flows.counter_cookie(Vni(4242)):x},')]

        flows.install_keepalive_counter(CrossConnectName('lab1'), Vni(4242))
        self.assertEqual([s for s in self.ovs.flows['xc-lab1'] if s in counting], counting)

        uplink.remove_uplink(CrossConnectName('lab1'), Vni(4242))
        self.assertEqual(self.keepalive_flows(), [])

    def test_a_failed_keepalive_is_logged_and_the_loop_goes_on(self) -> None:
        sent: List[str] = []

        def flaky(name: str, vni: int) -> None:
            sent.append(name)
            if len(sent) == 1:
                raise OSError('network unreachable')

        async def run() -> None:
            task = asyncio.ensure_future(keepalive_loop(
                CrossConnectName('lab1'), Vni(4242), send=flaky, interval=0.01,
            ))
            await asyncio.sleep(0.1)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        asyncio.run(run())

        self.assertGreaterEqual(len(sent), 2)

    def test_the_loop_runs_the_probe_after_each_keepalive(self) -> None:
        events: List[str] = []

        async def probe() -> None:
            events.append('probe')

        async def run() -> None:
            task = asyncio.ensure_future(keepalive_loop(
                CrossConnectName('lab1'), Vni(4242), send=lambda name, vni: events.append('keepalive'), interval=0.01,
                probe=probe,
            ))
            await asyncio.sleep(0.1)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        asyncio.run(run())

        self.assertGreaterEqual(events.count('probe'), 2)
        self.assertEqual(events[:2], ['keepalive', 'probe'])


@pytest.mark.unit
class DhcpRaFilterTests(UplinkCase):
    """The DHCP and RA filter: per port, three flows that keep server replies and Router Advertisements off the blocked equipment Uplinks."""

    def join_second(self) -> None:
        """Join a second External Interface, which takes the next OpenFlow port number."""
        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab1'))

    def flows(self) -> List[str]:
        """The flows on the Cross-connect's bridge, as Open vSwitch was given them."""
        return self.ovs.flows.get('xc-lab1', [])

    def add_second_uplink(self) -> None:
        """Make a second Uplink on the Cross-connect, which takes the next OpenFlow port number."""
        self.add(far_end='192.0.2.3', vni=4243)

    def outputs(self, in_port: int | None) -> List[str]:
        """The actions of each flow whose match is from ``in_port``, one per match."""
        self.assertIsNotNone(in_port)
        return [spec.split('actions=')[1] for spec in self.flows() if f'in_port={in_port},' in spec]

    def test_a_blocked_uplink_is_left_out_of_the_outputs_of_every_other_port_and_a_port_with_nowhere_to_go_drops(self) -> None:
        self.join_second()
        self.add()
        self.add_second_uplink()
        ports = {name: str(number) for name, number in self.ovs.ofports.items() if number is not None}

        def output(*names: str) -> List[str]:
            return [','.join(f'output:{ports[name]}' for name in names)] * 3 if names else ['drop'] * 3

        for members, blocked, expected in (
            (['ab12-xi0', 'cd34-xi0', 'xu-4242'], ['xu-4242'],
             {'ab12-xi0': output('cd34-xi0'), 'cd34-xi0': output('ab12-xi0'),
              'xu-4242': output('ab12-xi0', 'cd34-xi0')}),
            (['ab12-xi0', 'xu-4242', 'xu-4243'], ['xu-4242'],
             {'xu-4242': output('ab12-xi0', 'xu-4243'), 'xu-4243': output('ab12-xi0'),
              'ab12-xi0': output('xu-4243')}),
            (['ab12-xi0', 'xu-4242', 'xu-4243'], ['xu-4243'],
             {'ab12-xi0': output('xu-4242'), 'xu-4242': output('ab12-xi0')}),
            (['ab12-xi0', 'xu-4242', 'xu-4243'], ['xu-4242', 'xu-4243'],
             {'ab12-xi0': output(), 'xu-4242': output('ab12-xi0')}),
            (['ab12-xi0', 'xu-4242'], ['xu-4242'],
             {'ab12-xi0': output(), 'xu-4242': output('ab12-xi0')}),
        ):
            with self.subTest(members=members, blocked=blocked):
                flows.install_dhcp_ra_filter(CrossConnectName('lab1'), members, blocked)

                self.assertEqual(len(self.flows()), 3 * len(members))
                for name, actions in expected.items():
                    self.assertEqual(self.outputs(self.ovs.ofports[name]), actions)
                for spec in self.flows():
                    for name in blocked:
                        self.assertNotIn(f'output:{ports[name]}', spec)

    def test_the_flows_are_the_three_matches_at_the_filter_priority_with_the_cross_connects_cookie(self) -> None:
        self.add()

        flows.install_dhcp_ra_filter(CrossConnectName('lab1'), ['ab12-xi0', 'xu-4242'], ['xu-4242'])

        cookie = f'cookie=0x{flows.filter_cookie(CrossConnectName("lab1")):x},priority=100'
        self.assertEqual(self.flows()[:3], [
            f'{cookie},udp,in_port=1,tp_src=67,actions=drop',
            f'{cookie},udp6,in_port=1,tp_src=547,actions=drop',
            f'{cookie},icmp6,in_port=1,icmp_type=134,actions=drop',
        ])

    def test_nothing_blocked_installs_nothing_and_deletes_the_old_filter(self) -> None:
        self.add()
        flows.install_dhcp_ra_filter(CrossConnectName('lab1'), ['ab12-xi0', 'xu-4242'], ['xu-4242'])
        self.assertTrue(self.flows())

        flows.install_dhcp_ra_filter(CrossConnectName('lab1'), ['ab12-xi0', 'xu-4242'], [])

        self.assertEqual(self.flows(), [])

    def test_a_second_install_replaces_the_first_rather_than_adding_to_it(self) -> None:
        self.add()

        flows.install_dhcp_ra_filter(CrossConnectName('lab1'), ['ab12-xi0', 'xu-4242'], ['xu-4242'])
        flows.install_dhcp_ra_filter(CrossConnectName('lab1'), ['ab12-xi0', 'xu-4242'], ['xu-4242'])

        self.assertEqual(len(self.flows()), 6)

    def test_removing_the_filter_deletes_its_cookie_and_nothing_else(self) -> None:
        self.add()
        flows.install_dhcp_ra_filter(CrossConnectName('lab1'), ['ab12-xi0', 'xu-4242'], ['xu-4242'])
        self.ovs.ofctl('add-flow', 'xc-lab1', 'priority=0,actions=NORMAL')

        flows.remove_dhcp_ra_filter(CrossConnectName('lab1'))

        self.assertEqual(self.flows(), ['priority=0,actions=NORMAL'])

    def test_removing_the_filter_of_a_cross_connect_with_no_bridge_is_no_error(self) -> None:
        flows.remove_dhcp_ra_filter(CrossConnectName('nobridge'))

        self.assertEqual(self.flows(), [])

    def test_a_port_without_an_openflow_port_yet_is_refused(self) -> None:
        self.add()
        self.ovs.ofports['ab12-xi0'] = None

        with self.assertRaises(LinkError):
            flows.install_dhcp_ra_filter(CrossConnectName('lab1'), ['ab12-xi0', 'xu-4242'], ['xu-4242'])

    def test_removing_the_uplink_leaves_the_filter_to_the_caller_to_rebuild(self) -> None:
        self.add()
        flows.install_dhcp_ra_filter(CrossConnectName('lab1'), ['ab12-xi0', 'xu-4242'], ['xu-4242'])

        uplink.remove_uplink(CrossConnectName('lab1'), Vni(4242))

        self.assertEqual(len(self.flows()), 6)

    def test_the_last_member_leaving_takes_the_filter_with_its_bridge(self) -> None:
        self.add()
        flows.install_dhcp_ra_filter(CrossConnectName('lab1'), ['ab12-xi0', 'xu-4242'], ['xu-4242'])

        bridge.leave(HostEnd('ab12-xi0'))

        self.assertEqual(self.flows(), [])

    def test_member_ports_lists_the_joined_ends_and_leaves_out_the_uplink(self) -> None:
        self.add()

        self.assertEqual(bridge.member_ports(CrossConnectName('lab1')), ['ab12-xi0'])
        self.assertEqual(bridge.member_ports(CrossConnectName('nobridge')), [])

    def test_each_cross_connects_filter_carries_the_cookie_of_its_name(self) -> None:
        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab10'))
        self.add('lab10', far_end='192.0.2.3', vni=42420)

        flows.install_dhcp_ra_filter(CrossConnectName('lab10'), ['cd34-xi0', 'xu-42420'], ['xu-42420'])

        self.assertEqual(flows.filter_cookie(CrossConnectName('lab10')), zlib.crc32(b'filter lab10'))
        self.assertTrue(all(spec.startswith(f'cookie=0x{zlib.crc32(b"filter lab10"):x},')
                            for spec in self.ovs.flows['xc-lab10']))
        self.assertEqual(len(self.ovs.flows['xc-lab10']), 6)


@pytest.mark.unit
class NftListingTests(unittest.TestCase):
    """The table listing is read from ``nft list chains``: each table's header names its family and name, whatever else the host holds."""

    def test_every_table_header_is_read_with_its_family_and_name_in_order(self) -> None:
        listing = (
            'table inet orbstack {\n'
            '}\n'
            'table bridge orbstack_bridge {\n'
            '}\n'
            'table ip nat {\n'
            '\tchain POSTROUTING {\n'
            '\t\ttype nat hook postrouting priority srcnat; policy accept;\n'
            '\t}\n'
            '}\n'
            'table ip6 mniplab_xu_4242 {\n'
            '\tchain out {\n'
            '\t\ttype filter hook output priority raw; policy accept;\n'
            '\t}\n'
            '}\n'
        )

        self.assertEqual(firewall._parse_nft_tables(listing), [
            ('inet', 'orbstack'), ('bridge', 'orbstack_bridge'), ('ip', 'nat'), ('ip6', 'mniplab_xu_4242'),
        ])

    def test_a_chain_line_is_never_read_as_a_table(self) -> None:
        listing = 'table ip mniplab_xu_4242 {\n\tchain out {\n\t}\n}\n'

        self.assertEqual(firewall._parse_nft_tables(listing), [('ip', 'mniplab_xu_4242')])

    def test_an_empty_listing_has_no_tables(self) -> None:
        self.assertEqual(firewall._parse_nft_tables(''), [])


@pytest.mark.unit
class NftTableTests(UplinkCase):
    """An Uplink's nftables table is found and removed by its name, never by a listing that can fail."""

    def test_removing_deletes_the_table_in_both_families_by_name(self) -> None:
        self.firewall.tables[('ip', 'mniplab_xu_4242')] = 'old ip\n'
        self.firewall.tables[('ip6', 'mniplab_xu_4242')] = 'old ip6\n'

        uplink.remove_uplink(CrossConnectName('lab1'), Vni(4242))

        self.assertEqual(self.firewall.tables, {})

    def test_removing_takes_the_table_down_even_when_the_listing_crashes(self) -> None:
        self.add()
        self.firewall.crash_on = 'list chains'

        uplink.remove_uplink(CrossConnectName('lab1'), Vni(4242))

        self.assertEqual(self.firewall.tables, {})

    def test_a_crash_deleting_the_table_is_an_error_and_not_an_absent_table(self) -> None:
        self.add()
        self.firewall.crash_on = 'delete table'

        with self.assertRaises(LinkError):
            uplink.remove_uplink(CrossConnectName('lab1'), Vni(4242))

        self.assertIn(('ip', 'mniplab_xu_4242'), self.firewall.tables)

    def test_a_crashing_listing_is_an_error_and_leaves_the_leftovers_for_the_next_sweep(self) -> None:
        self.add()
        self.firewall.crash_on = 'list chains'

        with self.assertRaises(LinkError):
            uplink.sweep_uplinks()

        self.assertIn(('ip', 'mniplab_xu_4242'), self.firewall.tables)

    def test_adding_replaces_a_table_left_by_an_earlier_run_instead_of_appending_to_it(self) -> None:
        self.firewall.tables[('ip', 'mniplab_xu_4242')] = 'table ip mniplab_xu_4242 {\n  stale rule\n}\n'

        self.add()

        table = self.firewall.tables[('ip', 'mniplab_xu_4242')]
        self.assertNotIn('stale rule', table)
        self.assertEqual(table.count('udp sport set 4789'), 1)


@pytest.mark.unit
class AddressCounterTests(UplinkCase):
    """The counting flows a Cross-connect's bridge carries for its Labs' addresses: matched on the Uplink's port, forwarded as normal."""

    def cookie(self, vni: int = 4242) -> str:
        """Return the cookie match an Uplink's counting flows carry, as an ``ovs-ofctl`` spec starts with it."""
        return f'cookie=0x{flows.counter_cookie(Vni(vni)):x},'

    def counters(self, name: str = 'lab1') -> List[str]:
        """Return the counting flows the bridge holds for a Cross-connect, in order."""
        return [spec for spec in self.ovs.flows.get(naming.bridge_name(CrossConnectName(name)), [])
                if spec.startswith(self.cookie())]

    def uplink_port(self, vni: int = 4242) -> int:
        """Return the OpenFlow port number the Uplink's device has on its bridge."""
        port = self.ovs.ofports[naming.uplink_device(Vni(vni))]
        assert port is not None, 'the Uplink device has no OpenFlow port'
        return port

    def test_the_counter_cookie_is_not_the_dhcp_and_ra_filter_cookie(self) -> None:
        self.assertNotEqual(flows.counter_cookie(Vni(4242)), flows.filter_cookie(CrossConnectName('lab1')))

    def test_an_ipv4_address_is_counted_on_arp_senders_from_the_uplink_port_with_normal_forwarding(self) -> None:
        self.add()

        flows.install_address_counters(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.9')])

        self.assertEqual(self.counters(), [
            f'{self.cookie()}priority=200,arp,in_port={self.uplink_port()},arp_spa=192.0.2.9,actions=NORMAL',
        ])

    def test_an_ipv6_address_is_counted_on_the_neighbour_messages_its_holder_sends(self) -> None:
        self.add(far_end='2001:db8::2', mtu=1430)

        flows.install_address_counters(CrossConnectName('lab1'), Vni(4242), [MemberAddress('2001:db8::9')])

        prefix = f'{self.cookie()}priority=200,icmp6,in_port={self.uplink_port()},'
        self.assertEqual(sorted(self.counters()), sorted([
            f'{prefix}icmp_type=135,icmp_code=0,ipv6_src=2001:db8::9,actions=NORMAL',
            f'{prefix}icmp_type=136,icmp_code=0,ipv6_src=2001:db8::9,actions=NORMAL',
            f'{prefix}icmp_type=136,icmp_code=0,nd_target=2001:db8::9,actions=NORMAL',
        ]))

    def test_a_solicitation_that_only_asks_for_an_address_is_not_counted(self) -> None:
        # The far end's own probe for the address is a solicitation with the address as its target.
        self.add(far_end='2001:db8::2', mtu=1430)

        flows.install_address_counters(CrossConnectName('lab1'), Vni(4242), [MemberAddress('2001:db8::9')])

        self.assertFalse([flow for flow in self.counters() if 'icmp_type=135' in flow and 'nd_target' in flow])

    def test_the_counting_flows_leave_the_dhcp_and_ra_filter_in_place(self) -> None:
        self.add()
        flows.install_dhcp_ra_filter(CrossConnectName('lab1'), ['ab12-xi0', 'xu-4242'], ['xu-4242'])
        filter_flows = list(self.ovs.flows['xc-lab1'])

        flows.install_address_counters(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.9')])

        self.assertEqual([spec for spec in self.ovs.flows['xc-lab1'] if spec not in self.counters()], filter_flows)
        self.assertEqual(len(self.counters()), 1)

    def test_reinstalling_replaces_the_counting_flows_for_the_addresses_given(self) -> None:
        self.add()
        flows.install_address_counters(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.9'), MemberAddress('192.0.2.8')])

        flows.install_address_counters(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.8')])

        self.assertEqual(self.counters(), [
            f'{self.cookie()}priority=200,arp,in_port={self.uplink_port()},arp_spa=192.0.2.8,actions=NORMAL',
        ])

    def test_no_address_leaves_no_counting_flow(self) -> None:
        self.add()

        flows.install_address_counters(CrossConnectName('lab1'), Vni(4242), [])

        self.assertEqual(self.counters(), [])

    def test_removing_the_counters_leaves_the_uplink_and_its_filter_alone(self) -> None:
        self.add()
        flows.install_address_counters(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.9')])

        flows.remove_address_counters(CrossConnectName('lab1'), Vni(4242))

        self.assertEqual(self.counters(), [])
        self.assertIn('xu-4242', self.ovs.members('xc-lab1'))
        self.assertIn(('ip', 'mniplab_xu_4242'), self.firewall.tables)

    def test_removing_the_uplink_removes_its_counting_flows(self) -> None:
        self.add()
        flows.install_address_counters(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.9')])

        uplink.remove_uplink(CrossConnectName('lab1'), Vni(4242))

        self.assertEqual(self.counters(), [])

    def test_the_packets_each_address_has_matched_are_read_per_address(self) -> None:
        self.add()
        flows.install_address_counters(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.9'), MemberAddress('2001:db8::9')])
        self.ovs.packets_on('xc-lab1', '192.0.2.9', 3)
        self.ovs.packets_on('xc-lab1', '2001:db8::9', 2)

        counts = flows.address_counts(CrossConnectName('lab1'), Vni(4242))

        self.assertEqual(counts['192.0.2.9'], 3)
        self.assertGreater(counts['2001:db8::9'], 0)

    def test_a_bridge_with_no_counting_flows_and_a_cross_connect_with_no_bridge_count_nothing(self) -> None:
        self.add()

        self.assertEqual(flows.address_counts(CrossConnectName('lab1'), Vni(4242)), {})
        self.assertEqual(flows.address_counts(CrossConnectName('nothere'), Vni(4242)), {})


@pytest.mark.unit
class ParseAddressCountsTests(unittest.TestCase):
    """The per-address counts parsed from an ``ovs-ofctl dump-flows`` listing of counting flows."""

    def test_each_address_is_summed_over_its_flows_and_written_in_its_normal_form(self) -> None:
        listing = (
            'NXST_FLOW reply (xid=0x4):\n'
            ' cookie=0x1f2e, duration=12.1s, table=0, n_packets=3, n_bytes=180, '
            'priority=200,arp,in_port=7,arp_spa=192.0.2.9 actions=NORMAL\n'
            ' cookie=0x1f2e, duration=12.1s, table=0, n_packets=1, n_bytes=90, '
            'priority=200,icmp6,in_port=7,icmp_type=136,icmp_code=0,nd_target=2001:0db8:0:0::9 actions=NORMAL\n'
            ' cookie=0x1f2e, duration=12.1s, table=0, n_packets=2, n_bytes=90, '
            'priority=200,icmp6,in_port=7,icmp_type=135,icmp_code=0,ipv6_src=2001:db8::9 actions=NORMAL\n'
            ' cookie=0x1f2e, duration=12.1s, table=0, n_packets=4, n_bytes=0, '
            'priority=200,arp,in_port=7,arp_spa=192.0.2.9 actions=NORMAL\n'
        )

        self.assertEqual(flows.parse_address_counts(listing), {'192.0.2.9': 7, '2001:db8::9': 3})

    def test_a_listing_with_no_flows_counts_nothing(self) -> None:
        self.assertEqual(flows.parse_address_counts('NXST_FLOW reply (xid=0x4):\n'), {})

    def test_a_flow_with_no_address_field_is_left_out(self) -> None:
        listing = ' cookie=0x1f2e, duration=1.0s, table=0, n_packets=9, n_bytes=0, priority=0 actions=NORMAL\n'

        self.assertEqual(flows.parse_address_counts(listing), {})


def _ones_complement_sum(data: bytes) -> int:
    """Return the folded one's-complement sum of 16-bit words, as a receiver checks a checksum: all ones when it is right."""
    if len(data) % 2:
        data += b'\x00'
    total = sum((data[index] << 8) | data[index + 1] for index in range(0, len(data), 2))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return total


@pytest.mark.unit
class AddressProbeTests(UplinkCase):
    """The probes a Cross-connect's Uplink sends for its Labs' addresses: out of the Uplink port only, and claiming no address."""

    UPLINK_MAC = bytes.fromhex('8a3e5c000042')

    def setUp(self) -> None:
        super().setUp()
        self.frames = fake_raw_frames(self, {'xu-4242': self.UPLINK_MAC}, default=bytes(6))

    def uplink_port(self, vni: int = 4242) -> int:
        """Return the OpenFlow port number the Uplink's device has on its bridge."""
        port = self.ovs.ofports[naming.uplink_device(Vni(vni))]
        assert port is not None, 'the Uplink device has no OpenFlow port'
        return port

    def probes(self) -> List[Tuple[str, str]]:
        """Return the packet-outs the host was asked for, as ``(bridge, packet-out spec)``, in order."""
        return list(self.ovs.packet_outs)

    @staticmethod
    def frame(spec: str) -> bytes:
        """Return the frame a packet-out spec carries, read from its ``packet=`` field."""
        (field,) = [item for item in spec.split(',') if item.startswith('packet=')]
        return bytes.fromhex(field[len('packet='):])

    def test_an_ipv4_probe_is_an_arp_request_with_sender_zero_for_the_address_broadcast(self) -> None:
        self.add()

        frames.send_address_probes(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.9')])

        (bridge, spec), = self.probes()
        self.assertEqual(bridge, 'xc-lab1')
        self.assertEqual(self.frame(spec), bytes.fromhex(
            'ffffffffffff' '8a3e5c000042' '0806'            # Ethernet: broadcast, the Uplink's MAC, ARP
            '0001' '0800' '06' '04' '0001'                  # Ethernet over IPv4, request
            '8a3e5c000042' '00000000'                       # sender MAC, sender IP 0.0.0.0
            '000000000000' 'c0000209'                       # target MAC unknown, target 192.0.2.9
        ))

    def test_an_ipv6_probe_is_a_neighbour_solicitation_from_the_unspecified_address(self) -> None:
        self.add(far_end='2001:db8::2', mtu=1430)

        frames.send_address_probes(CrossConnectName('lab1'), Vni(4242), [MemberAddress('2001:db8::9')])

        (_, spec), = self.probes()
        frame = self.frame(spec)
        self.assertEqual(frame[:14], bytes.fromhex('3333ff000009' '8a3e5c000042' '86dd'))
        ip6 = frame[14:]
        self.assertEqual(ip6[:8], bytes.fromhex('60000000' '0018' '3a' 'ff'))  # version, length 24, ICMPv6, hop 255
        self.assertEqual(ip6[8:24], bytes(16))  # source ::
        self.assertEqual(ip6[24:40], ipaddress.IPv6Address('ff02::1:ff00:9').packed)
        icmp = ip6[40:]
        self.assertEqual(len(icmp), 24, 'no option may follow the target: no source link-layer address')
        self.assertEqual(icmp[:2], bytes([135, 0]))  # neighbour solicitation, code 0
        self.assertEqual(icmp[4:8], bytes(4))
        self.assertEqual(icmp[8:24], ipaddress.IPv6Address('2001:db8::9').packed)
        pseudo_header = bytes(16) + ipaddress.IPv6Address('ff02::1:ff00:9').packed + bytes.fromhex('00000018') \
            + bytes(3) + bytes([58])
        self.assertEqual(_ones_complement_sum(pseudo_header + icmp), 0xFFFF, 'the ICMPv6 checksum is wrong')

    def test_each_address_gets_its_own_probe_and_the_packet_out_is_injected_from_the_controller(self) -> None:
        self.add()

        frames.send_address_probes(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.9'), MemberAddress('192.0.2.10')])

        specs = [spec for _, spec in self.probes()]
        self.assertEqual(len(specs), 2)
        for spec in specs:
            fields = spec.split(',')
            self.assertEqual(fields[0], 'in_port=CONTROLLER')
            self.assertEqual(fields[-1], f'actions=output:{self.uplink_port()}')

    def test_nothing_is_sent_for_no_address(self) -> None:
        self.add()

        frames.send_address_probes(CrossConnectName('lab1'), Vni(4242), [])

        self.assertEqual(self.probes(), [])

    def test_a_failure_is_logged_and_does_not_raise_and_a_probe_that_was_not_sent_is_not_recorded(self) -> None:
        self.add()

        with self.subTest(case='no OpenFlow port'), self.assertLogs(frames.logger, level='WARNING'):
            frames.send_address_probes(CrossConnectName('nothere'), Vni(4242), [MemberAddress('192.0.2.9')])
        self.assertEqual(self.probes(), [])

        with self.subTest(case='MAC cannot be read'), self.assertLogs(frames.logger, level='WARNING'):
            self.frames.macs.clear()
            self.frames.default = None
            frames.send_address_probes(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.9')])
        self.assertEqual(self.probes(), [])

        with self.subTest(case='probe refused'), self.assertLogs(frames.logger, level='WARNING'):
            self.frames.default = bytes(6)
            self.kernel.fail_next('ovs-ofctl', 'packet-out')
            frames.send_address_probes(CrossConnectName('lab1'), Vni(4242), [MemberAddress('192.0.2.9')])
        self.assertEqual(self.probes(), [])
