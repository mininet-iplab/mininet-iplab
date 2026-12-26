"""Integration tests for External Interfaces joined through Cross-connects.

Three tiny Labs start in one process, each one Router with one External
Interface on one shared segment. The mechanism is proved on the host: an
unjoined end has no carrier and the Lab runs; joined Labs ping across the
segment over IPv4 and IPv6; leaving downs the link; stopping one Lab leaves
the others whole and its end gone; cleanup sweeps a leftover Cross-connect
and end; and a Capture on the External Interface sees the crossing ICMP.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import time
import unittest
from typing import Any, Dict
from unittest.mock import patch

import pytest

from mniplab.crossconnect.values import CrossConnectName, HostEnd
from mniplab import cleanup, kernel
from mniplab.crossconnect import bridge
from mniplab.constants import LAB_KEY_ENV
from mniplab.errors import LinkError
from mniplab.labhandle import LocalLabHandle
from mniplab.net import mnIPLab
from mniplab.tests.fakes import AUTO_EDGE_WAIT
from mniplab.tests.labs import LabCapture, LabCase, discard_unstarted_lab

LAB_KEYS = ('cxa', 'cxb', 'cxc')


def _discard_half_built(key: str) -> None:
    """End the Node shells of a Lab whose build was refused."""
    for net in [net for net in mnIPLab._active_instances if net.lab_key == key]:
        discard_unstarted_lab(net)


def _external_lab(key: str, index: int) -> mnIPLab:
    """Return an unstarted Lab with one Router carrying one External Interface."""
    net = mnIPLab(topo=None, controller=None, lab_key=key)
    net.addRouter('r1')
    net.addExternalInterface('r1', params={
        'ip': f'10.77.0.{index}/24',
        'ip6': f'fd77::{index}/64',
    })
    return net


def _protocol_is(name: str) -> Any:
    return lambda packet: packet['summary']['protocol'] == name


def _carrier(net: mnIPLab, interface: str) -> bool:
    """Whether the Router's Interface has carrier, as ``ip`` reports it."""
    return 'LOWER_UP' in net.get('r1').cmd(f'ip -o link show {shlex.quote(interface)}')


def _received(net: mnIPLab, destination: str, ipv6: bool = False) -> int:
    """How many of two echo requests from the Router came back."""
    output = LocalLabHandle(net).run_ping('r1', destination, count=2, ipv6=ipv6)['output']
    match = re.search(r'(\d+) received', output)
    return int(match.group(1)) if match else 0


def _host_end_exists(host_end: str) -> bool:
    return subprocess.run(
        ['ip', '-o', 'link', 'show', 'dev', host_end],
        capture_output=True, text=True, check=False,
    ).returncode == 0


def _relay_service_lab() -> mnIPLab:
    """Return an unstarted Lab whose DHCP Service serves Pools relayed from another Lab.

    ``r1`` reaches the other Lab's Subnets over its External Interface; ``srv``
    holds the Service and no Interface or Relay on the Pools' Subnets.
    """
    from mniplab.dhcp import DHCPService, Pool

    net = mnIPLab(topo=None, controller=None, lab_key='cxa')
    r1 = net.addRouter('r1')
    srv = net.addHost('srv', defaultRoute='via 203.0.113.1', defaultRoute6='via 2001:db8:100::1')
    net.addExternalInterface(r1, params={'ip': '10.77.0.1/24', 'ip6': 'fd77::1/64'})
    net.addLink(srv, r1, params1={'ip': '203.0.113.67/24', 'ip6': '2001:db8:100::67/64'},
                params2={'ip': '203.0.113.1/24', 'ip6': '2001:db8:100::1/64'})
    r1.add_frr_config('ip route 198.51.100.0/24 10.77.0.2\nipv6 route 2001:db8:200::/64 fd77::2')
    srv.addService(DHCPService(
        Pool(cidr='198.51.100.0/24', start='198.51.100.100', end='198.51.100.199', relayed=True),
        Pool(cidr='2001:db8:200::/64', start='2001:db8:200::100', end='2001:db8:200::199', relayed=True),
    ))
    return net


