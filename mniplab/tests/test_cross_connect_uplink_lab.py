"""Privileged tests for a Cross-connect's Uplink, against a plain Linux VXLAN far end.

Two Labs join a Cross-connect that has an Uplink to a far end simulated in a
network namespace: a plain Linux ``vxlan`` device with its UDP port set, on a
Linux network namespace reached over a veth underlay. The far end is neither
Open vSwitch nor nftables, so what crosses is what the Uplink's own rewrite and
sender filter let through. The Uplink is made and taken down through the
crossconnect module, and each member's MTU through the Lab handle, as the web
tier does it.

The IPv4 underlay is the main case; the IPv6 underlay gets the MTU and the
do-not-fragment bounds, and the crossing. The keepalive is the real loop the
service starts, run here for the interval the far end must see it within.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple, cast
from unittest.mock import patch

import pytest

from mniplab.crossconnect.values import CrossConnectName, FarEnd, HostEnd, Mtu, UplinkSpec, Vni
from mniplab import cleanup
from mniplab.crossconnect import bridge, flows, naming, uplink
from mniplab.constants import HUB_RSTP_PRIORITY, KEEPALIVE_INTERVAL, RING_PROBE_INTERVAL
from mniplab.labhandle import LocalLabHandle
from mniplab.net import mnIPLab
from mniplab.tests.fakes import join_cross_connect, wait_until
from mniplab.tests.labs import LabCase
from mniplab.webserver.config import settings
from mniplab.webserver.cross_connect import CrossConnectService, keepalive_loop

#: The far end's network namespace, and its two ends of the veth underlay in the root namespace and in it.
FAR_NS = 'xufar'
ROOT_VETH = 'xuh0'
FAR_VETH = 'xuf0'
#: The far end's VXLAN device, and the address of its host on the Labs' segment.
FAR_VXLAN = 'vx0'
FAR_HOST = '10.77.0.9'
#: The Cross-connect under test, the VNI both ends share, and the UDP port (the registered VXLAN port).
CROSS_CONNECT = 'itup'
VNI = 4242
PORT = 4789
#: The underlay addresses per family: this server's end, the far end's, and the MTU a path carries.
UNDERLAY: Dict[str, Dict[str, Any]] = {
    'v4': {'local': '192.0.2.1', 'far': '192.0.2.2', 'mtu': 1450, 'prefix': '24'},
    'v6': {'local': '2001:db8:ff::1', 'far': '2001:db8:ff::2', 'mtu': 1430, 'prefix': '64'},
}
#: One Lab's Router, and its External Interface, which joins the Cross-connect.
ROUTER = 'r1'
INTERFACE = 'r1-eth0'
#: The name of the nftables table the Uplink makes, in each of its families.
UPLINK_TABLE = f'mniplab_xu_{VNI}'
#: The far host's TCP port for the crossing test, and how many bytes a Lab sends across the Uplink.
TCP_PORT = 5001
TCP_BYTES = 1 << 20
#: The second far end, for the two-Uplink test: its own namespace, veth, VXLAN device and far host, with its
#: own Cross-connect, VNI and underlay subnet. Both Uplinks use the registered port on this host.
FAR_NS2 = 'xufar2'
ROOT_VETH2 = 'xuh1'
FAR_VETH2 = 'xuf1'
FAR_VXLAN2 = 'vx1'
FAR_HOST2 = '10.77.0.10'
CROSS_CONNECT2 = 'itup2'
VNI2 = 4343
UNDERLAY2 = {'local': '198.51.100.1', 'far': '198.51.100.2', 'prefix': '24'}


def _run(*argv: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run one command in the root namespace, and return its result."""
    return subprocess.run(list(argv), capture_output=True, text=True, check=check, timeout=60)


