"""Unit tests for the Cross-connect's Open vSwitch bridge and its host-side ends.

A Cross-connect is an Open vSwitch bridge in the Host machine's network that
joins the host-side ends of External Interfaces. These tests drive ``join``,
``leave`` and the sweeps against a fake ``ip`` and a fake ``ovs-vsctl`` that
share one device table, so what is asserted is what the host would be left
holding.
"""

from __future__ import annotations

import subprocess
import unittest
from typing import List
from unittest.mock import patch

import pytest

from mniplab.crossconnect.values import CrossConnectName, HostEnd
from mniplab.crossconnect import bridge, commands
from mniplab.errors import LinkError, NetworkError
from mniplab.tests.fakes import fake_root_namespace

# The refusal the real probe raises when the openvswitch module is not loaded.
_OPEN_VSWITCH_MISSING = NetworkError(
    'Open vSwitch is installed but not usable.\n'
    '  1. Load the module on the host:   sudo modprobe openvswitch\n'
)


class KernelTestCase(unittest.TestCase):
    """Runs each test against a fresh fake root namespace, with a passing Open vSwitch probe.

    Attributes:
        kernel: The fake ``ip``.
        ovs: The fake ``ovs-vsctl``, sharing ``kernel``'s devices.
    """

    def setUp(self) -> None:
        self.kernel, self.ovs = fake_root_namespace(self)


@pytest.mark.unit
class JoinTests(KernelTestCase):
    """The first join makes the bridge; a join is idempotent and probes Open vSwitch first."""

    def setUp(self) -> None:
        super().setUp()
        self.kernel.add_host_end('ab12-xi0')

    def test_the_first_join_makes_the_bridge_and_brings_the_end_up(self) -> None:
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        self.assertEqual(bridge.bridges(), ['xc-lab1'])
        self.assertEqual(bridge.joined_to(HostEnd('ab12-xi0')), 'lab1')
        self.assertIn('ab12-xi0', self.kernel.up)

    def test_the_bridge_itself_is_never_brought_up_and_holds_only_the_members(self) -> None:
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        self.assertNotIn('xc-lab1', self.kernel.up)
        self.assertEqual(self.ovs.members('xc-lab1'), ['ab12-xi0'])

    def test_the_module_issues_no_linux_bridge_command(self) -> None:
        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab1'))
        bridge.leave(HostEnd('ab12-xi0'))
        bridge.sweep()

        for command in self.kernel.commands:
            with self.subTest(command=command):
                for linux_only in ('type bridge', 'nomaster', 'master', 'addrgenmode', 'nf_call'):
                    self.assertNotIn(linux_only, command)

    def test_joining_the_same_cross_connect_again_adds_nothing_new(self) -> None:
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        self.assertEqual(bridge.bridges(), ['xc-lab1'])
        self.assertEqual(self.ovs.members('xc-lab1'), ['ab12-xi0'])

    def test_a_join_probes_open_vswitch_before_it_makes_a_bridge(self) -> None:
        with patch('mniplab.kernel.ensure_ovs_available', side_effect=_OPEN_VSWITCH_MISSING) as probe:
            with self.assertRaises(NetworkError):
                bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        probe.assert_called_once_with()
        self.assertEqual(bridge.bridges(), [])
        self.assertIsNone(bridge.joined_to(HostEnd('ab12-xi0')))
        self.assertNotIn('ab12-xi0', self.kernel.up)

    def test_a_join_raises_link_error_when_ovs_vsctl_cannot_run(self) -> None:
        self.ovs.installed = False

        with self.assertRaises(LinkError):
            bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        self.assertEqual(bridge.bridges(), [])

    def test_a_join_whose_link_will_not_come_up_leaves_no_port_and_no_bridge(self) -> None:
        self.kernel.fail_next('ip', 'link', 'set', 'up')

        with self.assertRaises(LinkError):
            bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        self.assertIsNone(bridge.joined_to(HostEnd('ab12-xi0')))
        self.assertEqual(bridge.bridges(), [])

    def test_a_failed_join_without_rstp_runs_no_tc_command(self) -> None:
        self.kernel.fail_next('ip', 'link', 'set', 'up')

        with self.assertRaises(LinkError):
            bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'), rstp=False)

        self.assertEqual([c for c in self.ovs.commands if c.startswith('tc ')], [])

    def test_a_failed_join_keeps_a_bridge_another_end_is_on_and_frees_the_end_for_another(self) -> None:
        self.kernel.add_host_end('cd34-xi0')
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab1'))
        self.kernel.fail_next('ip', 'link', 'set', 'up')

        with self.assertRaises(LinkError):
            bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab2'))

        self.assertEqual(self.ovs.members('xc-lab1'), ['cd34-xi0'])
        self.assertEqual(bridge.joined_to(HostEnd('ab12-xi0')), 'lab2')

    def test_a_failed_join_to_a_bridge_with_only_an_uplink_leaves_the_bridge_and_uplink(self) -> None:
        self.ovs.bridges.add('xc-lab1')
        self.ovs.ports['xu-4242'] = 'xc-lab1'
        self.kernel.fail_next('ip', 'link', 'set', 'up')

        with self.assertRaises(LinkError):
            bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        self.assertEqual(bridge.bridges(), ['xc-lab1'])
        self.assertEqual(self.ovs.ports, {'xu-4242': 'xc-lab1'})