def _relaying_lab() -> mnIPLab:
    """Return an unstarted Lab whose ``r1`` relays its LAN to the other Lab's Service, and a client ``h1``."""
    from mniplab.dhcp import Relay

    net = mnIPLab(topo=None, controller=None, lab_key='cxb')
    r1 = net.addRouter('r1')
    h1 = net.addHost('h1')
    net.addExternalInterface(r1, params={'ip': '10.77.0.2/24', 'ip6': 'fd77::2/64'})
    net.addLink(r1, h1, params1={'ip': '198.51.100.1/24', 'ip6': '2001:db8:200::1/64'},
                params2={'dhcp4': True, 'dhcp6': True})
    r1.add_frr_config(
        'interface r1-eth1\n'
        ' ipv6 nd prefix 2001:db8:200::/64 no-autoconfig\n'
        ' ipv6 nd managed-config-flag\n'
        ' no ipv6 nd suppress-ra\n'
        'exit\n'
        'ip route 203.0.113.0/24 10.77.0.1\n'
        'ipv6 route 2001:db8:100::/64 fd77::1'
    )
    r1.addRelay(Relay('198.51.100.0/24', '2001:db8:200::/64', server=['203.0.113.67', '2001:db8:100::67']))
    return net


@pytest.mark.integration
@pytest.mark.requires_root
@pytest.mark.requires_ovs
@pytest.mark.shares_host
class CrossConnectRelayedPoolLabTests(LabCase):
    """A Relay in one Lab reaches a DHCP Service in another over a Cross-connect."""

    def test_a_client_behind_the_relay_leases_from_the_other_labs_relayed_pools(self) -> None:
        service_lab = self.start(_relay_service_lab())
        relaying_lab = self.start(_relaying_lab())
        self.addCleanup(bridge.sweep)
        for net in (service_lab, relaying_lab):
            LocalLabHandle(net).join_cross_connect('r1', 'r1-eth0', CrossConnectName('relayed'))
        time.sleep(AUTO_EDGE_WAIT)
        h1 = relaying_lab.get('h1')

        h1.cmd('timeout 30 dhcpcd -1 -B -4 h1-eth0')
        h1.cmd('timeout 30 dhcpcd -1 -B -6 h1-eth0')

        addresses = h1.cmd('ip -o addr show dev h1-eth0')
        self.assertRegex(addresses, r'inet 198\.51\.100\.1\d\d/24', addresses)
        self.assertRegex(addresses, r'inet6 2001:db8:200::1[0-9a-f]{2}/128', addresses)


