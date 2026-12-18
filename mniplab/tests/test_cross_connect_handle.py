"""Unit tests for the Lab handle's External Interface operations.

The handle lists External Interfaces, joins and leaves them to a named
Cross-connect, and answers over the RPC socket like every other operation.
The Lab is a fake that reuses mnIPLab's own reader of its External
Interfaces; the root namespace is a fake ``ip`` and ``ovs-vsctl`` shared with
the crossconnect unit tests.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from typing import Any, Dict, cast
from unittest.mock import patch

import pytest

from mniplab.crossconnect.values import CrossConnectName, HostEnd, Mtu
from mniplab.crossconnect import bridge
from mniplab.errors import NetworkError
from mniplab.labhandle import OPERATIONS, LocalLabHandle
from mniplab.labrpc import LabRPCServer, RemoteLabHandle
from mniplab.net import ExternalInterface, external_interfaces_state
from mniplab.netutils import RoutingQueryService
from mniplab.tests.fakes import FakeIntf, FakeLab, FakeNode, fake_root_namespace


class _ExternalLab(FakeLab):
    """A fake Lab whose External Interface reader is mnIPLab's own."""

    external_interfaces: list[ExternalInterface]

    def external_interfaces_state(self) -> list[dict[str, Any]]:
        """Report the External Interfaces as mnIPLab does."""
        return external_interfaces_state(self.external_interfaces)


def _lab() -> _ExternalLab:
    r1 = FakeNode.with_addresses('r1', '10.0.0.1')
    r2 = FakeNode.with_addresses('r2', '10.0.0.2')
    lab = _ExternalLab(r1, r2)
    r1_end = FakeIntf('r1-eth1', r1, ip='10.77.0.1', prefix_len='24')
    r2_end = FakeIntf('r2-eth1', r2, ip='10.77.0.2', prefix_len='24')
    r1.addIntf(r1_end)
    r2.addIntf(r2_end)
    lab.external_interfaces = [
        ExternalInterface(node=r1, intf=r1_end, host_end=HostEnd('k1-xi0')),
        ExternalInterface(node=r2, intf=r2_end, host_end=HostEnd('k1-xi1')),
    ]
    return lab


class _HandleCase(unittest.TestCase):
    """Runs each test against a fresh fake root namespace and a fresh Lab."""

    def setUp(self) -> None:
        self.kernel, _ = fake_root_namespace(self)
        self.kernel.add_host_end('k1-xi0')
        self.kernel.add_host_end('k1-xi1')
        self.lab = _lab()
        self.handle = LocalLabHandle(self.lab, example='cross-connect-test', key='k1')
        self.asns_patch = patch.object(
            RoutingQueryService, 'run_vtysh', side_effect=_running_config,
        )
        self.asns_patch.start()
        self.addCleanup(self.asns_patch.stop)


def _running_config(lab, node_name: str, command: str) -> Dict[str, object]:
    """Answer ``show running-config`` for the two Routers, one with two Autonomous Systems."""
    del lab, command
    configs = {
        'r1': 'router bgp 65001\n neighbor 10.77.0.2 remote-as 65002\n'
              'router bgp 65010 vrf customer_a\n',
        'r2': 'router bgp 65002\n',
    }
    if node_name not in configs:
        return {'success': False, 'detail': 'not an FRR router'}
    return {'success': True, 'output': configs[node_name]}


@pytest.mark.unit
class ListingTests(_HandleCase):
    """An External Interface is listed with its addresses, joined state and the Lab's Autonomous Systems."""

    def test_the_listing_gives_each_external_interface_its_state_and_the_labs_ases(self) -> None:
        entries = self.handle.external_interfaces()

        self.assertEqual(entries, [
            {'node': 'r1', 'interface': 'r1-eth1', 'addresses': ['10.77.0.1/24'],
             'joined': False, 'asns': [65001, 65002, 65010]},
            {'node': 'r2', 'interface': 'r2-eth1', 'addresses': ['10.77.0.2/24'],
             'joined': False, 'asns': [65001, 65002, 65010]},
        ])

    def test_list_interfaces_marks_only_the_external_ones(self) -> None:
        interfaces = self.handle.list_interfaces('r1')

        self.assertEqual([(entry['name'], entry['external']) for entry in interfaces],
                         [('r1-eth0', False), ('r1-eth1', True)])