def _far(*argv: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run one command in the far end's network namespace, and return its result."""
    return _run('ip', 'netns', 'exec', FAR_NS, *argv, check=check)


def _far2(*argv: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run one command in the second far end's network namespace, and return its result."""
    return _run('ip', 'netns', 'exec', FAR_NS2, *argv, check=check)


def _external_lab(key: str, index: int) -> mnIPLab:
    """Return an unstarted Lab with one Router whose External Interface is at ``10.77.0.<index>``."""
    net = mnIPLab(topo=None, controller=None, lab_key=key)
    net.addRouter(ROUTER)
    net.addExternalInterface(ROUTER, params={
        'ip': f'10.77.0.{index}/24',
        'ip6': f'fd77::{index}/64',
    })
    return net


def _ping(net: mnIPLab, destination: str, size: Optional[int] = None, df: bool = False,
          ipv6: bool = False, count: int = 2) -> int:
    """How many of ``count`` echo requests from the Router came back."""
    flags = ' -6' if ipv6 else ''
    flags += ' -M do' if df else ''
    flags += f' -s {size}' if size is not None else ''
    output = net.get(ROUTER).cmd(f'ping{flags} -c {count} -W 2 {shlex.quote(destination)}')
    match = re.search(r'(\d+) received', output)
    return int(match.group(1)) if match else 0


def _mtu(net: mnIPLab, interface: str = INTERFACE) -> int:
    """The MTU of the Router's End of an External Interface, as its own ``ip`` reports it."""
    output = net.get(ROUTER).cmd(f'ip -o link show dev {shlex.quote(interface)}')
    match = re.search(r'\bmtu (\d+)', output)
    if match is None:
        raise AssertionError(f'no MTU for {interface}: {output!r}')
    return int(match.group(1))


#: How long a wait for a Lab to forward, a far end to answer or a listing to change may take under load.
SETTLE_TIMEOUT = 60.0
#: How long a negative check watches for something that must not happen: a datagram the Uplink must drop, or a
#: flow that must stay at zero. A shorter window would pass for a frame still in flight.
NEGATIVE_WINDOW = 0.5
#: How long a transfer's capture keeps reading after the client has returned: tcpdump prints no end marker, so
#: the last datagrams of the transfer are given this long to be read.
CAPTURE_DRAIN = 2
#: How long the ring stays closed while a test proves no spanning-tree frame reaches a Lab member.
RING_SETTLE = 8


def _wait_for_ping(net: mnIPLab, destination: str, timeout: float = SETTLE_TIMEOUT) -> None:
    """Wait until the Router's ping to ``destination`` is answered: the port forwards and the path is up.

    Args:
        net: The Lab whose Router pings.
        destination: The address to ping.
        timeout: Seconds to wait before failing.
    """
    wait_until(lambda: _ping(net, destination, count=1) >= 1, timeout)


async def _await_ping(net: mnIPLab, destination: str, timeout: float = SETTLE_TIMEOUT) -> None:
    """Wait, in an event loop that keeps running, until the Router's ping to ``destination`` is answered.

    Args:
        net: The Lab whose Router pings.
        destination: The address to ping.
        timeout: Seconds to wait before failing.

    Raises:
        AssertionError: If no ping is answered in time.
    """
    end = time.monotonic() + timeout
    while _ping(net, destination, count=1) < 1:
        if time.monotonic() > end:
            raise AssertionError(f'no ping to {destination} was answered within {timeout} s')
        await asyncio.sleep(0.5)


def _tail(log: Any) -> str:
    """Return what a capture has written so far to its log file, without moving the offset the capture writes at."""
    return os.pread(log.fileno(), 1 << 22, 0).decode('utf-8', 'replace')


def _wait_listening_in_log(log: Any, timeout: float = 10.0) -> None:
    """Wait until a tcpdump writing to ``log`` has opened its capture, which it announces with ``listening on``."""
    wait_until(lambda: 'listening on' in _tail(log), timeout)


def _wait_listening(proc: subprocess.Popen, timeout: float = 10.0) -> None:
    """Wait until a tcpdump with a piped output has opened its capture, which it announces with ``listening on``.

    The announcement line is read and dropped; what the capture prints after it stays on the pipe.

    Args:
        proc: A running tcpdump whose stdout is a pipe, with its stderr merged in.
        timeout: Seconds to wait before failing.

    Raises:
        AssertionError: If the capture does not announce itself in time.
    """
    stdout = proc.stdout
    assert stdout is not None
    announced = threading.Event()

    def read() -> None:
        for line in iter(stdout.readline, ''):
            if 'listening on' in line:
                announced.set()
                return

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    if not announced.wait(timeout):
        raise AssertionError('the capture did not start listening')
    reader.join(timeout)


def _process_gone(pid: int) -> bool:
    """Whether a process has ended: no longer listed, or only a zombie nobody has reaped."""
    try:
        with open(f'/proc/{pid}/stat', encoding='utf-8') as handle:
            return handle.read().rsplit(')', 1)[1].split()[0] == 'Z'
    except (OSError, IndexError):
        return True


def _capture(command: List[str], seconds: float) -> Tuple[subprocess.Popen, float]:
    """Start a capture in the far end's namespace, wait until it listens, and return it with its window.

    Args:
        command: The capture's command and arguments, run in the far end's namespace.
        seconds: How long the capture may run before it is ended.

    Returns:
        The running capture, and the window in seconds.
    """
    proc = subprocess.Popen(
        ['ip', 'netns', 'exec', FAR_NS, *command],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    _wait_listening(proc)
    return proc, seconds


def _finish_capture(proc: subprocess.Popen, seconds: float) -> str:
    """End a far-end capture, returning its output.

    Args:
        proc: The capture, from :func:`_capture`.
        seconds: Its window; the capture is ended once the window has passed.

    Returns:
        What the capture printed.
    """
    try:
        output, _ = proc.communicate(timeout=seconds)
    except subprocess.TimeoutExpired:
        proc.terminate()
        output, _ = proc.communicate(timeout=10)
    return output


def _start_far_tcp_server() -> subprocess.Popen:
    """Start the TCP server in the far end's namespace, and return once it is listening.

    Returns:
        The running server, which :func:`_stop` ends.

    Raises:
        AssertionError: If the server exits before it listens.
    """
    server = subprocess.Popen(
        ['ip', 'netns', 'exec', FAR_NS, 'python3', '-I', '-c', _TCP_SERVER, str(TCP_PORT)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    if server.stdout is None or server.stdout.readline().strip() != 'listening':
        _stop(server)
        raise AssertionError('the TCP server in the far end did not start listening')
    return server


def _stop(proc: subprocess.Popen) -> None:
    """End a background process if it still runs, and reap it.

    Args:
        proc: The process to end.
    """
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=10)
    if proc.stdout is not None:
        proc.stdout.close()


#: A VXLAN frame for the far end's VNI, carrying a minimal Ethernet frame. Sent
#: from an address the Uplink does not accept, and from the far end's own.
_SEND_VXLAN = (
    'import socket,sys\n'
    'src, dst, payload = sys.argv[1], sys.argv[2], bytes.fromhex(sys.argv[3])\n'
    'family = socket.AF_INET6 if ":" in dst else socket.AF_INET\n'
    'sock = socket.socket(family, socket.SOCK_DGRAM)\n'
    'sock.bind((src, 0))\n'
    'sock.sendto(payload, (dst, 4789))\n'
)
#: Eight bytes of VXLAN header for VNI 4242, then an Ethernet frame of 60 bytes.
_VXLAN_FRAME = '0800000000109200' + 'ffffffffffff020000000099' + '0800' + '00' * 46
#: Sends one raw Ethernet frame out of a device in the far end's namespace, as a far server's keepalive leaves its bridge:
#: the far VXLAN device wraps it with its VNI and sends it from port 4789 to port 4789.
_SEND_FRAME = (
    'import socket,sys\n'
    'sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)\n'
    'sock.bind((sys.argv[1], 0))\n'
    'sock.send(bytes.fromhex(sys.argv[2]))\n'
)
#: A keepalive frame: to the keepalive MAC, from a made-up MAC, EtherType 0x88b5, the marker, padded to 60 bytes.
_KEEPALIVE_FRAME = ('034d4c4b4100' '020000000098' '88b5' + b'mniplab-keepalive'.hex()).ljust(120, '0')
#: A TCP server for the far end's namespace, on the port in argv: it counts the bytes a client sends until the
#: client shuts its write side, then replies with the count, so the client reads back what arrived.
_TCP_SERVER = (
    'import socket, sys\n'
    'listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n'
    'listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n'
    'listener.bind(("0.0.0.0", int(sys.argv[1])))\n'
    'listener.listen(1)\n'
    'print("listening", flush=True)\n'
    'conn, _ = listener.accept()\n'
    'conn.settimeout(60)\n'
    'total, chunk = 0, conn.recv(65536)\n'
    'while chunk:\n'
    '    total, chunk = total + len(chunk), conn.recv(65536)\n'
    'conn.sendall(str(total).encode())\n'
    'conn.close()\n'
)
#: A TCP client for a Lab's Router: it sends the given number of bytes to the far host, shuts its write side,
#: and prints the server's reply, which is the count the far host received.
_TCP_CLIENT = (
    'import socket, sys\n'
    'host, port, size = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])\n'
    'sock = socket.create_connection((host, port), timeout=15)\n'
    'sock.sendall(bytes(size))\n'
    'sock.shutdown(socket.SHUT_WR)\n'
    'reply, chunk = b"", sock.recv(64)\n'
    'while chunk:\n'
    '    reply, chunk = reply + chunk, sock.recv(64)\n'
    'print(reply.decode())\n'
)


@pytest.mark.requires_ovs
@pytest.mark.shares_host
class UplinkLabCase(LabCase):
    """Two Labs on a Cross-connect with an Uplink to a far end in a network namespace.

    Attributes:
        family: The underlay's address family, ``v4`` or ``v6``.
    """

    family = 'v4'

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(bridge.sweep)
        self.underlay = UNDERLAY[self.family]
        self._build_far_end()

    def _build_far_end(self) -> None:
        """Make the far end: its namespace, the veth underlay, and a plain Linux VXLAN device on it."""
        local, far = self.underlay['local'], self.underlay['far']
        prefix, mtu = self.underlay['prefix'], self.underlay['mtu']
        _run('ip', 'netns', 'add', FAR_NS)
        self.addCleanup(_run, 'ip', 'netns', 'del', FAR_NS, check=False)
        _run('ip', 'link', 'add', ROOT_VETH, 'type', 'veth', 'peer', 'name', FAR_VETH)
        self.addCleanup(_run, 'ip', 'link', 'del', ROOT_VETH, check=False)
        _run('ip', 'link', 'set', FAR_VETH, 'netns', FAR_NS)
        nodad = ['nodad'] if self.family == 'v6' else []
        family_flag = ['-6'] if self.family == 'v6' else []
        _run('ip', *family_flag, 'addr', 'add', f'{local}/{prefix}', 'dev', ROOT_VETH, *nodad)
        _run('ip', 'link', 'set', ROOT_VETH, 'up')
        # A veth hands checksums over unfilled and unchecked; a real NIC fills them in. Filling them
        # here, as a NIC would, puts a stale outer checksum on the wire where the far end drops it.
        _run('ethtool', '-K', ROOT_VETH, 'tx', 'off')
        _far('ip', *family_flag, 'addr', 'add', f'{far}/{prefix}', 'dev', FAR_VETH, *nodad)
        _far('ip', 'link', 'set', FAR_VETH, 'up')
        _far('ip', 'link', 'set', 'lo', 'up')
        _far('ip', 'link', 'add', FAR_VXLAN, 'type', 'vxlan', 'id', str(VNI),
             'local', far, 'remote', local, 'dstport', str(PORT), 'nolearning')
        _far('ip', 'link', 'set', FAR_VXLAN, 'mtu', str(mtu), 'up')
        _far('ip', 'addr', 'add', f'{FAR_HOST}/24', 'dev', FAR_VXLAN)
        # Its own IPv6 traffic would cross the tunnel and count as received, so none is sent.
        _far('sysctl', '-q', '-w', f'net.ipv6.conf.{FAR_VXLAN}.disable_ipv6=1')

    def assert_no_uplink_table(self) -> None:
        """The Uplink's nftables table is absent in both families, asked for by name."""
        for family in ('ip', 'ip6'):
            self.assertFalse(_uplink_table_present(family), f'table {family} {UPLINK_TABLE} is still on the host')

    def join_and_clamp(self, net: mnIPLab, mtu: int) -> None:
        """Join a Lab's External Interface to the Cross-connect and set its MTU, as the web tier does."""
        handle = LocalLabHandle(net)
        handle.join_cross_connect(ROUTER, INTERFACE, CrossConnectName(CROSS_CONNECT))
        handle.set_external_mtu(ROUTER, INTERFACE, Mtu(mtu))

    def make_uplink(self) -> None:
        """Give the Cross-connect its Uplink, as the web tier does, with this host's address as the local end."""
        far = FarEnd(self.underlay['far'], PORT)
        local = uplink.local_address(self.underlay['local'], far)
        self.assertEqual(local, self.underlay['local'], 'the Uplink address is not held by this host')
        uplink.add_uplink(CrossConnectName(CROSS_CONNECT), UplinkSpec(Vni(VNI), far, Mtu(self.underlay['mtu']), local))
        flows.install_keepalive_counter(CrossConnectName(CROSS_CONNECT), Vni(VNI))
        self.addCleanup(uplink.remove_uplink, CrossConnectName(CROSS_CONNECT), Vni(VNI))

    def start_pair(self) -> Any:
        """Start two Labs, join both to the Cross-connect, give it its Uplink, and return the two Labs."""
        a = self.start(_external_lab('uxa', 1))
        b = self.start(_external_lab('uxb', 2))
        self.join_and_clamp(a, self.underlay['mtu'])
        self.join_and_clamp(b, self.underlay['mtu'])
        self.make_uplink()
        _wait_for_ping(a, FAR_HOST)
        return a, b

    def send_from(self, source: str, payload: str = _VXLAN_FRAME) -> None:
        """Send a VXLAN-shaped datagram from an address in the far end's namespace to this server's Uplink port."""
        _far('python3', '-I', '-c', _SEND_VXLAN, source, self.underlay['local'], payload)

    def far_capture_of_uplink(self, command_node: Any, destination: str, seconds: float) -> str:
        """Capture the far end's underlay while the Router pings the far host, and return what the capture printed."""
        proc, window = _capture(
            ['tcpdump', '-l', '-n', '-i', FAR_VETH, '-c', '6', 'udp and dst port 4789'], seconds,
        )
        command_node.cmd(f'ping -c 2 -W 2 {shlex.quote(destination)}')
        return _finish_capture(proc, window)

    def assert_tcp_crosses_clean(self, net: mnIPLab) -> None:
        """Assert a TCP transfer from a Lab's Router reaches the far host whole, with no bad outer checksum on the underlay.

        The far end's underlay is captured to a file, not a pipe: a verbose
        capture of a transfer outgrows a pipe's buffer, and a capture that
        stalls on a full pipe would miss the datagrams this asserts on.

        Args:
            net: The Lab whose Router sends the transfer.
        """
        local, far = self.underlay['local'], self.underlay['far']
        server = _start_far_tcp_server()
        self.addCleanup(_stop, server)
        with tempfile.TemporaryFile(mode='w+') as log:
            capture = subprocess.Popen(
                ['ip', 'netns', 'exec', FAR_NS, 'tcpdump', '-vv', '-l', '-n', '-i', FAR_VETH,
                 # Only what this server sends: the far end's own frames are captured before their checksums are filled.
                 f'udp and dst port {PORT} and src host {local}'],
                stdout=log, stderr=subprocess.STDOUT,
            )
            _wait_listening_in_log(log)
            reply = net.get(ROUTER).cmd(
                f'python3 -I -c {shlex.quote(_TCP_CLIENT)} {FAR_HOST} {TCP_PORT} {TCP_BYTES}'
            )
            # The capture reads the transfer's last datagrams after the client has returned.
            time.sleep(CAPTURE_DRAIN)
            capture.terminate()
            capture.wait(timeout=10)
            log.seek(0)
            seen = log.read()

        # The Node's shell echoes a '>' continuation prompt per line of the client; the count is the last word.
        self.assertEqual(reply.split()[-1:], [str(TCP_BYTES)])
        self.assertIn(f'{local}.{PORT} > {far}.{PORT}', seen)
        self.assertNotIn('bad udp cksum', seen)


class UplinkLabTests(UplinkLabCase):
    """The Uplink over an IPv4 underlay: crossing, MTU bounds, the far end's view, the filter, keepalive, removal, cleanup."""

    family = 'v4'

    def test_a_ping_crosses_the_uplink_to_the_far_host_and_to_the_other_lab(self) -> None:
        a, b = self.start_pair()

        self.assertGreaterEqual(_ping(a, FAR_HOST), 1)
        self.assertGreaterEqual(_ping(a, '10.77.0.2'), 1)
        self.assertGreaterEqual(_ping(b, FAR_HOST), 1)

    def test_the_far_end_sees_the_tunnel_arrive_from_the_uplink_port(self) -> None:
        a, _ = self.start_pair()
        local, far = self.underlay['local'], self.underlay['far']

        seen = self.far_capture_of_uplink(a.get(ROUTER), FAR_HOST, seconds=10)

        self.assertIn(f'{local}.{PORT} > {far}.{PORT}', seen)

    def test_a_tcp_transfer_from_a_lab_crosses_the_uplink_with_no_bad_outer_checksum(self) -> None:
        a, _ = self.start_pair()

        self.assert_tcp_crosses_clean(a)

    def test_members_are_at_1450_and_a_do_not_fragment_ping_of_1422_crosses_1423_does_not(self) -> None:
        a, b = self.start_pair()

        self.assertEqual(_mtu(a), 1450)
        self.assertEqual(_mtu(b), 1450)
        self.assertGreaterEqual(_ping(a, FAR_HOST, size=1422, df=True), 1)
        self.assertEqual(_ping(a, FAR_HOST, size=1423, df=True), 0)

    def test_a_tunnel_datagram_from_another_address_does_not_get_through(self) -> None:
        self.start_pair()
        _far('ip', 'addr', 'add', '192.0.2.3/24', 'dev', FAR_VETH)
        wait_until(lambda: '192.0.2.3/24' in _far('ip', '-o', 'addr', 'show', 'dev', FAR_VETH).stdout)
        # The Uplink's receive count is the observable that a frame reached it; the stranger must add nothing.
        device = naming.uplink_device(Vni(VNI))
        before = uplink.rx_packets(device)

        self.send_from('192.0.2.3')
        time.sleep(NEGATIVE_WINDOW)

        self.assertEqual(uplink.rx_packets(device), before)

    def test_a_tunnel_frame_from_the_far_end_is_counted_as_received(self) -> None:
        self.start_pair()
        device = naming.uplink_device(Vni(VNI))
        before = uplink.rx_packets(device)

        self.send_from(self.underlay['far'])
        wait_until(lambda: uplink.rx_packets(device) > before)

        self.assertGreater(uplink.rx_packets(device), before)

    def test_a_server_uplink_counts_the_far_ends_keepalive_frame_on_its_own_bridge_and_no_frame(self) -> None:
        a, _ = self.start_pair()
        # Watch a member's Router for the keepalive's EtherType: the bridge's flow must drop it before any Lab.
        watch = a.get(ROUTER).popen(
            ['timeout', '3', 'tcpdump', '-n', '-c', '1', '-i', INTERFACE, 'ether proto 0x88b5'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        _wait_listening(watch)

        # The far server's keepalive: an Ethernet frame sent into its VXLAN device. Nothing from a Lab is sent.
        _far('python3', '-I', '-c', _SEND_FRAME, FAR_VXLAN, _KEEPALIVE_FRAME)
        seen = watch.communicate()[0]

        self.assertGreater(flows.keepalive_count(CrossConnectName(CROSS_CONNECT), Vni(VNI)), 0, 'the keepalive flow heard nothing')
        self.assertIn('0 packets captured', seen, 'the keepalive must not reach the Labs')

    def test_a_plain_datagram_from_the_far_end_is_not_a_keepalive(self) -> None:
        self.start_pair()

        self.send_from(self.underlay['far'], '00')
        time.sleep(NEGATIVE_WINDOW)

        self.assertEqual(flows.keepalive_count(CrossConnectName(CROSS_CONNECT), Vni(VNI)), 0)

    def test_a_keepalive_reaches_the_far_end_within_20_seconds_of_silence(self) -> None:
        self.start_pair()
        local, far = self.underlay['local'], self.underlay['far']
        proc, window = _capture(['tcpdump', '-l', '-n', '-i', FAR_VETH, '-c', '1', _KEEPALIVE_MATCH], seconds=25)

        # The real keepalive loop, run for the interval it sends on: the far end must see it in 20 s.
        async def keep_alive_for_one_interval() -> None:
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(keepalive_loop(CrossConnectName(CROSS_CONNECT), Vni(VNI)), timeout=17)

        asyncio.run(keep_alive_for_one_interval())
        seen = _finish_capture(proc, window)

        self.assertIn(f'{local}.{PORT} > {far}.{PORT}', seen)
        self.assertIn('1 packet captured', seen)

    def test_a_later_join_gets_the_clamped_mtu_and_crosses(self) -> None:
        self.start_pair()
        c = self.start(_external_lab('uxc', 3))

        self.join_and_clamp(c, self.underlay['mtu'])
        _wait_for_ping(c, FAR_HOST)

        self.assertEqual(_mtu(c), 1450)
        self.assertGreaterEqual(_ping(c, FAR_HOST), 1)

    def test_removing_the_uplink_restores_1500_and_cuts_the_far_end_off(self) -> None:
        a, b = self.start_pair()
        self.assertGreaterEqual(_ping(a, FAR_HOST), 1)

        uplink.remove_uplink(CrossConnectName(CROSS_CONNECT), Vni(VNI))
        LocalLabHandle(a).set_external_mtu(ROUTER, INTERFACE, Mtu(1500))
        LocalLabHandle(b).set_external_mtu(ROUTER, INTERFACE, Mtu(1500))

        self.assertEqual(_mtu(a), 1500)
        self.assertEqual(_mtu(b), 1500)
        self.assertEqual(_ping(a, FAR_HOST), 0)
        self.assertGreaterEqual(_ping(a, '10.77.0.2'), 1)
        self.assert_no_uplink_table()

    def test_cleanup_removes_an_uplink_and_its_device_table_and_rules(self) -> None:
        self.start_pair()
        self.assertIn(naming.uplink_device(Vni(VNI)), _links())

        cleanup.cleanup_external_interfaces(verbose=False)

        self.assertNotIn(naming.uplink_device(Vni(VNI)), _links())
        self.assert_no_uplink_table()

    def test_a_dead_labs_key_sweep_takes_down_an_uplink_left_with_no_member(self) -> None:
        bridge_device = naming.bridge_name(CrossConnectName(CROSS_CONNECT))
        _run('ip', 'link', 'add', 'uxz-xi0', 'type', 'veth', 'peer', 'name', 'uxz-xi0p')
        self.addCleanup(_run, 'ip', 'link', 'del', 'uxz-xi0p', check=False)
        bridge.join(HostEnd('uxz-xi0'), CrossConnectName(CROSS_CONNECT))
        uplink.add_uplink(CrossConnectName(CROSS_CONNECT), UplinkSpec(Vni(VNI), FarEnd(self.underlay['far'], PORT), Mtu(self.underlay['mtu'])))
        # The dead Lab's end goes, as its own stop would leave it: its port and device, nothing else.
        _run('ovs-vsctl', '--timeout=5', 'del-port', bridge_device, 'uxz-xi0', check=False)
        _run('ip', 'link', 'del', 'uxz-xi0', check=False)

        cleanup.sweep_root_namespace_by_key('uxz')

        self.assertNotIn(bridge_device, bridge.bridges())
        self.assertNotIn(naming.uplink_device(Vni(VNI)), _links())
        self.assert_no_uplink_table()


class UplinkLabV6Tests(UplinkLabCase):
    """The Uplink over an IPv6 underlay: 1430 members, the do-not-fragment bounds, and the crossing."""

    family = 'v6'

    def test_an_ipv6_far_end_gives_members_1430_and_a_1402_ping_crosses_1403_does_not(self) -> None:
        a, b = self.start_pair()

        self.assertEqual(_mtu(a), 1430)
        self.assertEqual(_mtu(b), 1430)
        self.assertGreaterEqual(_ping(a, FAR_HOST, size=1402, df=True), 1)
        self.assertEqual(_ping(a, FAR_HOST, size=1403, df=True), 0)

    def test_a_tcp_transfer_from_a_lab_crosses_an_ipv6_underlay_with_no_bad_outer_checksum(self) -> None:
        a, _ = self.start_pair()

        self.assert_tcp_crosses_clean(a)

    def test_a_ping_crosses_an_ipv6_underlay_and_the_far_end_sees_the_port(self) -> None:
        a, _ = self.start_pair()
        local, far = self.underlay['local'], self.underlay['far']

        seen = self.far_capture_of_uplink(a.get(ROUTER), FAR_HOST, seconds=10)

        self.assertGreaterEqual(_ping(a, FAR_HOST), 1)
        self.assertIn(f'{local}.{PORT} > {far}.{PORT}', seen)


#: Each control message the filter must keep to the other members: a DHCPv4 server reply
#: (UDP from 67, broadcast), a DHCPv6 server reply (UDP from 547, multicast) and a Router Advertisement.
_SEND_CONTROL = (
    'import socket, struct, sys\n'
    'kind, v4, v6, interface = sys.argv[1:5]\n'
    'index = socket.if_nametoindex(interface)\n'
    'if kind == "dhcpv4":\n'
    '    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n'
    '    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)\n'
    '    sock.bind((v4, 67))\n'
    '    sock.sendto(bytes([2, 1, 6, 0]) + bytes(236) + bytes([99, 130, 83, 99, 255]), ("255.255.255.255", 68))\n'
    'elif kind == "dhcpv6":\n'
    '    sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)\n'
    '    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, index)\n'
    '    sock.bind((v6, 547))\n'
    '    sock.sendto(bytes([7, 0, 0, 1]), ("ff02::1:546", 546, 0, index))\n'
    'else:\n'
    '    sock = socket.socket(socket.AF_INET6, socket.SOCK_RAW, socket.IPPROTO_ICMPV6)\n'
    '    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_IF, index)\n'
    '    sock.sendto(struct.pack("!BBHBBHII", 134, 0, 0, 64, 0, 1800, 0, 0), ("ff02::1", 0, 0, index))\n'
)
#: What tcpdump matches for each control message, at a Lab's end and at the far end's VXLAN device.
_CONTROL_FILTERS = {
    'dhcpv4': 'ip and udp src port 67',
    'dhcpv6': 'ip6 and udp src port 547',
    'ra': 'icmp6 and ip6[40] == 134',
}


class _RunningLabs:
    """The running Labs as the Cross-connect service sees them, each driven through its own Lab handle.

    Attributes:
        nets: Each running Lab, by its key.
    """

    def __init__(self, nets: Dict[str, mnIPLab]) -> None:
        self.nets = nets

    def get(self, key: str) -> Optional[SimpleNamespace]:
        """Return a running Lab's entry for the service, or None when no Lab runs under the key."""
        if key not in self.nets:
            return None
        return SimpleNamespace(key=key, group=key, example='lab')

    def labs(self) -> List[SimpleNamespace]:
        """Return the entry of every running Lab."""
        return [SimpleNamespace(key=key, group=key, example='lab') for key in self.nets]

    async def run(self, key: str, fn: Any, broadcast_topology: bool = False) -> Any:
        """Run one Lab handle operation on a Lab, as the registry's seam does."""
        del broadcast_topology
        return fn(LocalLabHandle(self.nets[key]))


class EquipmentFilterLabTests(UplinkLabCase):
    """An equipment Uplink keeps DHCP and RA between the Labs unless the flag lifts it; a server Uplink carries them all.

    The Labs join through the Cross-connect service, as the web tier does it, so
    the filter is rebuilt by the same path that a later join or a removal takes.
    """

    family = 'v4'

    def setUp(self) -> None:
        super().setUp()
        self.nets: Dict[str, mnIPLab] = {}
        self.indexes: Dict[str, int] = {}
        self.joined: List[str] = []
        self.a = self.start_lab('uxa', 1)
        self.b = self.start_lab('uxb', 2)
        labs = _RunningLabs(self.nets)
        self.service = CrossConnectService(labs=cast(Any, labs), run=labs.run, group_names=lambda: [])
        address = patch.object(settings, 'uplink_address', self.underlay['local'])
        address.start()
        self.addCleanup(address.stop)

    def start_lab(self, key: str, index: int) -> mnIPLab:
        """Start a Lab with one External Interface at ``10.77.0.<index>``, and register it with the service."""
        net = self.start(_external_lab(key, index))
        self.nets[key] = net
        self.indexes[key] = index
        return net

    def join_all(self, *keys: str) -> None:
        """Join each Lab's External Interface to the Cross-connect, through the service."""
        async def join() -> None:
            for key in keys:
                await join_cross_connect(self.service, CROSS_CONNECT, key, ROUTER, INTERFACE)

        asyncio.run(join())
        self.joined.extend(keys)
        for key in keys:
            others = [other for other in self.joined if other != key]
            if others:
                _wait_for_ping(self.nets[key], f'10.77.0.{self.indexes[others[0]]}')

    def add_uplink(self, kind: str = 'equipment', pass_dhcp_ra: bool = False) -> None:
        """Give the Cross-connect its Uplink to the far end, through the service."""
        asyncio.run(self.service.add_uplink(
            CROSS_CONNECT, kind, self.underlay['far'], VNI, PORT, None, pass_dhcp_ra=pass_dhcp_ra,
        ))
        _wait_for_ping(self.a, FAR_HOST)

    def observe(self, kind: str, sender: mnIPLab, index: int, seconds: float = 6) -> Tuple[str, str]:
        """Send one control message from a Lab, and return what the other Lab and the far end each captured.

        Args:
            kind: ``dhcpv4``, ``dhcpv6`` or ``ra``.
            sender: The Lab that sends the message from its Router.
            index: The sender's index, which gives its addresses.
            seconds: How long each capture may watch.

        Returns:
            The other Lab's capture, then the far end's capture, as tcpdump printed them.
        """
        at_b = self.start_capture(self.b.get(ROUTER), _CONTROL_FILTERS[kind])
        at_far, window = _capture(
            ['tcpdump', '-l', '-n', '-i', FAR_VXLAN, '-c', '1', _CONTROL_FILTERS[kind]], seconds,
        )
        sender.get(ROUTER).cmd(
            f'python3 -I -c {shlex.quote(_SEND_CONTROL)} {kind} '
            f'{shlex.quote(f"10.77.0.{index}")} {shlex.quote(f"fd77::{index}")} {INTERFACE}'
        )
        return _finish_capture(at_b, seconds), _finish_capture(at_far, window)

    @staticmethod
    def start_capture(node: Any, match: str) -> subprocess.Popen:
        """Start a capture of one message in a Lab's namespace, wait until it listens, and return it."""
        proc = node.popen(
            ['tcpdump', '-l', '-n', '-i', INTERFACE, '-c', '1', match],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        _wait_listening(proc)
        return proc

    def test_with_the_flag_off_a_dhcpv4_offer_reaches_the_other_lab_and_not_the_far_end(self) -> None:
        self.join_all('uxa', 'uxb')
        self.add_uplink(pass_dhcp_ra=False)

        at_b, at_far = self.observe('dhcpv4', self.a, 1)

        self.assertIn('1 packet captured', at_b)
        self.assertNotIn('1 packet captured', at_far)

    def test_with_the_flag_off_a_dhcpv6_reply_and_a_router_advertisement_stay_off_the_far_end(self) -> None:
        self.join_all('uxa', 'uxb')
        self.add_uplink(pass_dhcp_ra=False)

        for kind in ('dhcpv6', 'ra'):
            with self.subTest(kind=kind):
                at_b, at_far = self.observe(kind, self.a, 1)

                self.assertIn('1 packet captured', at_b)
                self.assertNotIn('1 packet captured', at_far)

    def test_with_the_flag_on_a_dhcpv4_offer_a_dhcpv6_reply_and_a_router_advertisement_reach_the_far_end(self) -> None:
        self.join_all('uxa', 'uxb')
        self.add_uplink(pass_dhcp_ra=True)

        for kind in ('dhcpv4', 'dhcpv6', 'ra'):
            with self.subTest(kind=kind):
                _, at_far = self.observe(kind, self.a, 1)

                self.assertIn('1 packet captured', at_far)

    def test_on_a_server_uplink_a_dhcpv4_offer_a_dhcpv6_reply_and_a_router_advertisement_reach_the_far_end(self) -> None:
        self.join_all('uxa', 'uxb')
        self.add_uplink(kind='server')

        for kind in ('dhcpv4', 'dhcpv6', 'ra'):
            with self.subTest(kind=kind):
                _, at_far = self.observe(kind, self.a, 1)

                self.assertIn('1 packet captured', at_far)

    def test_a_lab_joined_after_the_uplink_is_filtered_as_the_others_are(self) -> None:
        self.join_all('uxa', 'uxb')
        self.add_uplink(pass_dhcp_ra=False)
        self.start_lab('uxc', 3)
        self.join_all('uxc')

        at_b, at_far = self.observe('dhcpv4', self.nets['uxc'], 3)

        self.assertIn('1 packet captured', at_b)
        self.assertNotIn('1 packet captured', at_far)

    def test_removing_the_uplink_leaves_no_filter_for_the_next_uplink(self) -> None:
        self.join_all('uxa', 'uxb')
        self.add_uplink(pass_dhcp_ra=False)
        asyncio.run(self.service.remove_uplink(CROSS_CONNECT, VNI))
        self.assert_no_uplink_table()
        self.add_uplink(kind='server')

        _, at_far = self.observe('dhcpv4', self.a, 1)

        self.assertIn('1 packet captured', at_far)


class TwoUplinksLabTests(UplinkLabCase):
    """Two Cross-connects, each with an Uplink to its own far end, both on the registered VXLAN port.

    The two Uplinks share the host's port, so each one's sender filter must
    keep its own far end's datagrams and drop a stranger's, whatever the other
    Uplink holds. The far ends differ in namespace, VNI and underlay subnet.
    The Labs join through the Cross-connect service, as the web tier does it,
    so the filter is rebuilt over both Uplinks by the path a removal takes.
    """

    family = 'v4'

    def setUp(self) -> None:
        super().setUp()
        self._build_second_far_end()
        self.nets: Dict[str, mnIPLab] = {
            'uxa': self.start(_external_lab('uxa', 1)),
            'uxb': self.start(_external_lab('uxb', 2)),
        }
        labs = _RunningLabs(self.nets)
        self.service = CrossConnectService(labs=cast(Any, labs), run=labs.run, group_names=lambda: [])
        # An Uplink needs this server's Uplink address. This host holds no such address, as behind a NAT, so
        # each device takes the kernel's own source for its far end; one address serves both Uplinks.
        address = patch.object(settings, 'uplink_address', '198.51.100.7')
        address.start()
        self.addCleanup(address.stop)
        asyncio.run(join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE))
        asyncio.run(join_cross_connect(self.service, CROSS_CONNECT2, 'uxb', ROUTER, INTERFACE))
        asyncio.run(self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None))
        asyncio.run(self.service.add_uplink(CROSS_CONNECT2, 'server', UNDERLAY2['far'], VNI2, PORT, None))
        _wait_for_ping(self.nets['uxa'], FAR_HOST)
        _wait_for_ping(self.nets['uxb'], FAR_HOST2)

    def _build_second_far_end(self) -> None:
        """Make the second far end: its namespace, a veth underlay on its own subnet, and a plain Linux VXLAN device on it."""
        local, far = UNDERLAY2['local'], UNDERLAY2['far']
        prefix = UNDERLAY2['prefix']
        _run('ip', 'netns', 'add', FAR_NS2)
        self.addCleanup(_run, 'ip', 'netns', 'del', FAR_NS2, check=False)
        _run('ip', 'link', 'add', ROOT_VETH2, 'type', 'veth', 'peer', 'name', FAR_VETH2)
        self.addCleanup(_run, 'ip', 'link', 'del', ROOT_VETH2, check=False)
        _run('ip', 'link', 'set', FAR_VETH2, 'netns', FAR_NS2)
        _run('ip', 'addr', 'add', f'{local}/{prefix}', 'dev', ROOT_VETH2)
        _run('ip', 'link', 'set', ROOT_VETH2, 'up')
        _run('ethtool', '-K', ROOT_VETH2, 'tx', 'off')
        _far2('ip', 'addr', 'add', f'{far}/{prefix}', 'dev', FAR_VETH2)
        _far2('ip', 'link', 'set', FAR_VETH2, 'up')
        _far2('ip', 'link', 'set', 'lo', 'up')
        _far2('ip', 'link', 'add', FAR_VXLAN2, 'type', 'vxlan', 'id', str(VNI2),
              'local', far, 'remote', local, 'dstport', str(PORT), 'nolearning')
        _far2('ip', 'link', 'set', FAR_VXLAN2, 'mtu', str(UNDERLAY['v4']['mtu']), 'up')
        _far2('ip', 'addr', 'add', f'{FAR_HOST2}/24', 'dev', FAR_VXLAN2)
        _far2('sysctl', '-q', '-w', f'net.ipv6.conf.{FAR_VXLAN2}.disable_ipv6=1')

    def test_each_far_host_answers_a_ping_through_its_own_uplink(self) -> None:
        self.assertGreaterEqual(_ping(self.nets['uxa'], FAR_HOST), 1)
        self.assertGreaterEqual(_ping(self.nets['uxb'], FAR_HOST2), 1)

    def test_a_stranger_is_still_refused_by_each_uplink(self) -> None:
        _far('ip', 'addr', 'add', '192.0.2.3/24', 'dev', FAR_VETH)
        _far2('ip', 'addr', 'add', '198.51.100.3/24', 'dev', FAR_VETH2)
        wait_until(lambda: '192.0.2.3/24' in _far('ip', '-o', 'addr', 'show', 'dev', FAR_VETH).stdout
                   and '198.51.100.3/24' in _far2('ip', '-o', 'addr', 'show', 'dev', FAR_VETH2).stdout)
        device_one, device_two = naming.uplink_device(Vni(VNI)), naming.uplink_device(Vni(VNI2))
        before_one, before_two = uplink.rx_packets(device_one), uplink.rx_packets(device_two)

        _far('python3', '-I', '-c', _SEND_VXLAN, '192.0.2.3', self.underlay['local'], _VXLAN_FRAME)
        _far2('python3', '-I', '-c', _SEND_VXLAN, '198.51.100.3', UNDERLAY2['local'], _VXLAN_FRAME)
        time.sleep(NEGATIVE_WINDOW)

        self.assertEqual(uplink.rx_packets(device_one), before_one)
        self.assertEqual(uplink.rx_packets(device_two), before_two)

    def test_removing_one_uplink_leaves_the_other_far_host_reachable_and_cuts_its_own_off(self) -> None:
        asyncio.run(self.service.remove_uplink(CROSS_CONNECT, VNI))

        self.assertEqual(_ping(self.nets['uxa'], FAR_HOST), 0)
        self.assertGreaterEqual(_ping(self.nets['uxb'], FAR_HOST2), 1)


class HubLabTests(UplinkLabCase):
    """One Cross-connect with an Uplink to each of two far ends, so this server is the hub between them.

    Both far ends hold an address on the Labs' segment. Frames that come in
    through one Uplink leave through the other by the bridge's ordinary
    forwarding, so the far ends reach each other, and the Lab reaches both. The
    Lab joins through the Cross-connect service, as the web tier does it; the
    first Uplink is there before the Lab's traffic starts, and the second is
    added by the tests that need it.
    """

    family = 'v4'

    def setUp(self) -> None:
        super().setUp()
        TwoUplinksLabTests._build_second_far_end(cast(Any, self))
        self.nets: Dict[str, mnIPLab] = {'uxa': self.start(_external_lab('uxa', 1))}
        labs = _RunningLabs(self.nets)
        self.service = CrossConnectService(labs=cast(Any, labs), run=labs.run, group_names=lambda: [])
        address = patch.object(settings, 'uplink_address', '198.51.100.7')
        address.start()
        self.addCleanup(address.stop)
        asyncio.run(join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE))
        asyncio.run(self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None))
        _wait_for_ping(self.nets['uxa'], FAR_HOST)

    def add_second_uplink(self) -> None:
        """Give the Cross-connect its Uplink to the second far end."""
        asyncio.run(self.service.add_uplink(CROSS_CONNECT, 'server', UNDERLAY2['far'], VNI2, PORT, None))
        _wait_for_ping(self.nets['uxa'], FAR_HOST2)

    def far_ping(self, namespace: str, destination: str) -> int:
        """Ping from a far end's namespace, and return how many replies came back."""
        done = _run('ip', 'netns', 'exec', namespace, 'ping', '-c', '2', '-W', '2', destination, check=False)
        match = re.search(r'(\d+) received', done.stdout)
        return int(match.group(1)) if match else 0

    def tcp_from_far(self, client_ns: str, server_ns: str, destination: str, port: int) -> str:
        """Send TCP_BYTES from one far end's namespace to a server in the other, and return the count the server reports."""
        server = subprocess.Popen(
            ['ip', 'netns', 'exec', server_ns, 'python3', '-I', '-c', _TCP_SERVER, str(port)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.addCleanup(_stop, server)
        if server.stdout is None or server.stdout.readline().strip() != 'listening':
            raise AssertionError('the TCP server did not start listening')
        done = _run('ip', 'netns', 'exec', client_ns, 'python3', '-I', '-c', _TCP_CLIENT,
                    destination, str(port), str(TCP_BYTES), check=False)
        return done.stdout.strip()

    def tcp_from_lab(self, server_ns: str, destination: str, port: int) -> str:
        """Send TCP_BYTES from the Lab's Router to a server in a far end's namespace, and return the count it reports."""
        server = subprocess.Popen(
            ['ip', 'netns', 'exec', server_ns, 'python3', '-I', '-c', _TCP_SERVER, str(port)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.addCleanup(_stop, server)
        if server.stdout is None or server.stdout.readline().strip() != 'listening':
            raise AssertionError('the TCP server did not start listening')
        reply = self.nets['uxa'].get(ROUTER).cmd(
            f'python3 -I -c {shlex.quote(_TCP_CLIENT)} {destination} {port} {TCP_BYTES}'
        )
        return reply.split()[-1] if reply.split() else ''

    def test_the_two_far_ends_reach_each_other_across_the_hub_with_ping_and_tcp(self) -> None:
        self.add_second_uplink()

        self.assertGreaterEqual(self.far_ping(FAR_NS, FAR_HOST2), 1)
        self.assertGreaterEqual(self.far_ping(FAR_NS2, FAR_HOST), 1)
        self.assertEqual(self.tcp_from_far(FAR_NS, FAR_NS2, FAR_HOST2, TCP_PORT), str(TCP_BYTES))

    def test_a_hub_lab_reaches_each_far_end_with_ping_and_tcp(self) -> None:
        self.add_second_uplink()

        self.assertGreaterEqual(_ping(self.nets['uxa'], FAR_HOST), 1)
        self.assertGreaterEqual(_ping(self.nets['uxa'], FAR_HOST2), 1)
        self.assertEqual(self.tcp_from_lab(FAR_NS, FAR_HOST, TCP_PORT), str(TCP_BYTES))
        self.assertEqual(self.tcp_from_lab(FAR_NS2, FAR_HOST2, TCP_PORT + 1), str(TCP_BYTES))

    def test_disabling_one_uplink_leaves_the_other_far_end_reachable(self) -> None:
        self.add_second_uplink()

        asyncio.run(self.service.set_uplink_enabled(CROSS_CONNECT, VNI, False))

        self.assertEqual(_ping(self.nets['uxa'], FAR_HOST), 0)
        self.assertGreaterEqual(_ping(self.nets['uxa'], FAR_HOST2), 1)

        asyncio.run(self.service.set_uplink_enabled(CROSS_CONNECT, VNI, True))
        _wait_for_ping(self.nets['uxa'], FAR_HOST)

        self.assertGreaterEqual(_ping(self.nets['uxa'], FAR_HOST), 1)

    def test_an_uplink_added_after_the_lab_joined_carries_traffic_without_rejoining(self) -> None:
        self.assertEqual(_ping(self.nets['uxa'], FAR_HOST2), 0)

        self.add_second_uplink()

        self.assertGreaterEqual(_ping(self.nets['uxa'], FAR_HOST2), 1)
        self.assertEqual(self.tcp_from_lab(FAR_NS2, FAR_HOST2, TCP_PORT), str(TCP_BYTES))


class RingProbeLabTests(UplinkLabCase):
    """A server whose Uplinks are joined into a ring by the far ends finds it and Disables its newest Uplink.

    The hub holds one Lab and an Uplink to each of two far ends. Closing the ring
    joins the far ends to each other: a veth underlay between their namespaces, a
    VXLAN device on it in each, and in each namespace a Linux bridge holding its
    hub-facing VXLAN device and the new one, which carries the far host's address.
    The service runs in one event loop, as the server does, so its ring probe task
    lives for the scenario. A second case joins nothing and proves a tree is left alone.
    """

    family = 'v4'
    RING_VXLANS = (
        (_far, 'xur0', 'xurv0', 'xurb0', FAR_VXLAN, FAR_HOST, '10.99.0.1', '10.99.0.2'),
        (_far2, 'xur1', 'xurv1', 'xurb1', FAR_VXLAN2, FAR_HOST2, '10.99.0.2', '10.99.0.1'),
    )
    RING_VNI = 777
    RING_PORT = 4790

    def setUp(self) -> None:
        super().setUp()
        TwoUplinksLabTests._build_second_far_end(cast(Any, self))
        self.nets: Dict[str, mnIPLab] = {'uxa': self.start(_external_lab('uxa', 1))}
        labs = _RunningLabs(self.nets)
        self.labs = labs
        self.service = CrossConnectService(labs=cast(Any, labs), run=labs.run, group_names=lambda: [])
        address = patch.object(settings, 'uplink_address', '198.51.100.7')
        address.start()
        self.addCleanup(address.stop)

    def close_the_ring(self) -> None:
        """Join the two far ends to each other, with a bridge in each namespace over the hub-facing device and the new one."""
        _run('ip', 'link', 'add', 'xur0', 'type', 'veth', 'peer', 'name', 'xur1')
        self.addCleanup(_run, 'ip', 'link', 'del', 'xur0', check=False)
        _run('ip', 'link', 'set', 'xur0', 'netns', FAR_NS)
        _run('ip', 'link', 'set', 'xur1', 'netns', FAR_NS2)
        for run, veth, vxlan, bridge, hub_facing, host, local, remote in self.RING_VXLANS:
            run('ip', 'addr', 'add', f'{local}/24', 'dev', veth)
            run('ip', 'link', 'set', veth, 'up')
            run('ethtool', '-K', veth, 'tx', 'off', check=False)
            run('ip', 'link', 'add', vxlan, 'type', 'vxlan', 'id', str(self.RING_VNI), 'local', local,
                'remote', remote, 'dstport', str(self.RING_PORT), 'nolearning')
            run('ip', 'link', 'set', vxlan, 'mtu', '1450')
            run('ip', 'link', 'add', bridge, 'type', 'bridge', 'stp_state', '0')
            # A Linux bridge with STP off forwards BPDUs, which a server without RSTP drops; drop them so
            # this far end stands for that server and the hub's RSTP never sees its own BPDU come back.
            run('nft', 'add', 'table', 'bridge', 'xurdrop')
            run('nft', 'add', 'chain', 'bridge', 'xurdrop', 'pre',
                '{ type filter hook prerouting priority -300; }')
            run('nft', 'add', 'rule', 'bridge', 'xurdrop', 'pre', 'ether', 'daddr', '01:80:c2:00:00:00', 'drop')
            # A ring floods what it carries; with no IPv6 on the bridge, only the probe and the Lab's own frames do.
            run('sysctl', '-q', '-w', f'net.ipv6.conf.{bridge}.disable_ipv6=1')
            run('sysctl', '-q', '-w', f'net.ipv6.conf.{vxlan}.disable_ipv6=1')
            run('ip', 'addr', 'del', f'{host}/24', 'dev', hub_facing)
            run('ip', 'link', 'set', hub_facing, 'master', bridge)
            run('ip', 'link', 'set', vxlan, 'master', bridge)
            run('ip', 'link', 'set', vxlan, 'up')
            run('ip', 'link', 'set', bridge, 'up')
            run('ip', 'addr', 'add', f'{host}/24', 'dev', bridge)

    async def listed(self) -> Dict[int, Dict[str, Any]]:
        """Return the Cross-connect's Uplinks as the listing shows them, by VNI."""
        listing = await self.service.list_cross_connects()
        (entry,) = [c for c in listing['cross_connects'] if c['name'] == CROSS_CONNECT]
        return {u['vni']: u for u in entry['uplinks']}

    async def listed_once_disabled(self, vni: int, deadline: float = 300.0) -> Dict[int, Dict[str, Any]]:
        """Return the listing once the Uplink is Disabled, or as it stands at the deadline.

        A closed ring keeps the switch busy, so ticks take tens of seconds (up to 86 s apart were seen, and
        three of them, as a server with only old Uplinks needs, took about 150 s); the wait is a poll, not a fixed pause.
        The poll reads the service's own record, as a listing holds the serial lock the ring tick needs.
        """
        end = time.monotonic() + deadline
        while not vni in self.service.disabled_uplinks and time.monotonic() < end:
            await asyncio.sleep(0.5)
        return await self.listed()

    def test_a_ring_is_found_and_the_newest_uplink_disabled_with_no_probe_reaching_the_lab(self) -> None:
        interval = RING_PROBE_INTERVAL
        capture = self.nets['uxa'].get(ROUTER).popen(
            ['tcpdump', '-l', '-n', '-e', '-i', INTERFACE, 'ether proto 0x88b6'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.addCleanup(_stop, capture)
        _wait_listening(capture)

        async def scenario() -> Dict[int, Dict[str, Any]]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None)
            await self.service.add_uplink(CROSS_CONNECT, 'server', UNDERLAY2['far'], VNI2, PORT, None)
            self.close_the_ring()
            return await self.listed_once_disabled(VNI2)

        uplinks = asyncio.run(scenario())

        capture.terminate()
        heard = capture.communicate(timeout=10)[0]
        self.assertEqual((uplinks[VNI2]['disabled'], uplinks[VNI2]['disabled_reason']), (True, 'ring found'))
        self.assertEqual((uplinks[VNI]['disabled'], uplinks[VNI]['disabled_reason']), (False, None))
        self.assertNotIn('0x88b6', heard)
        # The ring is broken: the Lab reaches the first far host, and the second through it.
        self.assertGreaterEqual(_ping(self.nets['uxa'], FAR_HOST), 1)
        self.assertGreaterEqual(_ping(self.nets['uxa'], FAR_HOST2), 1)

    def test_a_ring_through_old_uplinks_is_left_alone_at_first_and_then_cut(self) -> None:
        interval = RING_PROBE_INTERVAL
        self.service = CrossConnectService(
            labs=cast(Any, self.labs), run=self.labs.run, group_names=lambda: [], ring_fresh_seconds=0,
        )

        async def scenario() -> Tuple[Dict[int, Dict[str, Any]], Dict[int, Dict[str, Any]]]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None)
            await self.service.add_uplink(CROSS_CONNECT, 'server', UNDERLAY2['far'], VNI2, PORT, None)
            self.close_the_ring()
            await asyncio.sleep(1.5 * interval)
            early = await self.listed()
            return early, await self.listed_once_disabled(VNI2)

        early, late = asyncio.run(scenario())

        self.assertEqual([u['disabled'] for u in early.values()], [False, False])
        self.assertEqual((late[VNI2]['disabled'], late[VNI2]['disabled_reason']), (True, 'ring found'))

    def test_a_hub_with_two_far_ends_that_are_not_joined_disables_nothing(self) -> None:
        interval = RING_PROBE_INTERVAL

        async def scenario() -> Dict[int, Dict[str, Any]]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None)
            await self.service.add_uplink(CROSS_CONNECT, 'server', UNDERLAY2['far'], VNI2, PORT, None)
            await asyncio.sleep(3 * interval)
            return await self.listed()

        uplinks = asyncio.run(scenario())

        self.assertEqual([(u['disabled'], u['disabled_reason']) for u in uplinks.values()],
                         [(False, None), (False, None)])


#: The addresses of the RSTP far ends' hosts on the Labs' segment, and the underlays of their Uplinks to the hub.
RSTP_HOSTS = {'B': '10.77.0.21', 'C': '10.77.0.22'}
RSTP_UNDERLAYS = {'B': ('10.97.1.1', '10.97.1.2'), 'C': ('10.97.2.1', '10.97.2.2')}
RSTP_VNIS = {'B': 6001, 'C': 6002}
#: The underlay between the two far ends, and the VNI of the tunnel that closes the ring.
RSTP_LINK = ('10.97.3.1', '10.97.3.2')
RSTP_LINK_VNI = 6003
#: An EtherType nothing else on the segment sends, for the broadcast the far ends count.
_BROADCAST_FRAME = ('ffffffffffff' '020000000077' '88b7' + b'rstp-broadcast'.hex()).ljust(120, '0')
#: The longest, in seconds, a test keeps the ring closed.
RING_OPEN_LIMIT = 30


class FarServer:
    """A far server simulated in a network namespace with its own Open vSwitch running RSTP.

    The kernel datapath is per namespace, so each far server runs its own
    ``ovsdb-server`` and ``ovs-vswitchd`` in its namespace and never touches the
    host's. Its bridge is in standalone fail mode, as the Cross-connect's is, and its
    host is a veth pair: one end a bridge port with the same BPDU drop as a Lab member's, the other, in a
    namespace of its own, holding an address on the Labs' segment.

    Attributes:
        letter: ``B`` or ``C``.
        namespace: The network namespace's name.
        bridge: The bridge's name.
        directory: Where its database, sockets and pidfiles live.
        host_port: The bridge's end of its host's veth pair.
        host_device: The host's end, in ``host_namespace``, which holds the address.
    """

    def __init__(self, letter: str) -> None:
        self.letter = letter
        self.namespace = f'xurs{letter.lower()}'
        self.bridge = f'xr-{letter.lower()}'
        self.host_port = f'fh{letter.lower()}h'
        self.host_device = f'fh{letter.lower()}f'
        self.host_namespace = f'xurh{letter.lower()}'
        self.directory = tempfile.mkdtemp(prefix=f'xurs{letter.lower()}-')

    def vsctl(self, *args: str) -> subprocess.CompletedProcess:
        """Run ``ovs-vsctl`` against this server's database."""
        return subprocess.run(
            ['ovs-vsctl', f'--db=unix:{self.directory}/db.sock', '--timeout=10', *args],
            capture_output=True, text=True, timeout=30, check=True,
            env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'OVS_RUNDIR': self.directory},
        )

    def run(self, *argv: str, check: bool = True) -> subprocess.CompletedProcess:
        """Run one command in this server's namespace."""
        return _run('ip', 'netns', 'exec', self.namespace, *argv, check=check)

    def start(self, priority: int, address: Optional[str] = None) -> None:
        """Make the namespace and its Open vSwitch, a bridge with RSTP on, and the host port.

        Args:
            priority: The bridge's RSTP priority.
            address: The bridge's RSTP address, or None to keep the one it has; a low one
                wins root against equal priorities.
        """
        environment = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'OVS_RUNDIR': self.directory}
        _run('ip', 'netns', 'add', self.namespace)
        self.run('ip', 'link', 'set', 'lo', 'up')
        _run('ovsdb-tool', 'create', f'{self.directory}/conf.db', '/usr/share/openvswitch/vswitch.ovsschema')
        subprocess.run(
            ['ovsdb-server', f'{self.directory}/conf.db', f'--remote=punix:{self.directory}/db.sock',
             f'--pidfile={self.directory}/ovsdb.pid', f'--unixctl={self.directory}/ovsdb.ctl',
             f'--log-file={self.directory}/ovsdb.log', '--detach', '--no-chdir'],
            check=True, timeout=30, env=environment)
        self.vsctl('--no-wait', 'init')
        subprocess.run(
            ['ip', 'netns', 'exec', self.namespace, 'ovs-vswitchd', f'unix:{self.directory}/db.sock',
             f'--pidfile={self.directory}/vsd.pid', f'--unixctl={self.directory}/vsd.ctl',
             f'--log-file={self.directory}/vswitchd.log', '--detach', '--no-chdir'],
            check=True, timeout=30, env=environment)
        self.vsctl('add-br', self.bridge, '--', 'set-fail-mode', self.bridge, 'standalone')
        self.vsctl('set', 'Bridge', self.bridge, 'rstp_enable=true', f'other_config:rstp-priority={priority}')
        if address is not None:
            self.vsctl('set', 'Bridge', self.bridge, f'other_config:rstp-address={address}')
        self.run('ip', 'link', 'set', self.bridge, 'up')
        _run('ip', 'netns', 'add', self.host_namespace)
        self.run('ip', 'link', 'add', self.host_port, 'type', 'veth', 'peer', 'name', self.host_device,
                 'netns', self.host_namespace)
        self.run('tc', 'qdisc', 'add', 'dev', self.host_port, 'clsact')
        for hook in ('ingress', 'egress'):
            self.run('tc', 'filter', 'add', 'dev', self.host_port, hook, 'protocol', 'all', 'flower',
                     'dst_mac', '01:80:c2:00:00:00', 'action', 'drop')
        self.vsctl('add-port', self.bridge, self.host_port)
        self.run('ip', 'link', 'set', self.host_port, 'up')
        _run('ip', 'netns', 'exec', self.host_namespace, 'ip', 'link', 'set', 'lo', 'up')
        _run('ip', 'netns', 'exec', self.host_namespace, 'ip', 'addr', 'add',
             f'{RSTP_HOSTS[self.letter]}/24', 'dev', self.host_device)
        _run('ip', 'netns', 'exec', self.host_namespace, 'ip', 'link', 'set', self.host_device, 'up')

    def stop(self) -> None:
        """Stop its Open vSwitch and remove its namespace and directory."""
        pids: List[int] = []
        for pidfile in ('vsd.pid', 'ovsdb.pid'):
            try:
                with open(f'{self.directory}/{pidfile}', encoding='utf-8') as handle:
                    pid = handle.read().strip()
                _run('kill', pid, check=False)
                pids.append(int(pid))
            except (OSError, ValueError):
                pass
        end = time.monotonic() + 10
        while not all(_process_gone(pid) for pid in pids) and time.monotonic() < end:
            time.sleep(0.05)
        _run('ip', 'netns', 'del', self.namespace, check=False)
        _run('ip', 'netns', 'del', self.host_namespace, check=False)
        _run('rm', '-rf', self.directory, check=False)

    def add_tunnel(self, vni: int, local: str, remote: str, device: str, up: bool = True) -> None:
        """Add a VXLAN device, a port of the bridge that takes part in RSTP, over an underlay already up."""
        self.run('ip', 'link', 'add', device, 'type', 'vxlan', 'id', str(vni), 'local', local,
                 'remote', remote, 'dstport', str(PORT), 'nolearning')
        self.run('ethtool', '-K', device, 'tx', 'off', check=False)
        self.run('ip', 'link', 'set', device, 'mtu', '1450')
        self.vsctl('add-port', self.bridge, device)
        if up:
            self.run('ip', 'link', 'set', device, 'up')

    def port_state(self, device: str) -> Tuple[str, str]:
        """Return the RSTP role and state of one of its ports, empty strings when it reports none."""
        done = subprocess.run(
            ['ovs-vsctl', f'--db=unix:{self.directory}/db.sock', '--timeout=10', 'get', 'Port', device,
             'rstp_status:rstp_port_role', 'rstp_status:rstp_port_state'],
            capture_output=True, text=True, timeout=30, check=False,
            env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'OVS_RUNDIR': self.directory})
        values = [line.strip().strip('"') for line in done.stdout.splitlines()]
        return (values[0], values[1]) if done.returncode == 0 and len(values) == 2 else ('', '')


@pytest.mark.requires_ovs
@pytest.mark.shares_host
class UplinkRstpLabTests(LabCase):
    """A hub with a Lab and server Uplinks to two far servers that run RSTP: a ring between the far ends is blocked, not cut.

    Each far server is a namespace with its own Open vSwitch (see
    :class:`FarServer`), so BPDUs cross the Uplinks. The far ends' priority is
    the hub's, and their bridge addresses are lower than any the hub has, so
    left to MACs a far end would be root. The hub's priority, set when the hub is
    marked, makes it root, and RSTP blocks a port between the far ends. The ring is closed for at most :data:`RING_OPEN_LIMIT` seconds
    and opened again in a ``finally`` and a cleanup. The service runs in one
    event loop, as the server does, so the ring probe lives for the scenario.
    """

    FAR_PRIORITY = 32768
    FAR_ADDRESSES = {'B': '00:00:00:00:00:0b', 'C': '00:00:00:00:00:0c'}
    LINK_DEVICES = {'B': 'xul-b', 'C': 'xul-c'}

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(bridge.sweep)
        self.far = {letter: FarServer(letter) for letter in ('B', 'C')}
        for server in self.far.values():
            self.addCleanup(server.stop)
            server.start(self.FAR_PRIORITY, self.FAR_ADDRESSES[server.letter])
        self.nets: Dict[str, mnIPLab] = {'uxa': self.start(_external_lab('uxa', 1))}
        labs = _RunningLabs(self.nets)
        self.service = CrossConnectService(
            labs=cast(Any, labs), run=labs.run, group_names=lambda: [], keepalive_interval=1.0,
        )
        address = patch.object(settings, 'uplink_address', '198.51.100.7')
        address.start()
        self.addCleanup(address.stop)
        self.build_underlays()

    def build_underlays(self) -> None:
        """Wire each far server to the hub by a veth underlay, and the two far servers to each other by one, tunnel devices not yet made on the ring."""
        for letter, (hub_side, far_side) in RSTP_UNDERLAYS.items():
            server = self.far[letter]
            hub_veth, far_veth = f'xuh{letter.lower()}', f'xuf{letter.lower()}'
            _run('ip', 'link', 'add', hub_veth, 'type', 'veth', 'peer', 'name', far_veth)
            self.addCleanup(_run, 'ip', 'link', 'del', hub_veth, check=False)
            _run('ip', 'link', 'set', far_veth, 'netns', server.namespace)
            _run('ip', 'addr', 'add', f'{hub_side}/24', 'dev', hub_veth)
            _run('ip', 'link', 'set', hub_veth, 'up')
            _run('ethtool', '-K', hub_veth, 'tx', 'off')
            server.run('ip', 'addr', 'add', f'{far_side}/24', 'dev', far_veth)
            server.run('ip', 'link', 'set', far_veth, 'up')
            server.run('ethtool', '-K', far_veth, 'tx', 'off', check=False)
            server.add_tunnel(RSTP_VNIS[letter], far_side, hub_side, f'xu-{letter.lower()}')
        _run('ip', 'link', 'add', 'xurl0', 'type', 'veth', 'peer', 'name', 'xurl1')
        self.addCleanup(_run, 'ip', 'link', 'del', 'xurl0', check=False)
        for veth, letter, address in (('xurl0', 'B', RSTP_LINK[0]), ('xurl1', 'C', RSTP_LINK[1])):
            _run('ip', 'link', 'set', veth, 'netns', self.far[letter].namespace)
            self.far[letter].run('ip', 'addr', 'add', f'{address}/24', 'dev', veth)
            self.far[letter].run('ethtool', '-K', veth, 'tx', 'off', check=False)

    def close_the_ring(self) -> None:
        """Join the far servers to each other: a tunnel between them, a port of each one's bridge, brought up on both ends."""
        for letter, veth, local, remote in (('B', 'xurl0', RSTP_LINK[0], RSTP_LINK[1]),
                                            ('C', 'xurl1', RSTP_LINK[1], RSTP_LINK[0])):
            self.far[letter].run('ip', 'link', 'set', veth, 'up')
            self.far[letter].add_tunnel(RSTP_LINK_VNI, local, remote, self.LINK_DEVICES[letter])

    def open_the_ring(self) -> None:
        """Take the tunnel between the far servers down again, on both ends."""
        for letter, device in self.LINK_DEVICES.items():
            self.far[letter].run('ip', 'link', 'set', device, 'down', check=False)

    async def listed(self) -> Dict[int, Dict[str, Any]]:
        """Return the Cross-connect's Uplinks as the listing shows them, by VNI."""
        listing = await self.service.list_cross_connects()
        (entry,) = [c for c in listing['cross_connects'] if c['name'] == CROSS_CONNECT]
        return {u['vni']: u for u in entry['uplinks']}

    async def hub(self) -> None:
        """Join the Lab, mark the hub, add a server Uplink to each far server, wait until the Lab reaches both far hosts, and check it."""
        await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
        await self.service.set_hub(CROSS_CONNECT, True)
        for letter, (_hub_side, far_side) in RSTP_UNDERLAYS.items():
            await self.service.add_uplink(CROSS_CONNECT, 'server', far_side, RSTP_VNIS[letter], PORT, None)
        for address in RSTP_HOSTS.values():
            await _await_ping(self.nets['uxa'], address)
        for letter, address in RSTP_HOSTS.items():
            self.assertGreaterEqual(_ping(self.nets['uxa'], address), 1, f'the Lab cannot reach far host {letter}')

    async def blocked_between_far_ends(self, seconds: float) -> List[Tuple[str, str, str]]:
        """Poll until a port of the link between the far ends is Alternate Discarding, or the time is up, and return the states seen.

        Returns:
            One ``(letter, role, state)`` for each end of the link, as last read.
        """
        end = time.monotonic() + seconds
        while True:
            states = [(letter, *self.far[letter].port_state(device)) for letter, device in self.LINK_DEVICES.items()]
            if any((role, state) == ('Alternate', 'Discarding') for _letter, role, state in states) \
                    or time.monotonic() >= end:
                return states
            await asyncio.sleep(0.25)

    @staticmethod
    def hub_port_state(vni: int) -> Tuple[str, str]:
        """Return the RSTP role and state of the hub's Uplink port for one VNI, empty strings when it reports none."""
        done = _run('ovs-vsctl', 'get', 'Port', naming.uplink_device(Vni(vni)),
                    'rstp_status:rstp_port_role', 'rstp_status:rstp_port_state', check=False)
        values = [line.strip().strip('"') for line in done.stdout.splitlines()]
        return (values[0], values[1]) if done.returncode == 0 and len(values) == 2 else ('', '')

    def count_broadcast(self, letter: str, seconds: float) -> subprocess.Popen:
        """Start a capture of the test broadcast on a far server's host port, and wait until it listens."""
        proc = subprocess.Popen(
            ['ip', 'netns', 'exec', self.far[letter].host_namespace, 'tcpdump', '-l', '-n', '-e',
             '-i', self.far[letter].host_device, 'ether proto 0x88b7'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.addCleanup(_stop, proc)
        _wait_listening(proc)
        return proc

    def test_a_ring_between_the_far_ends_is_blocked_with_no_storm_and_no_uplink_disabled(self) -> None:
        captures: Dict[str, subprocess.Popen] = {}

        async def scenario() -> Tuple[List[Tuple[str, str, str]], Dict[int, Dict[str, Any]],
                                      Dict[int, Dict[str, Any]], Dict[str, str]]:
            await self.hub()
            captures.update({letter: self.count_broadcast(letter, 12) for letter in self.far})
            self.addCleanup(self.open_the_ring)
            started = time.monotonic()
            try:
                self.close_the_ring()
                states = await self.blocked_between_far_ends(5)
                early = await self.listed()
                self.nets['uxa'].get(ROUTER).cmd(
                    f'python3 -I -c {shlex.quote(_SEND_FRAME)} {INTERFACE} {_BROADCAST_FRAME}')
                await asyncio.sleep(3 * RING_PROBE_INTERVAL + 1)
                late = await self.listed()
                self.assertLess(time.monotonic() - started, RING_OPEN_LIMIT)
            finally:
                self.open_the_ring()
            heard: Dict[str, str] = {}
            for letter, proc in captures.items():
                proc.terminate()
                heard[letter] = proc.communicate(timeout=10)[0]
            return states, early, late, heard

        states, early, late, heard = asyncio.run(scenario())

        self.assertEqual(sum((role, state) == ('Alternate', 'Discarding') for _l, role, state in states), 1, states)
        for uplinks in (early, late):
            self.assertEqual([(u['disabled'], u['disabled_reason']) for u in uplinks.values()],
                             [(False, None), (False, None)])
        for letter, output in heard.items():
            with self.subTest(far=letter):
                self.assertEqual(sum('88b7' in line for line in output.splitlines()), 1, output)

    def test_the_hub_stays_root_whatever_the_far_ends_addresses_so_the_cut_is_between_them(self) -> None:
        async def scenario() -> Tuple[List[Tuple[str, str, str]], List[Tuple[str, str]]]:
            await self.hub()
            self.addCleanup(self.open_the_ring)
            try:
                self.close_the_ring()
                states = await self.blocked_between_far_ends(8)
                hub_ports = [self.hub_port_state(RSTP_VNIS[letter]) for letter in ('B', 'C')]
            finally:
                self.open_the_ring()
            return states, hub_ports

        states, hub_ports = asyncio.run(scenario())

        self.assertEqual(sum((role, state) == ('Alternate', 'Discarding') for _l, role, state in states), 1, states)
        self.assertEqual(hub_ports, [('Designated', 'Forwarding')] * 2)

    def far_keepalive_count(self, letter: str) -> int:
        """Return how many keepalive frames a far server's counting flow has matched."""
        done = subprocess.run(
            ['ovs-ofctl', 'dump-flows', self.far[letter].bridge, 'cookie=0x300/-1'],
            capture_output=True, text=True, timeout=30, check=True,
            env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'OVS_RUNDIR': self.far[letter].directory})
        return sum(int(n) for n in re.findall(r'n_packets=(\d+)', done.stdout))

    def count_keepalives_on(self, letter: str, device: str) -> None:
        """Install a flow on a far server's bridge that counts, and drops, keepalive frames arriving on one tunnel port.

        The far end runs plain Open vSwitch, not this code, so the flow stands in for
        the counting flow a Cross-connect's own bridge has.
        """
        server = self.far[letter]
        ofport = server.vsctl('get', 'Interface', device, 'ofport').stdout.strip()
        subprocess.run(
            ['ovs-ofctl', 'add-flow', server.bridge,
             f'cookie=0x300,priority=300,in_port={ofport},dl_type=0x88b5,dl_dst=03:4d:4c:4b:41:00,actions=drop'],
            capture_output=True, text=True, timeout=30, check=True,
            env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'OVS_RUNDIR': server.directory})

    def test_the_hub_keepalive_reaches_a_far_end_over_an_uplink_whose_port_rstp_blocks(self) -> None:
        # Both ends of a blocked Uplink should read far end up. In this rig the blocked
        # Uplink would be the one between far ends, whose tunnel ports are plain Open vSwitch ports in their own
        # vswitchd: nothing of this code runs on them. The nearest true thing is the hub's own Uplink: far
        # end C is made the better bridge on its segment, so the hub's port toward C is blocked, and the far
        # end must still count the hub's keepalives. The hub's own count of C needs C to send, which it does not.
        async def scenario() -> Tuple[Tuple[str, str], int, int]:
            self.far['B'].vsctl('set', 'Bridge', self.far['B'].bridge, 'other_config:rstp-priority=0')
            self.far['C'].vsctl('set', 'Bridge', self.far['C'].bridge,
                                f'other_config:rstp-priority={HUB_RSTP_PRIORITY}')
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            for letter, (_hub_side, far_side) in RSTP_UNDERLAYS.items():
                await self.service.add_uplink(CROSS_CONNECT, 'server', far_side, RSTP_VNIS[letter], PORT, None)
            self.count_keepalives_on('C', 'xu-c')
            self.addCleanup(self.open_the_ring)
            started = time.monotonic()
            try:
                self.close_the_ring()
                end = started + 10
                while self.hub_port_state(RSTP_VNIS['C']) != ('Alternate', 'Discarding') and time.monotonic() < end:
                    await asyncio.sleep(0.25)
                blocked = self.hub_port_state(RSTP_VNIS['C'])
                before = self.far_keepalive_count('C')
                end = time.monotonic() + 2 * self.service.keepalive_interval + 10
                while self.far_keepalive_count('C') - before < 2 and time.monotonic() < end:
                    await asyncio.sleep(0.25)
                after = self.far_keepalive_count('C')
                self.assertLess(time.monotonic() - started, RING_OPEN_LIMIT)
            finally:
                self.open_the_ring()
                await self.service.shutdown()
            return blocked, before, after

        blocked, before, after = asyncio.run(scenario())

        self.assertEqual(blocked, ('Alternate', 'Discarding'))
        self.assertGreaterEqual(after - before, 2, 'the blocked Uplink sent no keepalive to its far end')

    def test_when_the_underlay_to_far_end_one_goes_down_the_spare_carries_ping_and_tcp(self) -> None:
        async def scenario() -> int:
            await self.hub()
            self.addCleanup(self.open_the_ring)
            self.close_the_ring()
            await self.blocked_between_far_ends(8)
            _run('ip', 'link', 'set', 'xuhb', 'down')
            start = time.monotonic()
            while _ping(self.nets['uxa'], RSTP_HOSTS['B'], count=1) < 1:
                self.assertLess(time.monotonic() - start, 10, 'the spare did not forward within 10 s')
                await asyncio.sleep(0.5)
            return _ping(self.nets['uxa'], RSTP_HOSTS['B'])

        self.assertGreaterEqual(asyncio.run(scenario()), 1)
        server = subprocess.Popen(
            ['ip', 'netns', 'exec', self.far['B'].host_namespace, 'python3', '-I', '-c', _TCP_SERVER, str(TCP_PORT)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.addCleanup(_stop, server)
        self.assertIsNotNone(server.stdout)
        self.assertEqual(server.stdout.readline().strip(), 'listening')  # type: ignore[union-attr]
        reply = self.nets['uxa'].get(ROUTER).cmd(
            f'python3 -I -c {shlex.quote(_TCP_CLIENT)} {RSTP_HOSTS["B"]} {TCP_PORT} {TCP_BYTES}')
        self.assertEqual(reply.split()[-1:], [str(TCP_BYTES)])

    def test_a_broadcast_from_a_far_end_reaches_the_lab_member(self) -> None:
        log = tempfile.TemporaryFile(mode='w+')
        self.addCleanup(log.close)
        capture = self.nets['uxa'].get(ROUTER).popen(
            ['tcpdump', '-l', '-n', '-e', '-i', INTERFACE, 'ether proto 0x88b7'],
            stdout=log, stderr=subprocess.STDOUT, text=True,
        )
        self.addCleanup(_stop, capture)
        _wait_listening_in_log(log)

        async def scenario() -> None:
            await self.hub()

        asyncio.run(scenario())
        for letter, server in self.far.items():
            _run('ip', 'netns', 'exec', server.host_namespace, 'python3', '-I', '-c', _SEND_FRAME,
                 server.host_device, _BROADCAST_FRAME)

        wait_until(lambda: sum('88b7' in line for line in _tail(log).splitlines()) >= len(self.far))
        capture.terminate()
        capture.wait(timeout=10)
        heard = _tail(log)
        self.assertEqual(sum('88b7' in line for line in heard.splitlines()), 2, heard)

    def test_a_lab_member_sees_no_frame_to_the_spanning_tree_address(self) -> None:
        capture = self.nets['uxa'].get(ROUTER).popen(
            ['tcpdump', '-l', '-n', '-e', '-i', INTERFACE, 'ether dst 01:80:c2:00:00:00'],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.addCleanup(_stop, capture)
        _wait_listening(capture)

        async def scenario() -> None:
            await self.hub()
            self.addCleanup(self.open_the_ring)
            try:
                self.close_the_ring()
                await asyncio.sleep(RING_SETTLE)
            finally:
                self.open_the_ring()

        asyncio.run(scenario())

        capture.terminate()
        heard = capture.communicate(timeout=10)[0]
        self.assertNotIn('01:80:c2:00:00:00', heard)


class HubFilterLabTests(UplinkLabCase):
    """On a hub, DHCP and RA reach an equipment Uplink only when its flag passes them, from whichever port they entered.

    One Cross-connect holds a Lab, an Uplink to FAR_NS and an Uplink to FAR_NS2.
    The Lab and the Uplinks join through the Cross-connect service, as the web
    tier does it, so the filter is rebuilt by the path a flag change takes.
    """

    family = 'v4'
    #: The second far end's IPv6 address on its VXLAN device, in the Labs' segment.
    FAR_V6_2 = 'fd77::10'

    def setUp(self) -> None:
        super().setUp()
        TwoUplinksLabTests._build_second_far_end(cast(Any, self))
        # The control messages are sent from the second far end, so its VXLAN device needs IPv6.
        _far2('sysctl', '-q', '-w', f'net.ipv6.conf.{FAR_VXLAN2}.disable_ipv6=0')
        _far2('ip', 'addr', 'add', f'{self.FAR_V6_2}/64', 'dev', FAR_VXLAN2, 'nodad')
        self.nets: Dict[str, mnIPLab] = {'uxa': self.start(_external_lab('uxa', 1))}
        labs = _RunningLabs(self.nets)
        self.service = CrossConnectService(labs=cast(Any, labs), run=labs.run, group_names=lambda: [])
        address = patch.object(settings, 'uplink_address', '198.51.100.7')
        address.start()
        self.addCleanup(address.stop)
        asyncio.run(join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE))

    def add_uplinks(self, first: str, second: str, pass_first: bool = False, pass_second: bool = False) -> None:
        """Give the Cross-connect an Uplink to each far end, of the kinds given, with each equipment Uplink's flag."""
        for kind, far, vni, passed in ((first, self.underlay['far'], VNI, pass_first),
                                       (second, UNDERLAY2['far'], VNI2, pass_second)):
            flags = {'pass_dhcp_ra': passed} if kind == 'equipment' else {}
            asyncio.run(self.service.add_uplink(CROSS_CONNECT, kind, far, vni, PORT, None, **flags))
        _wait_for_ping(self.nets['uxa'], FAR_HOST)
        _wait_for_ping(self.nets['uxa'], FAR_HOST2)

    @staticmethod
    def watch_far(namespace: str, device: str, kind: str) -> subprocess.Popen:
        """Start a capture of one control message on a far end's VXLAN device, and wait until it listens."""
        proc = subprocess.Popen(
            ['ip', 'netns', 'exec', namespace, 'tcpdump', '-l', '-n', '-i', device, '-c', '1', _CONTROL_FILTERS[kind]],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        _wait_listening(proc)
        return proc

    def send_from_far2(self, kind: str) -> None:
        """Send one control message from the second far end's VXLAN device."""
        _far2('python3', '-I', '-c', _SEND_CONTROL, kind, FAR_HOST2, self.FAR_V6_2, FAR_VXLAN2)

    def send_from_lab(self, kind: str) -> None:
        """Send one control message from the Lab's Router."""
        self.nets['uxa'].get(ROUTER).cmd(
            f'python3 -I -c {shlex.quote(_SEND_CONTROL)} {kind} 10.77.0.1 fd77::1 {INTERFACE}'
        )

    def from_far2(self, kind: str, seconds: float = 6) -> Tuple[str, str]:
        """Send a message from the second far end, and return what the Lab and the first far end each captured."""
        at_lab = EquipmentFilterLabTests.start_capture(self.nets['uxa'].get(ROUTER), _CONTROL_FILTERS[kind])
        at_far = self.watch_far(FAR_NS, FAR_VXLAN, kind)
        self.send_from_far2(kind)
        return _finish_capture(at_lab, seconds), _finish_capture(at_far, seconds)

    def test_with_the_flag_off_a_server_uplinks_messages_reach_the_lab_and_not_the_equipment(self) -> None:
        self.add_uplinks('equipment', 'server')

        for kind in ('dhcpv4', 'dhcpv6', 'ra'):
            with self.subTest(kind=kind):
                at_lab, at_far = self.from_far2(kind)

                self.assertIn('1 packet captured', at_lab)
                self.assertNotIn('1 packet captured', at_far)

    def test_with_the_flag_on_the_same_messages_reach_the_equipment_too(self) -> None:
        self.add_uplinks('equipment', 'server')
        asyncio.run(self.service.set_pass_dhcp_ra(CROSS_CONNECT, VNI, True))

        for kind in ('dhcpv4', 'dhcpv6', 'ra'):
            with self.subTest(kind=kind):
                at_lab, at_far = self.from_far2(kind)

                self.assertIn('1 packet captured', at_lab)
                self.assertIn('1 packet captured', at_far)

    def test_the_flag_turned_on_after_the_uplink_was_made_lifts_the_filter_and_off_again_restores_it(self) -> None:
        self.add_uplinks('equipment', 'server')

        asyncio.run(self.service.set_pass_dhcp_ra(CROSS_CONNECT, VNI, True))
        self.assertIn('1 packet captured', self.from_far2('dhcpv4')[1])
        asyncio.run(self.service.set_pass_dhcp_ra(CROSS_CONNECT, VNI, False))

        self.assertNotIn('1 packet captured', self.from_far2('dhcpv4')[1])

    def test_with_two_equipment_uplinks_each_flag_is_honoured_separately(self) -> None:
        self.add_uplinks('equipment', 'equipment', pass_first=False, pass_second=True)

        for kind in ('dhcpv4', 'dhcpv6', 'ra'):
            with self.subTest(kind=kind):
                at_far2 = self.watch_far(FAR_NS2, FAR_VXLAN2, kind)
                at_far = self.watch_far(FAR_NS, FAR_VXLAN, kind)
                self.send_from_lab(kind)

                self.assertIn('1 packet captured', _finish_capture(at_far2, 6))
                self.assertNotIn('1 packet captured', _finish_capture(at_far, 6))


class MixedMtuHubLabTests(UplinkLabCase):
    """One Cross-connect with an IPv6-underlay Uplink and an IPv4-underlay one: members take the smaller MTU, 1430.

    The first far end is over IPv6 (1430), the second over IPv4 (1450). A frame
    sized for 1430 crosses to both far ends, one byte more is refused at the
    member, and removing the IPv6 Uplink lets the members rise to 1450.
    """

    family = 'v6'

    def setUp(self) -> None:
        super().setUp()
        TwoUplinksLabTests._build_second_far_end(cast(Any, self))
        self.nets: Dict[str, mnIPLab] = {'uxa': self.start(_external_lab('uxa', 1))}
        labs = _RunningLabs(self.nets)
        self.service = CrossConnectService(labs=cast(Any, labs), run=labs.run, group_names=lambda: [])
        address = patch.object(settings, 'uplink_address', '198.51.100.7')
        address.start()
        self.addCleanup(address.stop)
        asyncio.run(join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE))
        asyncio.run(self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None))
        asyncio.run(self.service.add_uplink(CROSS_CONNECT, 'server', UNDERLAY2['far'], VNI2, PORT, None))
        _wait_for_ping(self.nets['uxa'], FAR_HOST)
        _wait_for_ping(self.nets['uxa'], FAR_HOST2)

    def test_members_take_1430_and_a_1402_ping_crosses_to_both_far_ends_while_1403_is_refused(self) -> None:
        net = self.nets['uxa']

        self.assertEqual(_mtu(net), 1430)
        self.assertGreaterEqual(_ping(net, FAR_HOST, size=1402, df=True), 1)
        self.assertGreaterEqual(_ping(net, FAR_HOST2, size=1402, df=True), 1)
        self.assertEqual(_ping(net, FAR_HOST, size=1403, df=True), 0)
        self.assertEqual(_ping(net, FAR_HOST2, size=1403, df=True), 0)

    def test_removing_the_ipv6_uplink_raises_the_members_to_1450_and_a_1422_ping_crosses(self) -> None:
        asyncio.run(self.service.remove_uplink(CROSS_CONNECT, VNI))

        net = self.nets['uxa']
        self.assertEqual(_mtu(net), 1450)
        self.assertGreaterEqual(_ping(net, FAR_HOST2, size=1422, df=True), 1)


def _links() -> str:
    """The device names the host shows, one per line."""
    return _run('ip', '-o', 'link').stdout


def _uplink_table_present(family: str) -> bool:
    """Whether the Uplink's nftables table is on the host in a family, asked for by name: nft lists it, or fails when it is absent."""
    return _run('nft', 'list', 'table', family, UPLINK_TABLE, check=False).returncode == 0


#: A keepalive as this server sends it: a VXLAN datagram from port 4789 to port 4789 holding a 60-byte frame (UDP length 76).
_KEEPALIVE_MATCH = f'udp and src port {PORT} and dst port {PORT} and udp[4:2] = 76'
#: An equipment keepalive: a one-byte datagram from port 4789 to port 4789 (UDP length 9), with no frame in it.
_KEEPALIVE_DATAGRAM_MATCH = f'udp and src port {PORT} and dst port {PORT} and udp[4:2] = 9'


class FarEndStateLabTests(UplinkLabCase):
    """A server Uplink reads up while the far server's keepalives arrive and DOWN once they stop; a disabled Uplink keeps its device down and sends no keepalive.

    The keepalive interval is shortened to one second, so the three-interval
    window the service keeps is three seconds. The service runs on one event
    loop for the whole scenario, so its keepalive task lives as long as the test.
    """

    family = 'v4'

    def setUp(self) -> None:
        super().setUp()
        labs = _RunningLabs({'uxa': self.start(_external_lab('uxa', 1)),
                             'uxb': self.start(_external_lab('uxb', 2))})
        # Sampled a few times a second, so a state read after a short wait reflects what crossed.
        self.service = CrossConnectService(
            labs=cast(Any, labs), run=labs.run, group_names=lambda: [], keepalive_interval=1.0, sample_interval=0.2,
        )
        address = patch.object(settings, 'uplink_address', self.underlay['local'])
        address.start()
        self.addCleanup(address.stop)

    def far_keepalive(self) -> None:
        """Send one keepalive frame from the far server, through its VXLAN device."""
        _far('python3', '-I', '-c', _SEND_FRAME, FAR_VXLAN, _KEEPALIVE_FRAME)

    async def far_end_state(self) -> Dict[str, Any]:
        """Read the Uplink as the listing shows it, and return it."""
        listing = await self.service.list_cross_connects()
        (entry,) = [c for c in listing['cross_connects'] if c['name'] == CROSS_CONNECT]
        return entry['uplinks'][0]

    async def keepalives_until_up(self, timeout: float = 30.0) -> None:
        """Send a keepalive from the far server every half second until the Uplink reads up, or the time is up."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.far_keepalive()
            await asyncio.sleep(0.5)
            if (await self.far_end_state())['far_end_state'] == 'up':
                return

    async def wait_for_far_end_state(self, state: str, timeout: float = 30.0) -> None:
        """Wait until the Uplink reads ``state``, or the time is up, reading the listing as it goes."""
        end = time.monotonic() + timeout
        while (await self.far_end_state())['far_end_state'] != state and time.monotonic() < end:
            await asyncio.sleep(0.5)

    def test_a_server_uplink_is_up_while_keepalives_arrive_and_down_once_they_stop(self) -> None:
        async def scenario() -> List[str]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None)
            states = [(await self.far_end_state())['far_end_state']]
            await self.keepalives_until_up()
            states.append((await self.far_end_state())['far_end_state'])
            await self.wait_for_far_end_state('down')
            states.append((await self.far_end_state())['far_end_state'])
            await self.keepalives_until_up()
            states.append((await self.far_end_state())['far_end_state'])
            await self.service.shutdown()
            return states

        self.assertEqual(asyncio.run(scenario()), ['down', 'up', 'down', 'up'])

    def test_two_uplinks_to_one_far_end_and_port_read_their_own_state_when_one_far_side_is_silent(self) -> None:
        _far('ip', 'link', 'add', 'vx9', 'type', 'vxlan', 'id', str(VNI + 1), 'local', self.underlay['far'],
             'remote', self.underlay['local'], 'dstport', str(PORT), 'nolearning')
        _far('ip', 'link', 'set', 'vx9', 'up')

        async def scenario() -> List[str]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await join_cross_connect(self.service, 'itup2', 'uxb', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None)
            await self.service.add_uplink('itup2', 'server', self.underlay['far'], VNI + 1, PORT, None)
            async def states() -> Dict[str, str]:
                listing = await self.service.list_cross_connects()
                return {c['name']: c['uplinks'][0]['far_end_state'] for c in listing['cross_connects']}

            end = time.monotonic() + 30
            while True:
                _far('python3', '-I', '-c', _SEND_FRAME, FAR_VXLAN, _KEEPALIVE_FRAME)
                _far('python3', '-I', '-c', _SEND_FRAME, 'vx9', _KEEPALIVE_FRAME)
                await asyncio.sleep(0.5)
                both = await states()
                if set(both.values()) == {'up'} or time.monotonic() > end:
                    break
            end = time.monotonic() + 30
            while True:  # only the first far side goes on sending: the other is silenced
                _far('python3', '-I', '-c', _SEND_FRAME, FAR_VXLAN, _KEEPALIVE_FRAME)
                await asyncio.sleep(0.5)
                after = await states()
                if after['itup2'] == 'down' or time.monotonic() > end:
                    break
            await self.service.shutdown()
            return [both[CROSS_CONNECT], both['itup2'], after[CROSS_CONNECT], after['itup2']]

        self.assertEqual(asyncio.run(scenario()), ['up', 'up', 'up', 'down'])

    def test_a_disabled_uplink_keeps_its_device_down_and_its_keepalive_stops(self) -> None:
        async def scenario() -> Tuple[str, str]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None)
            await self.service.set_uplink_enabled(CROSS_CONNECT, VNI, False)
            device = _run('ip', '-o', 'link', 'show', 'dev', naming.uplink_device(Vni(VNI))).stdout
            # With the keepalive interval at one second, a running keepalive would be captured in this window.
            proc, window = _capture(
                ['tcpdump', '-l', '-n', '-i', FAR_VETH, '-c', '1', _KEEPALIVE_MATCH], seconds=3,
            )
            captured = _finish_capture(proc, window)
            await self.service.shutdown()
            return device, captured

        device, captured = asyncio.run(scenario())

        # ``ip`` ran with check on, so the device is still there; its flags carry no UP while it is disabled.
        flags = re.search(r'<([^>]*)>', device)
        self.assertIsNotNone(flags, device)
        self.assertNotIn('UP', (flags.group(1) if flags else '').split(','))
        self.assertNotIn('1 packet captured', captured)

    def test_an_equipment_uplink_sends_a_one_byte_datagram_to_the_far_end_and_no_frame_to_its_device(self) -> None:
        local, far = self.underlay['local'], self.underlay['far']

        async def scenario() -> Tuple[str, str]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'equipment', far, VNI, PORT, None)
            # The keepalive interval is one second. The far underlay must see the datagram; the device's
            # VXLAN side, where a keepalive frame would arrive, must see no frame.
            datagram, datagram_window = _capture(
                ['tcpdump', '-l', '-n', '-i', FAR_VETH, '-c', '1', _KEEPALIVE_DATAGRAM_MATCH], seconds=4,
            )
            # Three seconds of capture cover three keepalive intervals, so a frame sent on any of them is caught.
            device, device_window = _capture(
                ['tcpdump', '-l', '-n', '-i', FAR_VXLAN, '-c', '1', 'ether proto 0x88b5'], seconds=3,
            )
            await asyncio.sleep(3)
            await self.service.shutdown()
            return _finish_capture(datagram, datagram_window), _finish_capture(device, device_window)

        seen, device = asyncio.run(scenario())

        self.assertIn(f'{local}.{PORT} > {far}.{PORT}', seen)
        self.assertIn('1 packet captured', seen)
        self.assertNotIn('1 packet captured', device, 'an equipment Uplink must put no keepalive frame on the device')


class DuplicateAcrossUplinkCase(UplinkLabCase):
    """Two Labs, uxa on 10.77.0.1 and fd77::1 and uxb on 10.77.0.2 and fd77::2, with the service over them and this server's Uplink address set."""

    def setUp(self) -> None:
        super().setUp()
        labs = _RunningLabs({'uxa': self.start(_external_lab('uxa', 1)),
                             'uxb': self.start(_external_lab('uxb', 2))})
        # Sampled a few times a second, so an answer that crossed is listed after a short wait.
        self.service = CrossConnectService(
            labs=cast(Any, labs), run=labs.run, group_names=lambda: [], sample_interval=0.2,
        )
        address = patch.object(settings, 'uplink_address', self.underlay['local'])
        address.start()
        self.addCleanup(address.stop)

    async def duplicates_reported(self, timeout: float = 30.0) -> None:
        """Wait until the listing shows a duplicate, or the time is up, reading it as it goes."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            listing = await self.service.list_cross_connects()
            (entry,) = [c for c in listing['cross_connects'] if c['name'] == CROSS_CONNECT]
            if entry['duplicates']:
                return
            await asyncio.sleep(0.5)

    async def listed_duplicates(self) -> List[Dict[str, Any]]:
        """Return the Cross-connect's duplicates as the listing shows them, after the service is shut down."""
        listing = await self.service.list_cross_connects()
        await self.service.shutdown()
        (entry,) = [c for c in listing['cross_connects'] if c['name'] == CROSS_CONNECT]
        return entry['duplicates']


class DuplicateAcrossUplinkLabTests(DuplicateAcrossUplinkCase):
    """A far end that sends ARP for a connected Lab's address is reported as a duplicate naming this server's Group and the far end."""

    family = 'v4'

    def test_a_far_end_that_holds_a_connected_labs_address_and_sends_nothing_is_reported_within_one_keepalive_interval(
            self) -> None:
        async def scenario() -> List[Dict[str, Any]]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None)
            # The far end takes uxa's address after the Uplink is up and sends nothing, so only this
            # server's probes, sent on each keepalive tick, can show it.
            _far('ip', 'addr', 'add', '10.77.0.1/24', 'dev', FAR_VXLAN)
            await self.duplicates_reported(KEEPALIVE_INTERVAL + 30)
            return await self.listed_duplicates()

        self.assertEqual(asyncio.run(scenario()), [{
            'kind': 'address', 'value': '10.77.0.1', 'members': ['uxa'],
            'source': 'far_end', 'far_end': self.underlay['far'], 'vni': VNI,
        }])

    def test_a_far_end_that_sends_arp_for_a_connected_labs_address_is_reported_as_a_duplicate(self) -> None:
        async def scenario() -> List[Dict[str, Any]]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None)
            # The far end takes uxa's address 10.77.0.1 and pings across the segment from it: its ARP request
            # carries that address as the sender, and crosses the Uplink to the counting flow.
            _far('ip', 'addr', 'add', '10.77.0.1/24', 'dev', FAR_VXLAN)
            _far('ping', '-c', '1', '-W', '1', '-I', '10.77.0.1', '10.77.0.2', check=False)
            await self.duplicates_reported()
            listing = await self.service.list_cross_connects()
            await self.service.shutdown()
            (entry,) = [c for c in listing['cross_connects'] if c['name'] == CROSS_CONNECT]
            return entry['duplicates']

        self.assertEqual(asyncio.run(scenario()), [{
            'kind': 'address', 'value': '10.77.0.1', 'members': ['uxa'],
            'source': 'far_end', 'far_end': self.underlay['far'], 'vni': VNI,
        }])

    def test_a_far_end_holding_a_disabled_members_address_is_not_reported(self) -> None:
        async def scenario() -> List[Dict[str, Any]]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None)
            await self.service.set_member_enabled('uxa', ROUTER, INTERFACE, False)
            # The far end holds uxa's address and answers this server's probes, but uxa is cut off.
            _far('ip', 'addr', 'add', '10.77.0.1/24', 'dev', FAR_VXLAN)
            await asyncio.sleep(KEEPALIVE_INTERVAL + 2)  # a negative window: past one keepalive interval, nothing is reported
            return await self.listed_duplicates()

        self.assertEqual(asyncio.run(scenario()), [])


class DuplicateAcrossUplinkV6LabTests(DuplicateAcrossUplinkCase):
    """A far end that holds a connected Lab's IPv6 address and sends no Neighbour message is reported within one keepalive interval."""

    family = 'v6'

    def test_a_far_end_that_holds_a_connected_labs_ipv6_address_and_sends_nothing_is_reported_within_one_keepalive_interval(
            self) -> None:
        async def scenario() -> List[Dict[str, Any]]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None)
            # The far end's VXLAN device takes IPv6 for this test only. The address is added with nodad, so
            # the far end sends no Duplicate Address Detection of its own, and it sends nothing else.
            _far('sysctl', '-q', '-w', f'net.ipv6.conf.{FAR_VXLAN}.disable_ipv6=0')
            _far('ip', '-6', 'addr', 'add', 'fd77::1/64', 'dev', FAR_VXLAN, 'nodad')
            await self.duplicates_reported(KEEPALIVE_INTERVAL + 30)
            return await self.listed_duplicates()

        self.assertEqual(asyncio.run(scenario()), [{
            'kind': 'address', 'value': 'fd77::1', 'members': ['uxa'],
            'source': 'far_end', 'far_end': self.underlay['far'], 'vni': VNI,
        }])

    def test_a_far_end_that_only_probes_for_a_connected_labs_ipv6_address_is_not_reported(self) -> None:
        async def scenario() -> List[Dict[str, Any]]:
            await join_cross_connect(self.service, CROSS_CONNECT, 'uxa', ROUTER, INTERFACE)
            await self.service.add_uplink(CROSS_CONNECT, 'server', self.underlay['far'], VNI, PORT, None)
            # Taking the address with Duplicate Address Detection sends a Neighbour Solicitation from ::
            # for fd77::1, as a far server's probe does. uxa answers, so the far end never holds it.
            _far('sysctl', '-q', '-w', f'net.ipv6.conf.{FAR_VXLAN}.disable_ipv6=0')
            _far('ip', '-6', 'addr', 'add', 'fd77::1/64', 'dev', FAR_VXLAN)
            await asyncio.sleep(3)
            return await self.listed_duplicates()

        self.assertEqual(asyncio.run(scenario()), [])


if __name__ == '__main__':
    unittest.main()