@pytest.mark.integration
@pytest.mark.requires_root
@pytest.mark.requires_ovs
@pytest.mark.shares_host
class CrossConnectLabTests(LabCase):
    """Labs meet across a Cross-connect as if plugged into one switch, and let go as they stop."""

    def _join(self, net: mnIPLab, name: str) -> Dict[str, Any]:
        entry = LocalLabHandle(net).join_cross_connect('r1', 'r1-eth0', CrossConnectName(name))
        time.sleep(AUTO_EDGE_WAIT)
        return entry

    def test_unjoined_the_external_interface_has_no_carrier_and_the_lab_runs(self) -> None:
        net = self.start(_external_lab('cxa', 1))

        self.assertFalse(_carrier(net, 'r1-eth0'))
        self.assertTrue(_host_end_exists('cxa-xi0'))
        self.assertEqual(LocalLabHandle(net).status()['nodes'], 1)
        self.assertFalse(LocalLabHandle(net).external_interfaces()[0]['joined'])

    def test_two_joined_labs_ping_each_other_over_ipv4_and_ipv6(self) -> None:
        a = self.start(_external_lab('cxa', 1))
        b = self.start(_external_lab('cxb', 2))
        self.addCleanup(bridge.sweep)

        self._join(a, 'itjoin')
        self._join(b, 'itjoin')

        self.assertTrue(_carrier(a, 'r1-eth0'))
        self.assertGreaterEqual(_received(a, '10.77.0.2'), 1)
        self.assertGreaterEqual(_received(a, 'fd77::2', ipv6=True), 1)

    def test_a_third_lab_on_the_same_segment_reaches_both(self) -> None:
        a = self.start(_external_lab('cxa', 1))
        b = self.start(_external_lab('cxb', 2))
        c = self.start(_external_lab('cxc', 3))
        self.addCleanup(bridge.sweep)
        for net in (a, b, c):
            self._join(net, 'itthree')

        self.assertGreaterEqual(_received(a, '10.77.0.2'), 1)
        self.assertGreaterEqual(_received(a, '10.77.0.3'), 1)

    def test_leaving_downs_the_link_and_the_ping_fails(self) -> None:
        a = self.start(_external_lab('cxa', 1))
        b = self.start(_external_lab('cxb', 2))
        self.addCleanup(bridge.sweep)
        self._join(a, 'itleave')
        self._join(b, 'itleave')

        LocalLabHandle(a).leave_cross_connect('r1', 'r1-eth0')

        self.assertFalse(_carrier(a, 'r1-eth0'))
        self.assertEqual(_received(a, '10.77.0.2'), 0)

    def test_a_disabled_member_shows_no_carrier_and_its_traffic_stops_until_enable(self) -> None:
        a = self.start(_external_lab('cxa', 1))
        b = self.start(_external_lab('cxb', 2))
        self.addCleanup(bridge.sweep)
        self._join(a, 'itdisable')
        self._join(b, 'itdisable')
        self.assertGreaterEqual(_received(a, '10.77.0.2'), 1)

        LocalLabHandle(a).set_external_carrier('r1', 'r1-eth0', False)

        self.assertFalse(_carrier(a, 'r1-eth0'))
        self.assertIn('NO-CARRIER', a.get('r1').cmd('ip -o link show r1-eth0'))
        self.assertEqual(_received(a, '10.77.0.2'), 0)
        self.assertEqual(bridge.joined_to(HostEnd('cxa-xi0')), 'itdisable')
        self.assertTrue(_host_end_exists('cxa-xi0'))

        LocalLabHandle(a).set_external_carrier('r1', 'r1-eth0', True)
        time.sleep(AUTO_EDGE_WAIT)

        self.assertTrue(_carrier(a, 'r1-eth0'))
        self.assertGreaterEqual(_received(a, '10.77.0.2'), 1)

    def test_stopping_one_lab_leaves_the_others_whole_and_off_the_segment(self) -> None:
        a = self.start(_external_lab('cxa', 1))
        b = self.start(_external_lab('cxb', 2))
        c = self.start(_external_lab('cxc', 3))
        self.addCleanup(bridge.sweep)
        for net in (a, b, c):
            self._join(net, 'itstop')

        b.stop()

        self.assertFalse(_host_end_exists('cxb-xi0'))
        self.assertGreaterEqual(_received(a, '10.77.0.3'), 1)
        self.assertGreaterEqual(_received(c, '10.77.0.1'), 1)

    def test_a_capture_on_the_external_interface_sees_the_crossing_icmp(self) -> None:
        a = self.start(_external_lab('cxa', 1))
        b = self.start(_external_lab('cxb', 2))
        self.addCleanup(bridge.sweep)
        self._join(a, 'itcap')
        self._join(b, 'itcap')

        packets = LabCapture(a, 'r1', 'r1-eth0', 'icmp').watch(
            'r1', 'ping -c 2 -i 0.2 10.77.0.2', want=2, predicate=_protocol_is('ICMP'),
        )

        self.assertGreaterEqual(len(packets), 2)

    def test_a_join_refused_when_open_vswitch_is_unavailable_leaves_the_lab_running(self) -> None:
        net = self.start(_external_lab('cxa', 1))
        self.addCleanup(bridge.sweep)
        real_probe = kernel.ensure_ovs_available

        def open_vswitch_missing() -> None:
            # The real probe, with ovs-vsctl reported absent, raises the refusal a host
            # without the openvswitch module gets; the module itself is never unloaded.
            with patch('mniplab.kernel.shutil.which', return_value=None):
                real_probe()

        with patch('mniplab.kernel.ensure_ovs_available', side_effect=open_vswitch_missing):
            with self.assertRaises(ValueError) as ctx:
                self._join(net, 'itnoovs')

        self.assertIn('Failed to connect r1-eth0 on r1', str(ctx.exception))
        self.assertIn('sudo modprobe openvswitch', str(ctx.exception))
        self.assertNotIn('xc-itnoovs', bridge.bridges())
        self.assertFalse(_carrier(net, 'r1-eth0'))
        self.assertEqual(LocalLabHandle(net).status()['nodes'], 1)
        self.assertFalse(LocalLabHandle(net).external_interfaces()[0]['joined'])