@pytest.mark.unit
class JoinAndLeaveTests(_HandleCase):
    """Join and leave name a Cross-connect, are idempotent, and refuse a second one."""

    def test_joining_returns_the_entry_joined_and_makes_the_bridge(self) -> None:
        entry = self.handle.join_cross_connect('r1', 'r1-eth1', CrossConnectName('lab1'))

        self.assertTrue(entry['joined'])
        self.assertEqual(bridge.joined_to(HostEnd('k1-xi0')), 'lab1')
        self.assertEqual(entry['asns'], [65001, 65002, 65010])

    def test_a_join_refused_for_a_missing_open_vswitch_names_the_module_to_load(self) -> None:
        refusal = NetworkError('Open vSwitch is not installed.\n  sudo modprobe openvswitch\n')

        with patch('mniplab.kernel.ensure_ovs_available', side_effect=refusal):
            with self.assertRaises(ValueError) as ctx:
                self.handle.join_cross_connect('r1', 'r1-eth1', CrossConnectName('lab1'))

        self.assertIn('Failed to connect r1-eth1 on r1', str(ctx.exception))
        self.assertIn('sudo modprobe openvswitch', str(ctx.exception))
        self.assertIsNone(bridge.joined_to(HostEnd('k1-xi0')))
        self.assertEqual(bridge.bridges(), [])
        self.assertFalse(self.handle.external_interfaces()[0]['joined'])

    def test_joining_another_cross_connect_while_joined_is_refused_until_taken_off(self) -> None:
        self.handle.join_cross_connect('r1', 'r1-eth1', CrossConnectName('lab1'))

        with self.assertRaises(ValueError) as ctx:
            self.handle.join_cross_connect('r1', 'r1-eth1', CrossConnectName('lab2'))

        self.assertIn('disconnect it first', str(ctx.exception))
        self.assertEqual(bridge.joined_to(HostEnd('k1-xi0')), 'lab1')

    def test_leaving_an_unjoined_end_is_no_error(self) -> None:
        entry = self.handle.leave_cross_connect('r2', 'r2-eth1')

        self.assertFalse(entry['joined'])
        self.assertEqual(bridge.bridges(), [])


@pytest.mark.unit
class RemoteHandleTests(_HandleCase):
    """The three operations cross the RPC socket and answer as the local handle does."""

    def setUp(self) -> None:
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        socket_path = os.path.join(self.tmp.name, 'k1.sock')
        server = LabRPCServer(self.handle, socket_path)
        server.start()
        self.addCleanup(server.close)
        self.remote = RemoteLabHandle('k1', 'cross-connect-test', socket_path=socket_path, timeout=5)

    def test_the_operations_are_served_over_the_socket(self) -> None:
        for name in ('external_interfaces', 'join_cross_connect', 'leave_cross_connect', 'set_external_mtu'):
            with self.subTest(name):
                self.assertIn(name, OPERATIONS)

        self.assertTrue(self.remote.join_cross_connect('r1', 'r1-eth1', CrossConnectName('lab1'))['joined'])
        self.assertTrue(self.remote.external_interfaces()[0]['joined'])
        self.assertFalse(self.remote.leave_cross_connect('r1', 'r1-eth1')['joined'])
        self.remote.set_external_mtu('r1', 'r1-eth1', Mtu(1450))
        self.assertEqual(self.kernel.mtus['k1-xi0'], 1450)


@pytest.mark.unit
class MtuTests(_HandleCase):
    """An External Interface's MTU is set at both ends: the host-side end, and the Node's own."""

    def test_setting_the_mtu_sets_the_host_side_end_and_the_node_end(self) -> None:
        r1 = cast(FakeNode, self.lab.external_interfaces[0].node)

        self.handle.set_external_mtu('r1', 'r1-eth1', Mtu(1450))

        self.assertEqual(self.kernel.mtus['k1-xi0'], 1450)
        self.assertEqual(r1.recorder.issued('ip link set r1-eth1 mtu 1450'), ['ip link set r1-eth1 mtu 1450'])  # pylint: disable=no-member

    def test_restoring_the_default_sets_both_ends_back_to_1500(self) -> None:
        self.handle.set_external_mtu('r1', 'r1-eth1', Mtu(1450))

        self.handle.set_external_mtu('r1', 'r1-eth1', Mtu(1500))

        self.assertEqual(self.kernel.mtus['k1-xi0'], 1500)

    def test_a_node_end_the_node_refuses_is_named(self) -> None:
        r1 = cast(FakeNode, self.lab.external_interfaces[0].node)
        r1.recorder.fail_on('mtu 1450', 'RTNETLINK answers: Invalid argument')  # pylint: disable=no-member

        with self.assertRaises(ValueError) as ctx:
            self.handle.set_external_mtu('r1', 'r1-eth1', Mtu(1450))

        self.assertIn('Invalid argument', str(ctx.exception))

    def test_an_unknown_external_interface_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            self.handle.set_external_mtu('r1', 'r1-eth9', Mtu(1450))