@pytest.mark.unit
@pytest.mark.unit
class JoinRstpTests(KernelTestCase):
    """A Cross-connect's bridge runs RSTP, and the Lab members on it never carry a BPDU."""

    def setUp(self) -> None:
        super().setUp()
        self.kernel.add_host_end('ab12-xi0')

    def tc_calls(self) -> List[str]:
        return [command for command in self.ovs.commands if command.startswith('tc ')]

    def test_the_bridge_is_made_with_rstp_on_by_a_call_that_waits(self) -> None:
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        self.assertEqual(self.ovs.options[('Bridge', 'xc-lab1')]['rstp_enable'], 'true')
        for command in self.ovs.commands:
            self.assertNotIn('--no-wait', command)

    def test_a_lab_member_port_has_its_bpdu_drop_in_both_directions_before_its_add_port(self) -> None:
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        tc = self.tc_calls()
        self.assertEqual(tc[0], 'tc qdisc replace dev ab12-xi0 clsact')
        for hook, call in zip(('ingress', 'egress'), tc[1:]):
            self.assertIn(f'tc filter replace dev ab12-xi0 {hook} ', call)
            self.assertIn('flower dst_mac 01:80:c2:00:00:00 action drop', call)
        self.assertEqual(len(tc), 3)
        first_add = next(i for i, c in enumerate(self.ovs.commands) if 'add-port' in c)
        self.assertEqual([i for i, c in enumerate(self.ovs.commands) if c.startswith('tc ')],
                         [first_add - 3, first_add - 2, first_add - 1])
        self.assertNotIn(('Port', 'ab12-xi0'), self.ovs.options)

    def test_joining_again_replaces_the_filter_rather_than_stacking_it(self) -> None:
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        self.assertEqual(len(self.tc_calls()), 6)
        self.assertTrue(all(' replace ' in call for call in self.tc_calls()))

    def test_a_refused_filter_fails_the_join_and_adds_no_port(self) -> None:
        self.kernel.fail_next('tc', stderr='no tc')
        with self.assertRaises(LinkError):
            bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        self.assertEqual(self.ovs.members('xc-lab1'), [])

    def test_with_rstp_off_nothing_about_it_is_set(self) -> None:
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'), rstp=False)

        self.assertEqual(self.ovs.options, {})
        self.assertEqual(self.tc_calls(), [])
        self.assertEqual(self.ovs.members('xc-lab1'), ['ab12-xi0'])

    def test_leaving_takes_the_filter_off_the_end(self) -> None:
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))
        bridge.leave(HostEnd('ab12-xi0'))

        self.assertEqual(self.tc_calls()[-1], 'tc qdisc del dev ab12-xi0 clsact')


class LeaveTests(KernelTestCase):
    """Leaving takes an end off; the last one out takes the bridge with it."""

    def setUp(self) -> None:
        super().setUp()
        self.kernel.add_host_end('ab12-xi0')
        self.kernel.add_host_end('cd34-xi0')

    def test_leaving_the_last_member_deletes_the_bridge(self) -> None:
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        bridge.leave(HostEnd('ab12-xi0'))

        self.assertIsNone(bridge.joined_to(HostEnd('ab12-xi0')))
        self.assertNotIn('ab12-xi0', self.kernel.up)
        self.assertEqual(bridge.bridges(), [])

    def test_leaving_a_member_while_another_remains_keeps_the_bridge(self) -> None:
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab1'))

        bridge.leave(HostEnd('ab12-xi0'))

        self.assertIsNone(bridge.joined_to(HostEnd('ab12-xi0')))
        self.assertEqual(bridge.joined_to(HostEnd('cd34-xi0')), 'lab1')
        self.assertEqual(bridge.bridges(), ['xc-lab1'])

    def test_leaving_an_unjoined_end_changes_nothing(self) -> None:
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab1'))

        bridge.leave(HostEnd('ab12-xi0'))

        self.assertEqual(bridge.bridges(), ['xc-lab1'])
        self.assertEqual(bridge.joined_to(HostEnd('cd34-xi0')), 'lab1')