@pytest.mark.integration
@pytest.mark.requires_root
@pytest.mark.requires_ovs
@pytest.mark.shares_host
class CrossConnectCleanupLabTests(unittest.TestCase):
    """Cleanup sweeps a Cross-connect and an End that no Lab is left holding."""

    def test_cleanup_sweeps_a_leftover_cross_connect_and_end(self) -> None:
        subprocess.run(['ovs-vsctl', '--timeout=5', 'add-br', 'xc-itleft'], check=True)
        subprocess.run(['ip', 'link', 'add', 'cxz-xi0', 'type', 'veth', 'peer', 'name', 'cxz-xi0p'],
                       check=True)
        self.addCleanup(subprocess.run, ['ip', 'link', 'del', 'cxz-xi0p'],
                        capture_output=True, check=False)

        cleanup.cleanup_external_interfaces(verbose=False)

        self.assertFalse(_host_end_exists('cxz-xi0'))
        self.assertFalse(_host_end_exists('xc-itleft'))


def _canvas_topology(address: str) -> Dict[str, Any]:
    """A Canvas definition's Topology: one Router whose External Interface is at ``address``."""
    return {
        'nodes': [{
            'id': 'r1', 'name': 'r1', 'type': 'router', 'protocols': [],
            'frr_config': '', 'fast_timers': False, 'startup': [],
            'external_interfaces': [{'interface_id': 'if-000000000001', 'ipv4': address}],
        }],
        'links': [],
    }


@pytest.mark.integration
@pytest.mark.requires_root
@pytest.mark.requires_ovs
@pytest.mark.shares_host
class CanvasExternalInterfaceLabTests(LabCase):
    """A Canvas draft's External Interface is an Interface like any other: its generated script connects it."""

    def test_a_lab_generated_from_the_canvas_joins_a_cross_connect_and_a_ping_crosses(self) -> None:
        a = self.start_draft(_canvas_topology('10.77.0.1/24'), persistent_config=False,
                             catalog={'name': 'Canvas external'})
        b = self.start(_external_lab('cxb', 2))
        self.addCleanup(bridge.sweep)
        self.assertFalse(LocalLabHandle(a).external_interfaces()[0]['joined'])

        LocalLabHandle(a).join_cross_connect('r1', 'r1-eth0', CrossConnectName('itcanvas'))
        LocalLabHandle(b).join_cross_connect('r1', 'r1-eth0', CrossConnectName('itcanvas'))
        time.sleep(AUTO_EDGE_WAIT)

        self.assertGreaterEqual(_received(a, '10.77.0.2'), 1)

    def test_a_script_declaring_one_address_on_two_external_interfaces_of_a_node_is_refused(self) -> None:
        topology = _canvas_topology('10.77.0.1/24')
        topology['nodes'][0]['external_interfaces'].append(
            {'interface_id': 'if-000000000002', 'ipv4': '10.77.0.1/24'})
        self.addCleanup(cleanup.cleanup_external_interfaces, verbose=False)
        # The refusal comes from build_network(), after the Lab has claimed its key and before
        # start() registers its stop; sweep that key as the Lab process does when a build fails.
        key = patch.dict('os.environ', {LAB_KEY_ENV: 'xclash'})
        key.start()
        self.addCleanup(key.stop)
        self.addCleanup(cleanup.emergency_cleanup, lab_key='xclash')
        self.addCleanup(_discard_half_built, 'xclash')

        with self.assertRaises(LinkError) as ctx:
            self.start_draft(topology, persistent_config=False, catalog={'name': 'Clashing external'})

        self.assertIn('r1', str(ctx.exception))
        self.assertIn('10.77.0.1/24', str(ctx.exception))