@pytest.mark.unit
class JoinedToTests(KernelTestCase):
    """An end reports the name of its Cross-connect, without the prefix."""

    def setUp(self) -> None:
        super().setUp()
        self.kernel.add_host_end('ab12-xi0')

    def test_a_joined_end_names_its_cross_connect_without_the_prefix(self) -> None:
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

        self.assertEqual(bridge.joined_to(HostEnd('ab12-xi0')), 'lab1')

    def test_an_unjoined_end_names_nothing(self) -> None:
        self.assertIsNone(bridge.joined_to(HostEnd('ab12-xi0')))

    def test_an_unjoined_end_asks_open_vswitch_nothing(self) -> None:
        bridge.joined_to(HostEnd('ab12-xi0'))

        self.assertEqual(self.ovs.commands, [])

    def test_an_end_that_is_gone_names_nothing(self) -> None:
        self.assertIsNone(bridge.joined_to(HostEnd('zz99-xi0')))


@pytest.mark.unit
class BridgesTests(KernelTestCase):
    """The Cross-connects are the Open vSwitch bridges with the prefix, and none when OVS cannot answer."""

    def setUp(self) -> None:
        super().setUp()
        self.kernel.add_host_end('ab12-xi0')
        self.kernel.add_host_end('docker0')
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

    def test_the_hosts_own_bridge_is_not_a_cross_connect(self) -> None:
        self.assertEqual(bridge.bridges(), ['xc-lab1'])

    def test_bridges_is_empty_when_ovs_vsctl_is_missing(self) -> None:
        self.ovs.installed = False

        self.assertEqual(bridge.bridges(), [])


@pytest.mark.unit
class SweepTests(KernelTestCase):
    """Cleanup deletes every Cross-connect bridge, and only the empty ones on a key's sweep."""

    def setUp(self) -> None:
        super().setUp()
        self.kernel.add_host_end('ab12-xi0')
        self.kernel.add_host_end('cd34-xi0')
        self.kernel.add_host_end('docker0')  # the host's own bridge, which no Cross-connect code may touch
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))
        bridge.join(HostEnd('cd34-xi0'), CrossConnectName('lab2'))

    def test_sweep_deletes_every_cross_connect_bridge_and_nothing_else(self) -> None:
        bridge.sweep()

        self.assertEqual(bridge.bridges(), [])
        self.assertIn('docker0', self.kernel.devices)

    def test_deleting_empty_bridges_keeps_one_still_joined(self) -> None:
        self.ovs('del-port', 'xc-lab1', 'ab12-xi0')
        bridge.delete_empty_bridges()

        self.assertEqual(bridge.bridges(), ['xc-lab2'])
        self.assertEqual(bridge.joined_to(HostEnd('cd34-xi0')), 'lab2')


@pytest.mark.unit
class LinkStateTests(KernelTestCase):
    """A host-side end is brought down and up in place: it stays on its Cross-connect, and nothing else changes."""

    def setUp(self) -> None:
        super().setUp()
        self.kernel.add_host_end('ab12-xi0')
        bridge.join(HostEnd('ab12-xi0'), CrossConnectName('lab1'))

    def test_bringing_an_end_down_cuts_its_carrier_and_keeps_it_on_the_bridge(self) -> None:
        bridge.set_link_up('ab12-xi0', False)

        self.assertNotIn('ab12-xi0', self.kernel.up)
        self.assertEqual(bridge.joined_to(HostEnd('ab12-xi0')), 'lab1')
        self.assertEqual(self.ovs.members('xc-lab1'), ['ab12-xi0'])

    def test_bringing_an_end_up_restores_its_carrier(self) -> None:
        bridge.set_link_up('ab12-xi0', False)

        bridge.set_link_up('ab12-xi0', True)

        self.assertIn('ab12-xi0', self.kernel.up)
        self.assertEqual(bridge.joined_to(HostEnd('ab12-xi0')), 'lab1')

    def test_setting_an_end_that_is_gone_is_refused(self) -> None:
        with self.assertRaises(LinkError):
            bridge.set_link_up('nothere-xi0', False)
