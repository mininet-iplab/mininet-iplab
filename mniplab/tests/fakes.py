"""Test doubles for exercising command-issuing code without privileges.

Most of mnIPLab's node behaviour ends in a shell command — ``ip -6 addr add``,
``tc qdisc change``, ``iptables -D``.  Running those for real needs root, so the
fakes here stand in for a Mininet node's :meth:`cmd` and record what would have
been executed.  A test can then assert on the commands themselves, and force any
of them to fail, which is what makes failure handling testable in the
unprivileged suite.
"""

from __future__ import annotations

import asyncio
import os
import select
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import weakref
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, cast
from unittest.mock import MagicMock, patch

from mniplab.cli import mnIPLabCLI
from mniplab.crossconnect.values import FarEnd
from mniplab.errors import LinkError
from mniplab.lab_path import LabPathResolverMixin
from mniplab.switch import SubinterfaceMixin
from mniplab.webserver import auth


def wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    """Poll ``condition`` until it holds, or fail after ``timeout`` seconds.

    Args:
        condition: The probe to poll.
        timeout: Seconds to wait before failing.

    Raises:
        AssertionError: If the condition does not hold in time.
    """
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.05)


#: Seconds a joined Lab's port waits before it forwards: RSTP's auto-edge delay.
AUTO_EDGE_WAIT = 4


class CommandRecorder:
    """Records commands issued to a node and optionally fails them.

    Stands in for :meth:`mininet.node.Node.cmd`.  Mininet reports command
    failures as text on stdout rather than by raising, so a forced failure here
    returns error text the same way a real failed command would.

    Attributes:
        commands: Every command issued, in order.
    """

    def __init__(self) -> None:
        """Initialize an empty recorder."""
        self.commands: List[str] = []
        self._failures: List[Tuple[str, str]] = []
        self._responses: List[Tuple[str, str]] = []

    def fail_on(self, match: str, response: str = 'RTNETLINK answers: Operation not permitted') -> None:
        """Make any command containing ``match`` return error text.

        Args:
            match: Substring identifying the command(s) to fail.
            response: Error text to return, mimicking a real failure.
        """
        self._failures.append((match, response))

    def respond_to(self, match: str, response: str) -> None:
        """Make any command containing ``match`` return ``response``.

        Args:
            match: Substring identifying the command(s) to answer.
            response: Text to return.
        """
        self._responses.append((match, response))

    def issued(self, match: str) -> List[str]:
        """Return every recorded command containing ``match``.

        Args:
            match: Substring to search for.

        Returns:
            Matching commands, in the order they were issued.
        """
        return [cmd for cmd in self.commands if match in cmd]

    def issued_any(self, match: str) -> bool:
        """Return True if any recorded command contains ``match``.

        Args:
            match: Substring to search for.

        Returns:
            True if at least one command matched.
        """
        return bool(self.issued(match))

    def __call__(self, *args: Any, **kwargs: Any) -> str:
        """Record a command and return its configured response.

        Args:
            *args: Command parts, joined with spaces as Mininet does.
            **kwargs: Ignored; accepted for signature compatibility.

        Returns:
            Configured response text, or an empty string by default.
        """
        del kwargs
        command = ' '.join(str(arg) for arg in args)
        self.commands.append(command)

        for match, response in self._failures:
            if match in command:
                return response

        for match, response in self._responses:
            if match in command:
                return response

        return ''


class FakeIp:
    """Stands in for ``ip`` in the root namespace: devices and what they are enslaved to.

    A device enslaved to an Open vSwitch bridge is one :class:`FakeOvsVsctl`
    adds a port for; it shows ``master ovs-system``, as the kernel does.

    Attributes:
        devices: Every device by name, with its master's name or None.
        up: The devices that are administratively up.
        mtus: Each device's MTU that was set; 1500 when none was.
        vxlans: Each VXLAN device's ``ip link add`` arguments after its name.
        addresses: Each address assigned to a device, as ``(device, cidr)``.
        commands: Each command issued, joined with spaces, in order.
        deleted: The devices deleted, in order.
        failures: The commands set to fail, each as ``(words, answer, times left)``; see :meth:`fail_next`.
    """

    def __init__(self) -> None:
        self.failures: List[Tuple[Tuple[str, ...], Any, Optional[int]]] = []
        self.devices: Dict[str, Optional[str]] = {}
        self.up: Set[str] = set()
        self.mtus: Dict[str, int] = {}
        self.vxlans: Dict[str, List[str]] = {}
        self.addresses: List[Tuple[str, str]] = []
        self.commands: List[str] = []
        self.deleted: List[str] = []

    def add_host_end(self, name: str) -> None:
        """Add a device with no master, as a veth's root-namespace end is."""
        self.devices[name] = None

    def fail_next(self, *words: str, stderr: str = 'failed', returncode: int = 1,
                  error: Optional[BaseException] = None, times: Optional[int] = 1) -> None:
        """Make the next command that matches fail, whichever host tool it runs.

        A command matches when its first word is ``words[0]`` and every other
        word is among its arguments, in order. The command is not run: it
        returns the failure, or, with ``error``, raises it from ``subprocess.run``
        as a tool that is missing or that timed out does.

        Args:
            *words: The tool, then arguments the command must carry: ``'ovs-ofctl', 'packet-out'``.
            stderr: What the failed command prints.
            returncode: The failed command's return code.
            error: An exception to raise instead of returning a result.
            times: How many matching commands fail; None for every one.
        """
        answer = error if error is not None else _result(returncode, stderr=stderr)
        self.failures.append((words, answer, times))

    def take_failure(self, argv: Sequence[str]) -> Any:
        """Return the failure set for a command, or None when it is to run.

        Args:
            argv: The command and its arguments.

        Returns:
            The result or the exception to raise, or None.
        """
        for index, (words, answer, times) in enumerate(self.failures):
            if argv[:1] != list(words[:1]):
                continue
            rest = iter(argv[1:])
            if not all(word in rest for word in words[1:]):
                continue
            if times is not None:
                if times <= 1:
                    del self.failures[index]
                else:
                    self.failures[index] = (words, answer, times - 1)
            return answer
        return None

    def add_address(self, device: str, cidr: str) -> None:
        """Assign an address to a device, as the host's own configuration holds it.

        Args:
            device: The device's name.
            cidr: The address with its prefix length, such as ``192.0.2.1/24``.
        """
        self.addresses.append((device, cidr))

    def __call__(self, *args: str) -> subprocess.CompletedProcess:
        """Answer one ``ip`` command the way the kernel would."""
        self.commands.append(' '.join(args))
        if args[:3] == ('-o', 'link', 'show'):
            return self._show(args[3:])
        if args == ('-o', 'link'):
            return self._show(())
        if args[:3] == ('-o', 'addr', 'show'):
            return self._addresses()
        if args[:2] == ('link', 'add'):
            return self._add(args[2], args[3:])
        if args[:2] == ('link', 'set'):
            return self._set(args[2], args[3:])
        if args[:2] == ('link', 'del'):
            return self._delete(args[2])
        return _result(1, stderr=f'unsupported: {args}')

    def _add(self, name: str, args: Sequence[str]) -> subprocess.CompletedProcess:
        if name in self.devices:
            return _result(2, stderr='RTNETLINK answers: File exists')
        if args[:2] != ('type', 'vxlan'):
            return _result(1, stderr=f'unsupported: link add {name} {" ".join(args)}')
        self.devices[name] = None
        self.vxlans[name] = list(args[2:])
        return _result(0)

    def _addresses(self) -> subprocess.CompletedProcess:
        lines = ''.join(
            f"2: {device}    {'inet6' if ':' in cidr else 'inet'} {cidr} scope global {device}\n"
            for device, cidr in self.addresses
        )
        return _result(0, stdout=lines)

    def _show(self, args: Sequence[str]) -> subprocess.CompletedProcess:
        if args[:1] == ('dev',):
            name = args[1]
            if name not in self.devices:
                return _result(1, stderr=f'Device "{name}" does not exist.')
            return _result(0, stdout=self._line(name))
        if not args:
            return _result(0, stdout=''.join(self._line(name) for name in self.devices))
        return _result(1, stderr=f'unsupported: {args}')

    def _set(self, name: str, args: Sequence[str]) -> subprocess.CompletedProcess:
        if name not in self.devices:
            return _result(1, stderr=f'Cannot find device "{name}"')
        verb = args[0]
        if verb == 'up':
            self.up.add(name)
        elif verb == 'down':
            self.up.discard(name)
        elif verb == 'mtu':
            self.mtus[name] = int(args[1])
        return _result(0)

    def _delete(self, name: str) -> subprocess.CompletedProcess:
        if name not in self.devices:
            return _result(1, stderr=f'Cannot find device "{name}"')
        del self.devices[name]
        self.deleted.append(name)
        return _result(0)

    def _line(self, name: str) -> str:
        master = self.devices[name]
        suffix = f' master {master}' if master else ''
        mtu = self.mtus.get(name, 1500)
        return f'{len(self.devices)}: {name}: <BROADCAST,MULTICAST> mtu {mtu} qdisc noqueue{suffix} state DOWN\n'


def _result(code: int, stdout: str = '', stderr: str = '') -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=['ip'], returncode=code, stdout=stdout, stderr=stderr)


def _ovs_result(code: int, stdout: str = '', stderr: str = '') -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=['ovs-vsctl'], returncode=code, stdout=stdout, stderr=stderr)


def _segments(args: Sequence[str]) -> List[List[str]]:
    """Split an ``ovs-vsctl`` command line at each ``--`` into the commands chained on it."""
    segments: List[List[str]] = [[]]
    for arg in args:
        if arg == '--':
            segments.append([])
        else:
            segments[-1].append(arg)
    return segments


class FakeOvsVsctl:
    """Stands in for ``ovs-vsctl``: Open vSwitch bridges, and the ports on them.

    A port is a root-namespace device the kernel enslaves to ``ovs-system``, so
    it shares the devices of the :class:`FakeIp` it is given. A bridge's own
    interface is a device too, and ``del-br`` takes it and the ports away.
    Commands chained with ``--`` run in order and stop at the first failure.

    Attributes:
        kernel: The root namespace's fake ``ip``, whose devices the ports and bridges are.
        installed: False makes every call fail as a missing ``ovs-vsctl`` does.
        bridges: The names of the bridges that exist.
        ports: The bridge each port is on, by the port's name.
        ofports: Each port's OpenFlow port number, by its name; None while unassigned.
        flows: Each bridge's flows, as the ``ovs-ofctl add-flow`` specs given, in order.
        packet_outs: Each ``ovs-ofctl packet-out`` given, as ``(bridge, packet-out spec)``, in order.
        commands: Each command issued, joined with spaces, without its timeout, in order.
        options: The columns ``set`` gave each record, by table and record name, as
            ``(table, name) -> {column: value}``.
        rstp_status: The ``(role, state)`` a port reports in its ``rstp_status``, by port name;
            a port not listed reports none, as a port not running RSTP does.
        bridge_rstp: The ``(bridge ID, root ID)`` a bridge reports in its ``rstp_status``, by
            bridge name; a bridge not listed reports none.
    """

    def __init__(self, kernel: FakeIp) -> None:
        self.kernel = kernel
        self.options: Dict[Tuple[str, str], Dict[str, str]] = {}
        self.rstp_status: Dict[str, Tuple[str, str]] = {}
        self.bridge_rstp: Dict[str, Tuple[str, str]] = {}
        self.installed = True
        self.bridges: Set[str] = set()
        self.ports: Dict[str, str] = {}
        self.ofports: Dict[str, Optional[int]] = {}
        self.flows: Dict[str, List[str]] = {}
        self.packet_outs: List[Tuple[str, str]] = []
        self.packets: Dict[str, int] = {}
        self.commands: List[str] = []
        self._next_ofport = 1

    def members(self, bridge: str) -> List[str]:
        """Return the ports on a bridge, in the order they were added.

        Args:
            bridge: The bridge's name.

        Returns:
            The ports' names.
        """
        return [port for port, owner in self.ports.items() if owner == bridge]

    def __call__(self, *args: str) -> subprocess.CompletedProcess:
        """Answer one ``ovs-vsctl`` command line the way the daemon would.

        Args:
            *args: The arguments after ``ovs-vsctl``, a leading ``--timeout=N`` included.

        Returns:
            The result of the last command run.

        Raises:
            FileNotFoundError: If the fake is not installed.
        """
        if not self.installed:
            raise FileNotFoundError('ovs-vsctl')
        if args and args[0].startswith('--timeout='):
            args = args[1:]
        self.commands.append(' '.join(args))
        result = _ovs_result(0)
        for segment in _segments(args):
            flags = {word for word in segment if word.startswith('--')}
            words = [word for word in segment if not word.startswith('--')]
            if not words:
                continue
            result = self._command(flags, words)
            if result.returncode != 0:
                break
        return result

    def _command(self, flags: Set[str], words: List[str]) -> subprocess.CompletedProcess:
        command, params = words[0], words[1:]
        if command == 'add-br' and len(params) == 1:
            return self._add_br(params[0], may_exist='--may-exist' in flags)
        if command == 'set-fail-mode' and len(params) == 2:
            if params[0] not in self.bridges:
                return _ovs_result(1, stderr=f'no bridge named {params[0]}')
            return _ovs_result(0)
        if command == 'add-port' and len(params) == 2:
            return self._add_port(params[0], params[1], may_exist='--may-exist' in flags)
        if command == 'del-port' and len(params) == 2:
            return self._del_port(params[0], params[1])
        if command == 'set' and len(params) >= 3:
            record = self.options.setdefault((params[0], params[1]), {})
            for assignment in params[2:]:
                column, _, value = assignment.partition('=')
                record[column] = value
            return _ovs_result(0)
        if command == 'remove' and len(params) == 4:
            self.options.get((params[0], params[1]), {}).pop(f'{params[2]}:{params[3]}', None)
            return _ovs_result(0)
        if command == 'get' and len(params) == 4 and params[0] == 'Port' \
                and params[2:] == ['rstp_status:rstp_port_role', 'rstp_status:rstp_port_state']:
            if params[1] not in self.rstp_status:
                return _ovs_result(1, stderr=f'no key "rstp_port_role" in Port record "{params[1]}"')
            role, state = self.rstp_status[params[1]]
            return _ovs_result(0, stdout=f'"{role}"\n"{state}"\n')
        if command == 'get' and len(params) == 4 and params[0] == 'Bridge' \
                and params[2:] == ['rstp_status:rstp_bridge_id', 'rstp_status:rstp_root_id']:
            if params[1] not in self.bridge_rstp:
                return _ovs_result(1, stderr=f'no key "rstp_bridge_id" in Bridge record "{params[1]}"')
            bridge_id, root_id = self.bridge_rstp[params[1]]
            return _ovs_result(0, stdout=f'"{bridge_id}"\n"{root_id}"\n')
        if command == 'port-to-br' and len(params) == 1:
            owner = self.ports.get(params[0])
            if owner is None:
                return _ovs_result(1, stderr=f'no port named {params[0]}')
            return _ovs_result(0, stdout=f'{owner}\n')
        if command == 'list-br' and not params:
            return _ovs_result(0, stdout=''.join(f'{name}\n' for name in sorted(self.bridges)))
        if command == 'list-ports' and len(params) == 1:
            if params[0] not in self.bridges:
                return _ovs_result(1, stderr=f'no bridge named {params[0]}')
            return _ovs_result(0, stdout=''.join(f'{port}\n' for port in self.members(params[0])))
        if command == 'br-exists' and len(params) == 1:
            return _ovs_result(0 if params[0] in self.bridges else 2)
        if command == 'del-br' and len(params) == 1:
            return self._del_br(params[0], if_exists='--if-exists' in flags)
        if command == 'get' and len(params) == 3 and params[0] == 'Interface' and params[2] == 'ofport':
            if params[1] not in self.ofports:
                return _ovs_result(1, stderr=f'no row "{params[1]}" in table Interface')
            ofport = self.ofports[params[1]]
            return _ovs_result(0, stdout='[]\n' if ofport is None else f'{ofport}\n')
        return _ovs_result(1, stderr=f'unsupported: {" ".join(words)}')

    def ofctl(self, *args: str) -> subprocess.CompletedProcess:
        """Answer one ``ovs-ofctl`` command the way the bridge would, for the flows it is asked to add or delete.

        Only ``add-flow``, ``del-flows`` and ``dump-flows`` with a cookie match, and ``packet-out``, are understood.
        A cookie match ``cookie=0x<hex>/-1`` deletes the flows carrying that cookie.

        Args:
            *args: The arguments after ``ovs-ofctl``.

        Returns:
            The command's result.

        Raises:
            FileNotFoundError: If the fake is not installed.
        """
        if not self.installed:
            raise FileNotFoundError('ovs-ofctl')
        if len(args) == 3 and args[0] == 'add-flow':
            bridge, spec = args[1], args[2]
            if bridge not in self.bridges:
                return _ovs_result(1, stderr=f'{bridge}: bridge not found')
            self.flows.setdefault(bridge, []).append(spec)
            return _ovs_result(0)
        if len(args) == 3 and args[0] == 'del-flows' and args[2].startswith('cookie=') and args[2].endswith('/-1'):
            bridge = args[1]
            if bridge not in self.bridges:
                return _ovs_result(1, stderr=f'{bridge}: bridge not found')
            cookie = int(args[2][len('cookie='):-len('/-1')], 16)
            kept = [spec for spec in self.flows.get(bridge, [])
                    if not spec.startswith('cookie=') or int(spec.split(',', 1)[0][len('cookie='):], 16) != cookie]
            for spec in set(self.flows.get(bridge, [])) - set(kept):
                self.packets.pop(spec, None)
            self.flows[bridge] = kept
            return _ovs_result(0)
        if len(args) == 3 and args[0] == 'packet-out':
            bridge, spec = args[1], args[2]
            if bridge not in self.bridges:
                return _ovs_result(1, stderr=f'{bridge}: bridge not found')
            self.packet_outs.append((bridge, spec))
            return _ovs_result(0)
        if len(args) == 3 and args[0] == 'dump-flows' and args[2].startswith('cookie=') and args[2].endswith('/-1'):
            bridge = args[1]
            if bridge not in self.bridges:
                return _ovs_result(1, stderr=f'{bridge}: bridge not found')
            cookie = int(args[2][len('cookie='):-len('/-1')], 16)
            lines = ['NXST_FLOW reply (xid=0x4):']
            for spec in self.flows.get(bridge, []):
                if not spec.startswith('cookie=') or int(spec.split(',', 1)[0][len('cookie='):], 16) != cookie:
                    continue
                body = spec.split(',', 1)[1].replace(',actions=', ' actions=')
                lines.append(f' cookie=0x{cookie:x}, duration=1.000s, table=0, '
                             f'n_packets={self.packets.get(spec, 0)}, n_bytes=0, {body}')
            return _ovs_result(0, stdout=''.join(f'{line}\n' for line in lines))
        return _ovs_result(1, stderr=f'unsupported: ovs-ofctl {" ".join(args)}')

    def packets_on(self, bridge: str, address: str, packets: int) -> None:
        """Set how many packets each of a bridge's flows that matches one address has matched.

        A flow matches an address when its spec carries that address as its
        last match field, as the Cross-connect's counting flows do.

        Args:
            bridge: The bridge's name.
            address: The address, in the form the flows were given it.
            packets: The packet count each such flow reports.
        """
        for spec in self.flows.get(bridge, []):
            if f'={address},actions=' in spec:
                self.packets[spec] = packets

    def _add_br(self, bridge: str, may_exist: bool) -> subprocess.CompletedProcess:
        if bridge in self.bridges:
            if may_exist:
                return _ovs_result(0)
            return _ovs_result(1, stderr=f'bridge {bridge} already exists')
        if bridge in self.kernel.devices:
            return _ovs_result(1, stderr=f'{bridge} already exists as a device')
        self.bridges.add(bridge)
        self.kernel.devices[bridge] = None
        return _ovs_result(0)

    def _add_port(self, bridge: str, port: str, may_exist: bool) -> subprocess.CompletedProcess:
        if bridge not in self.bridges:
            return _ovs_result(1, stderr=f'no bridge named {bridge}')
        if port in self.ports:
            if may_exist and self.ports[port] == bridge:
                return _ovs_result(0)
            return _ovs_result(1, stderr=f'port {port} already exists')
        if port not in self.kernel.devices:
            return _ovs_result(1, stderr=f'could not open network device {port} (No such device)')
        self.ports[port] = bridge
        self.ofports[port] = self._next_ofport
        self._next_ofport += 1
        self.kernel.devices[port] = 'ovs-system'
        return _ovs_result(0)

    def _del_port(self, bridge: str, port: str) -> subprocess.CompletedProcess:
        if self.ports.get(port) != bridge:
            return _ovs_result(1, stderr=f'no port named {port}')
        del self.ports[port]
        self.ofports.pop(port, None)
        if port in self.kernel.devices:
            self.kernel.devices[port] = None
        return _ovs_result(0)

    def _del_br(self, bridge: str, if_exists: bool) -> subprocess.CompletedProcess:
        if bridge not in self.bridges:
            if if_exists:
                return _ovs_result(0)
            return _ovs_result(1, stderr=f'no bridge named {bridge}')
        for port in self.members(bridge):
            self._del_port(bridge, port)
        self.bridges.discard(bridge)
        self.flows.pop(bridge, None)
        self.kernel.devices.pop(bridge, None)
        return _ovs_result(0)


class FakeFirewall:
    """Stands in for ``nft``, ``iptables`` and ``ip6tables``: nftables tables, and the rules on each INPUT chain.

    ``nft -f -`` loads a table from its script, appending to a table of that
    name already on the host as nft does, so a second load duplicates its
    rules. ``nft delete table`` removes a table by name, and ``nft list
    chains`` prints a header for every table. The iptables tools add, delete
    and list INPUT rules by their arguments, as ``-S`` prints them. They also
    make, fill, flush and delete user chains, as ``-N``, ``-A``, ``-F``, ``-X``
    and ``-S CHAIN`` do; a chain that an INPUT rule jumps to cannot be deleted.
    ``-L CHAIN -v -n -x`` lists a user chain with each rule's packet count, as
    the kernel keeps it: a rule made fresh starts at zero. :meth:`receive`
    delivers a datagram to a user chain the way the sender filter judges it.

    Attributes:
        tables: Each nftables table's script, by its family and name.
        rules: Each iptables tool's INPUT rules, in order, as argument lists
            after the chain name.
        chains: Each iptables tool's user chains, by name, each a list of its
            rules in order, as argument lists after the chain name, each rule
            carrying the packets it has matched.
        commands: Each command issued, joined with spaces, in order.
        crash_on: A command's text that makes it crash, as nft does on some
            hosts: any command whose text contains it fails with a signal's
            return code and no output. None crashes nothing.
    """

    def __init__(self) -> None:
        self.tables: Dict[Tuple[str, str], str] = {}
        self.rules: Dict[str, List[List[str]]] = {'iptables': [], 'ip6tables': []}
        self.chains: Dict[str, Dict[str, List[_ChainRule]]] = {'iptables': {}, 'ip6tables': {}}
        self.commands: List[str] = []
        self.crash_on: Optional[str] = None

    def __call__(self, argv: Sequence[str], stdin: Optional[str] = None) -> subprocess.CompletedProcess:
        """Answer one firewall command the way the tool would.

        Args:
            argv: The command and its arguments.
            stdin: The text given on standard input, if any.

        Returns:
            The command's result.
        """
        self.commands.append(' '.join(argv))
        if self.crash_on is not None and self.crash_on in ' '.join(argv):
            return _result(-11)
        if argv[0] == 'nft':
            return self._nft(list(argv[1:]), stdin)
        return self._iptables(argv[0], list(argv[1:]))

    def _nft(self, args: List[str], stdin: Optional[str]) -> subprocess.CompletedProcess:
        if args == ['list', 'chains']:
            listing = ''.join(f'table {family} {name} {{\n}}\n' for family, name in sorted(self.tables))
            return _result(0, stdout=listing)
        if args[:2] == ['delete', 'table'] and len(args) == 4:
            key = (args[2], args[3])
            if key not in self.tables:
                return _result(1, stderr='Error: No such file or directory')
            del self.tables[key]
            return _result(0)
        if args == ['-f', '-'] and stdin is not None:
            header = stdin.splitlines()[0].split()
            key = (header[1], header[2])
            self.tables[key] = self.tables[key] + stdin if key in self.tables else stdin
            return _result(0)
        return _result(1, stderr=f'unsupported: nft {" ".join(args)}')

    def _iptables(self, command: str, args: List[str]) -> subprocess.CompletedProcess:
        rules = self.rules[command]
        if args == ['-S', 'INPUT']:
            return _result(0, stdout=''.join(f'-A INPUT {shlex.join(rule)}\n' for rule in rules))
        if args[:2] == ['-I', 'INPUT']:
            rules.insert(0, args[2:])
            return _result(0)
        if args[:2] == ['-D', 'INPUT']:
            if args[2:] not in rules:
                return _result(1, stderr='iptables: Bad rule (does a matching rule exist in that chain?).')
            rules.remove(args[2:])
            return _result(0)
        return self._user_chain(command, args)

    def _user_chain(self, command: str, args: List[str]) -> subprocess.CompletedProcess:
        """Answer one command on a user chain, the way iptables does: make, list, fill, flush or delete it.

        Args:
            command: ``iptables`` or ``ip6tables``.
            args: The command's arguments.

        Returns:
            The command's result.
        """
        chains = self.chains[command]
        if args[:1] == ['-N'] and len(args) == 2:
            if args[1] in chains:
                return _result(1, stderr=f'{command}: Chain already exists.')
            chains[args[1]] = []
            return _result(0)
        if args[:1] == ['-S'] and len(args) == 2:
            if args[1] not in chains:
                return _result(1, stderr=f'{command}: No chain/target/match by that name.')
            body = ''.join(f'-A {args[1]} {shlex.join(rule)}\n' for rule in chains[args[1]])
            return _result(0, stdout=f'-N {args[1]}\n{body}')
        if args[:1] == ['-L'] and len(args) == 5 and args[2:] == ['-v', '-n', '-x'] and args[1] in chains:
            return _result(0, stdout=_listing(args[1], chains[args[1]]))
        if args[:1] == ['-A'] and len(args) >= 2 and args[1] in chains:
            chains[args[1]].append(_ChainRule(args[2:]))
            return _result(0)
        if args[:1] == ['-F'] and len(args) == 2 and args[1] in chains:
            chains[args[1]].clear()
            return _result(0)
        if args[:1] == ['-X'] and len(args) == 2 and args[1] in chains:
            name = args[1]
            if any(rule[-2:] == ['-j', name] for rule in self.rules[command]):
                return _result(1, stderr=f'{command}: Too many links.')
            if chains[name]:
                return _result(1, stderr=f'{command}: Directory not empty.')
            del chains[name]
            return _result(0)
        return _result(1, stderr=f'unsupported: {command} {" ".join(args)}')

    def receive(self, chain: str, far_end: str, port: int) -> bool:
        """Deliver one UDP datagram to a port from a far end, as the chain judges it, and count it on the rule that takes it.

        The datagram meets the chain's rules in order and is counted on the
        first one whose source and port it matches. An ACCEPT rule for the far
        end passes it; a DROP for the port, or no matching rule, refuses it.

        Args:
            chain: The user chain that holds the sender filter.
            far_end: The sending address; its family picks the firewall tool.
            port: The UDP port the datagram is sent to.

        Returns:
            True when the datagram is accepted, False when it is dropped or no rule takes it.
        """
        command = 'ip6tables' if ':' in far_end else 'iptables'
        for rule in self.chains[command].get(chain, []):
            options = dict(zip(rule[0::2], rule[1::2]))
            if options.get('--dport') != str(port):
                continue
            if options.get('-s', far_end) != far_end:
                continue
            rule.packets += 1
            return options.get('-j') == 'ACCEPT'
        return False


def _listing(chain: str, rules: List['_ChainRule']) -> str:
    """Print a user chain as ``iptables -L CHAIN -v -n -x`` does, with each rule's packet count and its comment.

    Args:
        chain: The chain's name.
        rules: The chain's rules, in order.

    Returns:
        The listing's text.
    """
    lines = [f'Chain {chain} (1 references)',
             '    pkts      bytes target     prot opt in     out     source               destination']
    for rule in rules:
        options = dict(zip(rule[0::2], rule[1::2]))
        comment = f" /* {options['--comment']} */" if '--comment' in options else ''
        lines.append(
            f"{rule.packets:>8} {0:>10} {options.get('-j', ''):<10} udp  --  any    any    "
            f"{options.get('-s', '0.0.0.0/0'):<20} 0.0.0.0/0            udp dpt:{options.get('--dport', '')}"
            f"{comment}"
        )
    return '\n'.join(lines) + '\n'


class _ChainRule(list):
    """A rule of a user chain: its arguments after the chain's name, and the packets it has matched so far."""

    def __init__(self, arguments: Sequence[str]) -> None:
        super().__init__(arguments)
        self.packets = 0


class FakeEthtool:
    """Stands in for ``ethtool``: records each change attempted on a device, and whether the device was up at the time.

    A device the fake ``ip`` does not hold is refused, as the kernel refuses it.

    Attributes:
        attempts: Each command's words after ``ethtool``, with whether its device was up when it ran, in order.
        refuse: True to refuse every command, as a device whose features cannot be changed does.
    """

    def __init__(self) -> None:
        self.attempts: List[Tuple[Tuple[str, ...], bool]] = []
        self.refuse = False

    def run(self, args: Sequence[str], kernel: FakeIp) -> subprocess.CompletedProcess:
        """Answer one ``ethtool`` command the way the kernel would.

        Args:
            args: The command's words after ``ethtool``.
            kernel: The fake ``ip``, which holds the devices and which of them are up.

        Returns:
            The command's result.
        """
        device = args[1] if len(args) > 1 else ''
        self.attempts.append((tuple(args), device in kernel.up))
        if device not in kernel.devices:
            return subprocess.CompletedProcess(
                args=['ethtool', *args], returncode=1, stdout='',
                stderr='Cannot get device settings: No such device',
            )
        if self.refuse:
            return subprocess.CompletedProcess(
                args=['ethtool', *args], returncode=1, stdout='',
                stderr='Could not change any device features',
            )
        return subprocess.CompletedProcess(args=['ethtool', *args], returncode=0, stdout='', stderr='')


def fake_root_namespace(
    test: unittest.TestCase, firewall: Optional[FakeFirewall] = None,
    ethtool: Optional[FakeEthtool] = None,
) -> Tuple[FakeIp, FakeOvsVsctl]:
    """Fake the Host machine's root namespace for one test, and register the undo.

    ``ip`` and ``ovs-vsctl`` calls made through ``subprocess.run`` are answered
    by the fakes, which share one device table, and the Open vSwitch probe
    passes. ``kernel.fail_next`` makes the next matching command, of any tool,
    fail. ``nft``, ``iptables`` and ``ip6tables`` are answered by a
    :class:`FakeFirewall`, so no test changes the real firewall, and ``ethtool``
    by a :class:`FakeEthtool`, so no test changes a real device's features. Any
    other command runs for real.

    Args:
        test: The test case; its cleanups undo the patches.
        firewall: The firewall fake to answer with; a new one when None.
        ethtool: The ethtool fake to answer with; a new one when None.

    Returns:
        The fake ``ip`` and the fake ``ovs-vsctl``.
    """
    kernel = FakeIp()
    ovs = FakeOvsVsctl(kernel)
    tools = firewall if firewall is not None else FakeFirewall()
    offload = ethtool if ethtool is not None else FakeEthtool()
    real_run = subprocess.run

    def run(argv: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess:
        failure = kernel.take_failure(list(argv))
        if isinstance(failure, BaseException):
            raise failure
        if failure is not None:
            return failure
        if argv and argv[0] == 'ip':
            return kernel(*argv[1:])
        if argv and argv[0] == 'ovs-vsctl':
            return ovs(*argv[1:])
        if argv and argv[0] == 'ovs-ofctl':
            return ovs.ofctl(*argv[1:])
        if argv and argv[0] == 'tc':
            ovs.commands.append(' '.join(argv))
            return subprocess.CompletedProcess(list(argv), 0, '', '')
        if argv and argv[0] in ('nft', 'iptables', 'ip6tables'):
            return tools(argv, kwargs.get('input'))
        if argv and argv[0] == 'ethtool':
            return offload.run(argv[1:], kernel)
        return real_run(argv, **kwargs)

    for patcher in (
        patch.object(subprocess, 'run', side_effect=run),
        patch('mniplab.kernel.ensure_ovs_available'),
    ):
        patcher.start()
        test.addCleanup(patcher.stop)
    return kernel, ovs


class FakeNode(SubinterfaceMixin):
    """A stand-in for a Mininet node backed by a CommandRecorder.

    Carries what the code that reads a Node reads: a name, a ``cmd`` method,
    an interface registry, and the attributes mnIPLab adds — attached
    Services and Relays, the display type, and the hidden flag.  One fake
    serves address and traffic-control code, the provisioners, and
    ``TopologyBuilder`` alike, so a test describes a Node once, in the
    domain's words, rather than in whichever attributes one reader happens
    to touch.

    Attributes:
        name: Node name used in error messages.
        recorder: The CommandRecorder capturing issued commands.
        services: The Services attached to this Node.
        relays: The Relays this Node forwards for.
        display_type: How the Web UI draws the Node.
        hidden: True for infrastructure Nodes kept out of listings.
        net: The Lab the Node belongs to, set when a FakeLab takes it.
    """

    # Declared, not assigned: a test that needs these attaches them itself.
    pid: int
    nat: List[Any]

    def __init__(
        self,
        name: str = 'n1',
        recorder: Optional[CommandRecorder] = None,
        *,
        intfs: Optional[List['FakeIntf']] = None,
        services: Optional[List[Any]] = None,
        relays: Optional[List[Any]] = None,
        display_type: str = 'host',
        hidden: bool = False,
    ) -> None:
        """Initialize a fake node.

        Args:
            name: Node name.
            recorder: Recorder to use; a fresh one is created when omitted.
            intfs: Interfaces to register, in port order.
            services: Services attached to the Node.
            relays: Relays the Node forwards for.
            display_type: How the Web UI draws the Node.
            hidden: True to keep the Node out of listings.
        """
        self.name = name
        self.recorder = recorder if recorder is not None else CommandRecorder()
        self.intfs: dict = {}
        self.params: dict = {}
        self.shell = True
        self.services: List[Any] = list(services or [])
        self.relays: List[Any] = list(relays or [])
        self.display_type = display_type
        self.hidden = hidden
        self.net: Any = None
        for intf in intfs or []:
            self.addIntf(intf)

    @classmethod
    def with_addresses(cls, name: str, *addresses: Any, **kwargs: Any) -> 'FakeNode':
        """Build a Node with one interface per address, named ``<name>-eth<n>``.

        Args:
            name: Node name.
            *addresses: One entry per interface: an IPv4 address string, or
                a ``(ipv4, ipv6)`` pair where either half may be None.
            **kwargs: Passed to the constructor (services, relays, ...).

        Returns:
            The Node, its interfaces registered in the order given.
        """
        intfs = []
        for port, address in enumerate(addresses):
            ip, ip6 = address if isinstance(address, tuple) else (address, None)
            intfs.append(FakeIntf(f'{name}-eth{port}', ip=ip, ip6=ip6))
        return cls(name, intfs=intfs, **kwargs)

    def cmd(self, *args: Any, **kwargs: Any) -> str:
        """Issue a command through the recorder.

        Args:
            *args: Command parts.
            **kwargs: Ignored.

        Returns:
            The recorder's response.
        """
        return self.recorder(*args, **kwargs)

    def addIntf(self, intf: Any, port: Optional[int] = None, moveIntfFn: Any = None) -> None:
        """Register an interface on this node, as Mininet's Node.addIntf does.

        Args:
            intf: The interface to register.
            port: Port number; the next free one when omitted.
            moveIntfFn: Ignored; accepted for signature compatibility.
        """
        del moveIntfFn
        if port is None:
            port = len(self.intfs)
        self.intfs[port] = intf
        intf.node = self

    def newPort(self) -> int:
        """Return the next free port number, as Mininet's Node.newPort does.

        Returns:
            One past the highest registered port, or 0 when there is none.
        """
        if not self.intfs:
            return 0
        return max(self.intfs) + 1

    def defaultIntf(self) -> Any:
        """Return the node's first interface, or None when it has none.

        Returns:
            The interface registered at the lowest port number, or None.
        """
        if not self.intfs:
            return None
        return self.intfs[min(self.intfs)]

    def intfList(self) -> List[Any]:
        """Return the node's interfaces in port order, as Mininet does.

        Returns:
            The registered interfaces, lowest port first.
        """
        return [self.intfs[port] for port in sorted(self.intfs)]

    def IP(self, intf: Any = None) -> Optional[str]:
        """Return an interface's IPv4 address, the default interface's by default.

        Args:
            intf: The interface to read; the default one when omitted.

        Returns:
            The address, or None when the node has no such interface.
        """
        target = intf if intf is not None else self.defaultIntf()
        return target.ip if target is not None else None

    def terminate(self, *args: Any, **kwargs: Any) -> None:
        """Terminate the node (compatible with Mininet Node.terminate)."""

    def stop(self, *args: Any, **kwargs: Any) -> None:
        """Stop the node (compatible with Mininet Node.stop)."""



class FakeIntf:
    """A stand-in for a Mininet interface carrying its declared addresses.

    Attributes:
        name: Interface name.
        node: The node this interface belongs to.
        ip: The IPv4 address, or None.
        ip6: The IPv6 address, or None.
        prefixLen: The IPv4 prefix length, as Mininet spells it.
        prefixLen6: The IPv6 prefix length, as Mininet spells it.
    """

    # Declared, not assigned: Mininet's Link sets it, and a test that wires an
    # interface by hand attaches it.
    link: Optional['FakeLink']

    def __init__(
        self,
        name: str = 'n1-eth0',
        node: Optional[FakeNode] = None,
        *,
        ip: Optional[str] = None,
        ip6: Optional[str] = None,
        prefix_len: str = '24',
        prefix_len6: str = '64',
    ) -> None:
        """Initialize a fake interface.

        Args:
            name: Interface name.
            node: Owning node; a fresh FakeNode is created when omitted.
            ip: IPv4 address, if the interface has one.
            ip6: IPv6 address, if the interface has one.
            prefix_len: IPv4 prefix length.
            prefix_len6: IPv6 prefix length.
        """
        self.name = name
        self.node = node if node is not None else FakeNode()
        self.params: dict = {}
        self.ip = ip
        self.ip6 = ip6
        self.prefixLen = prefix_len
        self.prefixLen6 = prefix_len6

    def IP(self) -> Optional[str]:
        """Return the IPv4 address, as Mininet's Intf.IP does.

        Returns:
            The address, or None.
        """
        return self.ip

    def IP6(self) -> Optional[str]:
        """Return the IPv6 address, as IPv6Intf.IP6 does.

        Returns:
            The address, or None.
        """
        return self.ip6


class FakeLink:
    """A stand-in for a Mininet link: two interfaces, each knowing its node.

    Attributes:
        intf1: One end of the link.
        intf2: The other end.
    """

    def __init__(self, intf1: FakeIntf, intf2: FakeIntf) -> None:
        """Initialize a link between two interfaces.

        Args:
            intf1: One end of the link.
            intf2: The other end.
        """
        self.intf1 = intf1
        self.intf2 = intf2


#: The key every FakeLab carries unless told otherwise, and the prefix the
#: web tests reach its routes under.
FAKE_LAB_KEY = "fake"
LAB_API = f"/api/labs/{FAKE_LAB_KEY}"


class FakeLab(LabPathResolverMixin):
    """A stand-in for a running Lab: its Nodes, switches, and links.

    Enough of mnIPLab for the readers that walk a Lab — the provisioners,
    the query services, and ``TopologyBuilder`` — without starting one.
    Its Lab directory sits under a runtime root of its own, made when the
    fake is and removed with it, so no test writes into the host's runtime
    root and no two fakes share a tree.

    Attributes:
        hosts: The Lab's host Nodes, routers included; each has this Lab
            as its ``net``, as a Node added through mnIPLab does.
        switches: The Lab's switches.
        links: The Lab's links.
        lab_key: The Lab key, ``FAKE_LAB_KEY`` unless given; the web tests
            address the fake Lab's routes under it.
    """

    def __init__(
        self,
        *hosts: Any,
        switches: Optional[List[Any]] = None,
        links: Optional[List[Any]] = None,
        lab_key: str = FAKE_LAB_KEY,
    ) -> None:
        """Initialize a Lab holding these Nodes.

        Args:
            *hosts: The host Nodes.
            switches: The switches, if any.
            links: The links, if any.
            lab_key: The Lab key.
        """
        self.lab_key = lab_key
        self.hosts: List[Any] = list(hosts)
        self.switches: List[Any] = list(switches or [])
        self.links: List[Any] = list(links or [])
        for host in self.hosts:
            host.net = self
        self._runtime_root = tempfile.mkdtemp(prefix='mniplab-fakelab-')
        weakref.finalize(self, shutil.rmtree, self._runtime_root, ignore_errors=True)

    @property
    def lab_dir(self) -> str:
        """Return this fake's Lab directory, under its own runtime root."""
        return os.path.join(self._runtime_root, 'labs', self.lab_key)

    def stop(self) -> None:
        """Stop the Lab: a fake one has nothing running, so nothing happens."""

    def get(self, name: str) -> Any:
        """Return the Node or switch with this name, as ``mnIPLab.get`` does.

        Args:
            name: The name to look up.

        Returns:
            The matching Node.

        Raises:
            KeyError: If nothing in the Lab has that name.
        """
        for node in self.hosts + self.switches:
            if node.name == name:
                return node
        raise KeyError(name)

    def values(self) -> List[Any]:
        """Return all nodes in the Lab."""
        return self.hosts + self.switches

    def get_link_condition(self, node1: str, node2: str) -> str:
        """Report every link as up; the fake records no Link Conditions.

        Args:
            node1: One end of the link.
            node2: The other end.

        Returns:
            ``'up'``.
        """
        del node1, node2
        return 'up'


class FakeUnixSocket:
    """A stand-in for one ``AF_UNIX`` stream socket handed out by a factory.

    Both control-channel adapters — Kea's JSON channel and Unbound's
    ``UBCT1`` protocol — take a ``socket_factory`` and then ``settimeout``,
    ``connect``, ``sendall``, ``recv`` until done, and ``close``. This fake
    records each of those and plays ``response`` back in ``chunk_size``
    pieces, so a test can exercise an adapter's read loop, its connection
    failures and its timeouts without a real socket or daemon.
    """

    def __init__(
        self,
        response: bytes = b"",
        connect_error: Optional[Exception] = None,
        chunk_size: int = 4,
        timeout_on_recv: bool = False,
    ) -> None:
        """Script the socket's behaviour.

        Args:
            response: What ``recv`` plays back, in order.
            connect_error: Raised from ``connect`` when set.
            chunk_size: How many bytes each ``recv`` returns.
            timeout_on_recv: Raise ``socket.timeout`` once ``response`` is
                exhausted instead of signalling end-of-stream.
        """
        self.response = response
        self.connect_error = connect_error
        self.chunk_size = chunk_size
        self.timeout_on_recv = timeout_on_recv
        self.sent: bytes = b""
        self.connected_to: Optional[str] = None
        self.timeout: Optional[float] = None
        self.closed = False
        self._offset = 0

    def settimeout(self, timeout: float) -> None:
        self.timeout = timeout

    def connect(self, path: str) -> None:
        if self.connect_error is not None:
            raise self.connect_error
        self.connected_to = path

    def sendall(self, payload: bytes) -> None:
        self.sent += payload

    def recv(self, _size: int) -> bytes:
        chunk = self.response[self._offset:self._offset + self.chunk_size]
        if not chunk and self.timeout_on_recv:
            raise socket.timeout("timed out")
        self._offset += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


class FakeClock:
    """A callable clock a test can move forward by hand.

    Stands in for :func:`time.time` wherever elapsed time is a behaviour under
    test.  Driving the clock explicitly keeps those tests deterministic and free
    of :func:`time.sleep`.

    Attributes:
        now: The current time, in seconds.
    """

    def __init__(self, now: float = 1000.0) -> None:
        """Initialize a fake clock.

        Args:
            now: The time the clock starts at, in seconds.
        """
        self.now = now

    def __call__(self) -> float:
        """Return the current time without advancing it.

        Returns:
            The clock's current time, in seconds.
        """
        return self.now

    def advance(self, seconds: float) -> float:
        """Move the clock forward.

        Args:
            seconds: How far to move the clock forward.

        Returns:
            The clock's new time, in seconds.
        """
        self.now += seconds
        return self.now


class FrozenSessionClockMixin:
    """Test-case mixin that puts Session bookkeeping on a :class:`FakeClock`.

    Installs the clock as ``auth.session_clock`` for the duration of one test,
    empties the Session store either side of it, and restores the real clock on
    cleanup.  Mix it into a ``TestCase`` whose subject is Session ageing.

    Attributes:
        clock: The fake clock driving ``created_at`` and ``last_seen``.
    """

    clock: FakeClock

    def setUp(self) -> None:
        """Freeze the Session clock and start from an empty Session store."""
        super().setUp()  # type: ignore[misc]
        auth.active_sessions.clear()
        self.clock = FakeClock(1000.0)
        original_clock = auth.session_clock
        auth.session_clock = self.clock
        self.addCleanup(setattr, auth, "session_clock", original_clock)  # type: ignore[attr-defined]
        self.addCleanup(auth.active_sessions.clear)  # type: ignore[attr-defined]

    @staticmethod
    def last_seen(session_id: str) -> float:
        """Return a Session's recorded last-seen time.

        Reads ``active_sessions`` directly because every public accessor
        refreshes ``last_seen`` as a side effect and so cannot observe it.

        Args:
            session_id: The Session to inspect.

        Returns:
            The Session's last-seen time, in seconds.
        """
        return auth.active_sessions[session_id]["last_seen"]


class FakeTerminalRegistry:
    """Records which Sessions were asked to give up their Terminals.

    Stands in for the Terminal registry wherever the subject is Session
    teardown rather than a real shell's.  Closing a Terminal for real needs
    a running Lab and a live child process, so a test that only cares *that* a
    destroyed Session releases its Terminals registers one of these as the
    Session layer's Terminal closer.

    Attributes:
        closed: Session tokens passed to close_session_terminals, in order.
        terminals: How many Terminals each Session token owns; a token that is
            absent owns none.
    """

    def __init__(self, terminals: Optional[dict] = None) -> None:
        """Initialize a fake registry.

        Args:
            terminals: How many Terminals each Session token owns.
        """
        self.closed: List[str] = []
        self.terminals: dict = dict(terminals or {})

    async def close_session_terminals(self, session_token: str) -> int:
        """Record the request and report how many Terminals it closed.

        Args:
            session_token: The Session whose Terminals are being closed.

        Returns:
            The number of Terminals the Session owned.
        """
        self.closed.append(session_token)
        return self.terminals.pop(session_token, 0)

    def terminal_count(self, session_token: str) -> int:
        """Report how many Terminals a Session holds, without closing them.

        Args:
            session_token: The Session to check.

        Returns:
            The Session's live Terminal count.
        """
        return self.terminals.get(session_token, 0)

    async def close_lab_terminals(self, key: str, reason: Optional[str] = None) -> None:
        """Ignore a request to close a Lab's Terminals: none are real here.

        Args:
            key: The Lab's key.
            reason: The close reason for the browsers, if any.
        """
        del key, reason

    def terminals_on(self, key: str) -> int:
        """Report that no Terminal is open on any Lab.

        Args:
            key: The Lab's key.
        """
        del key
        return 0


class RecordingWebSocket:
    """A stand-in for a Terminal's browser connection that records its close.

    Attributes:
        closes: Code and reason of each close, in order.
    """

    def __init__(self) -> None:
        """Initialize a connection that has not been closed."""
        self.closes: List[Tuple[int, str]] = []

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """Record that the connection was closed.

        Args:
            code: WebSocket close code.
            reason: Human-readable close reason.
        """
        self.closes.append((code, reason))


class SessionCapMixin:
    """Test-case mixin for setting the Session Cap during one test.

    ``session_per_user_cap`` defaults to 0 (off); every cap test overrides it
    explicitly to say which number it is exercising, and this mixin folds the
    patch-and-cleanup ritual shared by every class that does so.
    """

    def cap(self, sessions: int) -> None:
        """Set the Session Cap for the duration of one test.

        Args:
            sessions: The most Sessions one account may hold; 0 disables it.
        """
        from unittest.mock import patch

        patcher = patch.object(auth.settings, "session_per_user_cap", sessions)
        patcher.start()
        self.addCleanup(patcher.stop)  # type: ignore[attr-defined]

class FakeTerminalCloserMixin:
    """Test-case mixin that stands a fake registry in as auth's Terminal closer.

    Destroying a Session reaches the Terminal registry through an injected callback,
    so any test whose subject is Session teardown needs one registered.  Mix
    this in rather than repeating the registration; compose it alongside
    :class:`FrozenSessionClockMixin` when the test also drives Session ageing.

    Attributes:
        terminals: The fake registry recording which Sessions were asked to
            give up their Terminals.
    """

    terminals: FakeTerminalRegistry

    def setUp(self) -> None:
        """Register a fake Terminal closer for the duration of one test."""
        super().setUp()  # type: ignore[misc]
        self.terminals = FakeTerminalRegistry()
        self.install_terminal_closer()

    def install_terminal_closer(self) -> None:
        """Point auth's Terminal closer and counter at this test's fake registry.

        Call again after ``create_app()``: the composition root registers the
        real registry for both, which would otherwise displace the fake.
        """
        auth.set_terminal_closer(self.terminals.close_session_terminals)
        self.addCleanup(auth.set_terminal_closer, None)  # type: ignore[attr-defined]
        auth.set_terminal_counter(self.terminals.terminal_count)
        self.addCleanup(auth.set_terminal_counter, None)  # type: ignore[attr-defined]


def use_fresh_cross_connects(test: unittest.TestCase, **options: Any) -> None:
    """Give the registry a new Cross-connect service for one test, so no state from an earlier test is in it.

    The new service is built as the registry builds its own, and the registry's
    is put back when the test ends.

    Args:
        test: The test case; the registry's service is restored by its cleanup.
        **options: Constructor arguments of the service, such as ``clock`` or ``keepalive_interval``.
    """
    from mniplab.webserver import registry
    from mniplab.webserver.cross_connect import CrossConnectService

    fresh = CrossConnectService(
        registry.lab_service, registry._run,
        lambda: [g["name"] for g in registry.groups.list_groups()],
        publish=lambda key: registry.broadcast_topology_update(key),
        **options,
    )
    replacement = patch.object(registry, "cross_connects", fresh)
    replacement.start()
    test.addCleanup(replacement.stop)


def fresh_registry_locks() -> list[Any]:
    """Return patchers giving the registry's long-lived services new locks.

    An ``asyncio.Lock`` binds to the event loop that first waits on it. A real
    server has one loop for its whole life, but the tests share one registry
    across many, so a lock waited on in an earlier loop raises in a later one.

    Returns:
        Unstarted patchers; the caller starts and stops them.
    """
    from mniplab.webserver import registry

    return [
        patch.object(registry.lab_service, "lab_lock", asyncio.Lock()),
        patch.object(registry.terminal_service, "terminals_lock", asyncio.Lock()),
        patch.object(registry.capture_service, "_lock", asyncio.Lock()),
    ]


class FakeLabAliveMixin:
    """Test-case mixin keeping an empty fake Lab alive under ``FAKE_LAB_KEY``.

    Every Lab route is addressed by key and reaches the registry only for a
    Lab that is alive, so a route test that patches what the Lab answers
    still needs one on the table.  Mix in to the right of
    :class:`LoginClientMixin`.
    """

    def setUp(self) -> None:
        """Attach an empty fake Lab for one test."""
        super().setUp()  # type: ignore[misc]
        from mniplab.webserver import registry

        registry.lab_service.lab = FakeLab()
        self.addCleanup(setattr, registry.lab_service, "lab", None)  # type: ignore[attr-defined]


class ServicesReadyMixin:
    """Test-case mixin under which every launched Service reports itself ready.

    A Provisioner's ``start_*`` returns only once the server it launched
    answers on its control socket. Against a :class:`FakeNode` nothing is
    launched, so the probe would wait out :data:`SERVICE_READY_TIMEOUT` and
    fail the start. This mixin answers the probe for Kea, Knot and Unbound
    alike, so a test about *what* a Provisioner launches never waits on a
    server that was never going to come.
    """

    def setUp(self) -> None:
        """Make every control client's ``is_running`` answer True."""
        super().setUp()  # type: ignore[misc]
        from unittest.mock import patch
        from mniplab.dhcp.control_client import KeaControlClient
        from mniplab.dns.control_client import KnotControlClient
        from mniplab.resolver.control_client import UnboundControlClient

        for client_cls in (KeaControlClient, KnotControlClient, UnboundControlClient):
            patcher = patch.object(client_cls, "is_running", return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)  # type: ignore[attr-defined]


class KnotClientStubMixin:
    """Test-case mixin standing a scripted client in for a Node's Knot socket.

    ``DNSQueryService.get_client`` is the seam: it resolves the Node and its
    Service for real and hands back a client on the control socket.  This
    mixin keeps the lookup and replaces only the client, so a test proves
    what the query and record services say to Knot — and what they refuse
    before saying anything — without a socket on disk.

    Attributes:
        client: The stand-in every query and record method will open with
            ``with``; assert on its verbs.
    """

    client: Any

    def setUp(self) -> None:
        """Route every control-socket client through the stub for one test."""
        super().setUp()  # type: ignore[misc]
        from unittest.mock import MagicMock, patch
        from mniplab.dns.query import DNSQueryService

        self.client = MagicMock()
        self.client.__enter__.return_value = self.client
        stub = self.client

        def get_client(cls: Any, net: Any, node_name: str) -> Tuple[Any, Any, Any]:
            node, service = cls.find_service(net, node_name)
            return node, service, stub

        patcher = patch.object(DNSQueryService, "get_client", classmethod(get_client))
        patcher.start()
        self.addCleanup(patcher.stop)  # type: ignore[attr-defined]


class KeaClientStubMixin:
    """Test-case mixin standing scripted clients in for a Node's Kea sockets.

    ``DHCPQueryService.get_client`` is the seam: it resolves the Node and
    its Service for real, refuses a family the Service does not serve, and
    hands back a client on that family's control socket.  This mixin keeps
    all of that and replaces only the client, so a test proves what the
    lease and Pool services say to Kea — and what they refuse before saying
    anything — without a socket on disk.  A dual-stack Service talks to
    kea-dhcp4 and kea-dhcp6 separately, so there is one stand-in per family.

    Attributes:
        client: The stand-in for kea-dhcp4; assert on its verbs.
        client6: The stand-in for kea-dhcp6.
    """

    client: Any
    client6: Any

    def setUp(self) -> None:
        """Route every Kea control client through the stubs for one test."""
        super().setUp()  # type: ignore[misc]
        from unittest.mock import Mock, patch
        from mniplab.dhcp.query import DHCPQueryService

        self.client = Mock()
        self.client6 = Mock()
        stubs = {4: self.client, 6: self.client6}
        real_get_client = DHCPQueryService.get_client

        def get_client(
            cls: Any, net: Any, node_name: str, family: int = 4
        ) -> Tuple[Any, Any, Any]:
            del cls
            node, service, _ = real_get_client(net, node_name, family)
            return node, service, stubs[family]

        patcher = patch.object(DHCPQueryService, "get_client", classmethod(get_client))
        patcher.start()
        self.addCleanup(patcher.stop)  # type: ignore[attr-defined]


class KrillClientStubMixin:
    """Test-case mixin standing a scripted client in for an RPKI CA's Krill socket.

    ``RPKIQueryService.get_client`` is the seam: it resolves the Node and its
    RPKI CA Service for real and hands back a client on the Krill socket.
    This mixin keeps the lookup and replaces only the client, so a test proves
    what the query and object services say to Krill, and what they refuse
    before saying anything, without a socket on disk.

    Attributes:
        client: The stand-in every query and object method will use; assert on
            its verbs, and script its answers or refusals.
        krill: The same stand-in under a name a web test keeps, since
            :class:`LoginClientMixin` takes ``client`` for its HTTP client.
    """

    client: Any
    krill: Any

    def setUp(self) -> None:
        """Route every Krill client through the stub for one test."""
        super().setUp()  # type: ignore[misc]
        from unittest.mock import Mock, patch
        from mniplab.rpki.query import RPKIQueryService

        stub = Mock()
        self.client = stub
        self.krill = stub

        def get_client(cls: Any, net: Any, node_name: Optional[str] = None) -> Tuple[Any, Any, Any]:
            node, service = cls.find_ca(net, node_name)
            return node, service, stub

        patcher = patch.object(RPKIQueryService, "get_client", classmethod(get_client))
        patcher.start()
        self.addCleanup(patcher.stop)  # type: ignore[attr-defined]



class RoutinatorClientStubMixin:
    """Test-case mixin standing a scripted client in for a Validator's Routinator.

    ``RPKIQueryService.get_routinator`` is the seam: it resolves the Node and
    its Validator Service for real and hands back a client on the Node's HTTP
    endpoint. This mixin keeps the lookup and replaces only the client, so a
    test proves what the query service makes of Routinator's answers, and what
    it reports when Routinator does not answer, without a Node on the path.

    Attributes:
        client: The stand-in every query method will use; script its ``vrps``,
            ``aspas`` and ``status``, or make one raise ``RoutinatorError``.
        routinator: The same stand-in under a name a web test keeps, since
            :class:`LoginClientMixin` takes ``client`` for its HTTP client.
    """

    client: Any
    routinator: Any

    def setUp(self) -> None:
        """Route every Routinator client through the stub for one test."""
        super().setUp()  # type: ignore[misc]
        from unittest.mock import Mock, patch
        from mniplab.rpki.query import RPKIQueryService

        self.client = Mock()
        stub = self.client
        self.routinator = stub

        def get_routinator(cls: Any, net: Any, node_name: Optional[str] = None) -> Tuple[Any, Any, Any]:
            node, service = cls.find_validator(net, node_name)
            return node, service, stub

        patcher = patch.object(RPKIQueryService, "get_routinator", classmethod(get_routinator))
        patcher.start()
        self.addCleanup(patcher.stop)  # type: ignore[attr-defined]


class SpeakerClientStubMixin:
    """Test-case mixin standing a scripted client in for a Speaker's FIFO pair.

    ``SpeakerQueryService.get_client`` is the seam: it resolves the Node for
    real — refusing a Node that is not a Speaker — and hands back the
    Speaker's control client.  This mixin keeps the lookup and replaces only
    the client, so a test proves what the query service makes of ExaBGP's
    answers, and what it reports when the daemon does not answer, without
    a FIFO on disk.

    Attributes:
        pipe: The stand-in; :meth:`answer` scripts it, or set
            ``pipe.execute.side_effect`` to a callable that raises.
    """

    pipe: Any

    def setUp(self) -> None:
        """Route every Speaker control client through the stub for one test."""
        super().setUp()  # type: ignore[misc]
        from unittest.mock import Mock, patch
        from mniplab.exabgp.query import SpeakerQueryService

        self.pipe = Mock()
        stub = self.pipe

        def get_client(cls: Any, net: Any, node_name: str) -> Tuple[Any, Any]:
            return cls.find_speaker(net, node_name), stub

        patcher = patch.object(SpeakerQueryService, "get_client", classmethod(get_client))
        patcher.start()
        self.addCleanup(patcher.stop)  # type: ignore[attr-defined]

    def answer(self, answers: Dict[str, List[str]]) -> None:
        """Script the stub: each command answers with its lines.

        Args:
            answers: Command line → the lines ExaBGP would answer before
                ``done``.
        """
        self.pipe.execute.side_effect = lambda command: list(answers[command])

    def refuse(self, reason: str) -> None:
        """Script the stub to fail every command the way the real client does.

        Args:
            reason: The message, with ``{command}`` standing for the command
                that failed, as ``ExaBGPControlError`` names it.
        """
        from mniplab.errors import ExaBGPControlError

        def fail(command: str) -> None:
            raise ExaBGPControlError(reason.format(command=command), command=command)

        self.pipe.execute.side_effect = fail


class LoginClientMixin:
    """Test-case mixin giving a TestClient over the real app and known accounts.

    Builds the app, registers the accounts in ``ACCOUNTS`` through the real
    registry parser so tests sign in the way a Learner does, and clears the
    username-keyed login rate limiter, which is module-level and would
    otherwise carry attempts between tests.

    Compose it to the left of :class:`FakeTerminalCloserMixin`, which it
    requires: ``create_app`` registers the real Terminal registry as auth's
    closer, so the fake has to be put back afterwards.

    Attributes:
        client: A TestClient over a freshly built app.
    """

    ACCOUNTS: Tuple[Tuple[str, str, str], ...] = (
        ("learner1", "lab12345", "learner"),
        ("learner2", "lab54321", "learner"),
        ("instructor1", "lab12345", "instructor"),
    )

    client: Any

    def setUp(self) -> None:
        """Build the app, register the accounts, and reset the rate limiter."""
        super().setUp()  # type: ignore[misc]
        from fastapi.testclient import TestClient
        from mniplab.webserver import create_app

        self.client = TestClient(create_app())
        self.install_terminal_closer()  # type: ignore[attr-defined]

        original_users = auth.settings.users
        auth.settings.users = ",".join(
            f"{username}:{password}:{role}" for username, password, role in self.ACCOUNTS
        )
        self.addCleanup(  # type: ignore[attr-defined]
            setattr, auth.settings, "users", original_users
        )

        for username, _password, _role in self.ACCOUNTS:
            auth.login_limiter.reset(username)
            self.addCleanup(auth.login_limiter.reset, username)  # type: ignore[attr-defined]

    def log_in(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
        cookie: Optional[str] = None,
    ) -> Any:
        """Sign in over HTTP, optionally presenting a session cookie.

        Args:
            username: Account to sign in as; the first of ``ACCOUNTS`` by default.
            password: That account's password; the first of ``ACCOUNTS`` by default.
            cookie: A session cookie to present with the request, as a browser
                that already holds a Session would.

        Returns:
            The login response.
        """
        default_username, default_password, _role = self.ACCOUNTS[0]
        # The client keeps a cookie jar across requests; clear it so each login
        # presents exactly the cookie the test asked for, and nothing else.
        self.client.cookies.clear()
        if cookie is not None:
            self.client.cookies.set("session", cookie)
        return self.client.post(
            "/api/login",
            auth=(username or default_username, password or default_password),
        )

    def sign_in(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
        cookie: Optional[str] = None,
    ) -> str:
        """Sign in, assert the login succeeded, and return the Session's token.

        The same request as :meth:`log_in`, for the test whose subject is what
        the login did to other Sessions rather than the response itself.

        Args:
            username: Account to sign in as; the first of ``ACCOUNTS`` by default.
            password: That account's password; the first of ``ACCOUNTS`` by default.
            cookie: A session cookie to present with the request.

        Returns:
            The token of the Session the login issued.

        Raises:
            AssertionError: If the login was refused.
        """
        response = self.log_in(username=username, password=password, cookie=cookie)
        if response.status_code != 200:
            raise AssertionError(f"login failed: {response.status_code}")
        return response.cookies["session"]

    def open_session(self, role: str = "learner") -> str:
        """Sign in as the first account holding a role and keep its Session.

        The client's cookie jar keeps the Session the login issued, so every
        later request on ``self.client`` is made as that account.

        Args:
            role: The role to sign in with; the account is the first of
                ``ACCOUNTS`` that holds it.

        Returns:
            The Session token the login issued.

        Raises:
            AssertionError: If no account holds the role or the login was
                refused.
        """
        for username, password, account_role in self.ACCOUNTS:
            if account_role == role:
                break
        else:
            raise AssertionError(f"no {role} account in ACCOUNTS")
        response = self.log_in(username=username, password=password)
        if response.status_code != 200:
            raise AssertionError(
                f"login as {role} {username!r} failed: {response.status_code}"
            )
        return response.cookies["session"]

    def authenticates(self, token: str) -> bool:
        """Report whether a token still names a live Session.

        Args:
            token: The Session token to present.

        Returns:
            True if the token was accepted by an authenticated endpoint.
        """
        self.client.cookies.clear()
        self.client.cookies.set("session", token)
        return self.client.get("/api/me").status_code == 200


def cli_output(command: str, line: str = "", net: Optional[Any] = None) -> str:
    """Run one ``mininet-iplab>`` command and return what it printed.

    Builds a real ``mnIPLabCLI`` — Mininet's constructor starts the command
    loop unless handed a script, and an empty one returns at once — then runs
    ``do_<command>`` with everything the CLI writes through ``info`` and
    ``output`` collected into one string. Capture starts after construction,
    so the ``*** Starting CLI:`` banner is not part of the result. The CLI
    reads a null stdin because Mininet polls the descriptor, and pytest's
    captured ``sys.stdin`` has none.

    Args:
        command: The command name without its ``do_`` prefix.
        line: The argument line, as typed after the command.
        net: The Lab the CLI drives; an empty :class:`FakeLab` when omitted.

    Returns:
        Everything the command printed, in order.
    """
    written: List[str] = []
    with open(os.devnull, encoding="utf-8") as stdin:
        with patch("mniplab.cli.info"):
            cli = mnIPLabCLI(
                net if net is not None else FakeLab(), stdin=stdin, script=os.devnull
            )
        with patch("mniplab.cli.info", written.append), patch(
            "mniplab.cli.output", written.append
        ):
            getattr(cli, f"do_{command}")(line)
    return "".join(written)


class FakeCaptureProcess:
    """A stand-in for a Packet Capture's tshark: a pipe a test writes PDML into.

    Attributes:
        stdout: The read end, as the CaptureService reads a real tshark's.
        pid: A pid no process has, so nothing real is ever signalled.
    """

    def __init__(self) -> None:
        """Open the pipe standing in for tshark's stdout."""
        read_fd, self._write_fd = os.pipe()
        self.stdout = os.fdopen(read_fd, "rb", buffering=0)
        self.pid = -1
        self._writers: List[threading.Thread] = []

    def emit(self, data: bytes) -> None:
        """Write PDML as tshark would, without blocking the caller.

        Written from a thread: a pipe holds 64 KiB and the service reads on
        the test's own event loop, so a blocking write would wait on a read
        that cannot happen until the write returns.

        Args:
            data: The bytes tshark would have written.
        """
        fd = self._write_fd

        def write() -> None:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]

        writer = threading.Thread(target=write)
        writer.start()
        self._writers.append(writer)

    def exit(self) -> None:
        """End the stream, as tshark exiting does."""
        for writer in self._writers:
            writer.join()
        if self._write_fd >= 0:
            os.close(self._write_fd)
            self._write_fd = -1


class FakeCaptureSpawner:
    """Records the Captures it was asked to start and stop; starts nothing.

    Attributes:
        commands: Every CaptureCommand spawned, in order.
        processes: The fake process handed back for each.
        stopped: The processes stopped, in order.
        kept: For each spawn, the pcap paths it was told to leave alone.
        loop: The event loop the service spawned on, so a test driving a
            live server from another thread can stop Captures on it.
    """

    def __init__(self) -> None:
        """Initialize with nothing spawned."""
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.commands: List[Any] = []
        self.processes: List[FakeCaptureProcess] = []
        self.stopped: List[FakeCaptureProcess] = []
        self.kept: List[List[str]] = []

    def spawn(self, command: Any, keep: Any = ()) -> FakeCaptureProcess:
        """Record a command and hand back a fake process for it."""
        self.loop = asyncio.get_running_loop()
        self.commands.append(command)
        self.kept.append(list(keep))
        process = FakeCaptureProcess()
        self.processes.append(process)
        return process

    def stop(self, process: FakeCaptureProcess) -> None:
        """Record a stop and end the fake process's stream."""
        self.stopped.append(process)
        process.exit()


# Bytes in a paste far larger than a pty(7) holds for a program not reading.
LARGE_PASTE = 64 * 1024

# Seconds before the program in a Terminal starts reading its input.
PROGRAM_BUSY_FOR = 1.0


def drain_after(fd: int, delay: float, wanted: int, into: bytearray) -> threading.Thread:
    """Start a thread that reads ``wanted`` bytes from ``fd`` after ``delay``.

    It stands in for a full-screen program that is busy at first and then
    reads everything typed into it.

    Args:
        fd: The pty(7) slave the program reads.
        delay: Seconds to wait before the first read.
        wanted: Bytes to read before stopping.
        into: Buffer the bytes read are appended to.

    Returns:
        The started thread.
    """
    def drain() -> None:
        time.sleep(delay)
        while len(into) < wanted:
            ready, _, _ = select.select([fd], [], [], 5.0)
            if not ready:
                return
            into.extend(os.read(fd, 65536))

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    return thread


async def longest_stall(until: Callable[[], bool], limit: float) -> float:
    """Measure the longest gap between event-loop turns while ``until`` is false.

    Args:
        until: Returns True once the work being watched has finished.
        limit: Seconds to watch at most.

    Returns:
        The longest gap, in seconds, between two turns of the loop.
    """
    loop = asyncio.get_running_loop()
    start = last = loop.time()
    worst = 0.0
    while not until() and last - start < limit:
        await asyncio.sleep(0.01)
        now = loop.time()
        worst = max(worst, now - last)
        last = now
    return worst


async def join_cross_connect(
    service: Any, name: str, key: str, node: str, interface: str,
    confirm: bool = False, seen_duplicates: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Connect one External Interface to a Cross-connect, creating it if absent, as the page does.

    Args:
        service: The :class:`~mniplab.webserver.cross_connect.CrossConnectService`.
        name: The Cross-connect's name.
        key: The Lab the External Interface belongs to.
        node: The Node it is on.
        interface: Its name.
        confirm: Whether the Instructor confirmed the duplicates.
        seen_duplicates: The duplicates the page's preview showed.

    Returns:
        The Cross-connect, as :meth:`create` and :meth:`add` return it.
    """
    from mniplab.webserver.cross_connect import Member

    members = [Member(key, node, interface)]
    if name in service.members:
        return cast(Dict[str, Any], await service.add(name, members, confirm, seen_duplicates))
    return cast(Dict[str, Any], await service.create(name, members, confirm, seen_duplicates))


class FakeCrossConnectHost:
    """An in-memory stand-in for the Host machine's Cross-connect plumbing, recording what the service asked of it.

    Give it to :class:`~mniplab.webserver.cross_connect.CrossConnectService` as
    ``host``. Writes are recorded and reads answer from the knobs, so a service
    test needs no patch of the ``crossconnect`` package.

    Attributes:
        made: The Uplinks made, as ``(name, far end)``.
        others: The far end and port of the other Uplinks each Uplink was made alongside, in the order they were made.
        removed: The Cross-connects whose Uplink was taken down, in order.
        synced: The Uplinks each rebuild of the sender filter was given, in order.
        downs: Each ``(device, up)`` an Uplink device's link was set to, in order.
        hub_calls: Each ``(name, hub)`` the bridge's RSTP priority was set with, in order.
        rstp_roots: What each Cross-connect's bridge reads as its RSTP root, as
            ``(root priority, own bridge is root)``; a name not here reads None.
        root_ports: The Uplink devices RSTP reports as their bridge's root port.
        blocked: The Uplink devices RSTP is blocking.
        frames: Each Uplink device's received frames, by device name.
        keepalives: The keepalives each Cross-connect's flow has counted, by its name.
        keepalive_reads: The thread each read of a keepalive flow ran on, in order.
        keepalive_counters: The ``(name, vni)`` of each keepalive counting flow installed.
        address_counters: The ``(name, vni, addresses)`` of each counting flow installed.
        address_hits: Each Uplink's matched packets per address, by VNI.
        filters: Each DHCP and RA filter installed, as ``(name, ports, blocked)``.
        ports: Answers a Cross-connect's name with the member ports on its bridge.
        ring_flows: The ``(name, devices)`` of each ring probe flow set installed.
        ring_returns: What each Cross-connect's returned probes read as: a count,
            None, or a list read in turn with its last item kept; a name not here reads 0.
        sent: The Cross-connect of each keepalive frame sent.
        datagrams: Each equipment keepalive datagram sent, as ``(far end, port)``.
        probes: Each address probe sent, as ``(name, addresses)``.
        ring_probes: Each ring probe sent, as ``(name, device)``.
        mac: The probe MAC the host picks.
    """

    def __init__(self) -> None:
        self.made: List[Tuple[str, str]] = []
        self.others: List[List[FarEnd]] = []
        self.removed: List[str] = []
        self.synced: List[List[FarEnd]] = []
        self.downs: List[Tuple[str, bool]] = []
        self.hub_calls: List[Tuple[str, bool]] = []
        self.rstp_roots: Dict[str, Tuple[int, bool]] = {}
        self.root_ports: Set[str] = set()
        self.blocked: Set[str] = set()
        self.frames: Dict[str, int] = {}
        self.keepalives: Dict[str, int] = {}
        self.keepalive_reads: List[threading.Thread] = []
        self.keepalive_counters: List[Tuple[str, int]] = []
        self.address_counters: List[Tuple[str, int, List[str]]] = []
        self.address_hits: Dict[int, Dict[str, int]] = {}
        self.filters: List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = []
        self.ports: Callable[[str], List[str]] = lambda name: []
        self.ring_flows: List[Tuple[str, List[str]]] = []
        self.ring_returns: Dict[str, Any] = {}
        self.sent: List[str] = []
        self.datagrams: List[Tuple[str, int]] = []
        self.probes: List[Tuple[str, List[str]]] = []
        self.ring_probes: List[Tuple[str, str]] = []
        self.mac: bytes = bytes.fromhex("024d4c010203")

    def add_uplink(self, name: str, vni: int, far_end: FarEnd, mtu: int, configured: Optional[str],
                   others: Sequence[FarEnd] = (), equipment: bool = False, rstp: bool = True) -> None:
        """Record one Uplink made, and the other Uplinks it was made alongside."""
        self.made.append((name, far_end.address))
        self.others.append(list(others))

    def remove_uplink(self, name: str, vni: int) -> None:
        """Record an Uplink taken down."""
        self.removed.append(name)

    def set_link_up(self, device: str, up: bool) -> None:
        """Record an Uplink device's link state."""
        self.downs.append((device, up))

    def rx_packets(self, device: str) -> int:
        """Read a device's received frames from ``frames``."""
        return self.frames.get(device, 0)

    def member_ports(self, name: str) -> List[str]:
        """Read a bridge's member ports from ``ports``."""
        return self.ports(name)

    def set_hub_priority(self, name: str, hub: bool) -> None:
        """Record a bridge's RSTP priority."""
        self.hub_calls.append((name, hub))

    def rstp_root(self, name: str) -> Optional[Tuple[int, bool]]:
        """Read a bridge's RSTP root from ``rstp_roots``."""
        return self.rstp_roots.get(name)

    def uplink_is_root_port(self, device: str) -> bool:
        """Read whether a device is a root port from ``root_ports``."""
        return device in self.root_ports

    def uplink_blocked(self, device: str) -> bool:
        """Read whether a device is blocked from ``blocked``."""
        return device in self.blocked

    def sync_sender_filter(self, uplinks: Sequence[FarEnd]) -> None:
        """Record a rebuild of the sender filter."""
        self.synced.append(list(uplinks))

    def install_dhcp_ra_filter(self, name: str, ports: List[str], blocked: List[str]) -> None:
        """Record a DHCP and RA filter installed."""
        self.filters.append((name, tuple(ports), tuple(blocked)))

    def install_address_counters(self, name: str, vni: int, addresses: Sequence[str]) -> None:
        """Record the counting flows installed."""
        self.address_counters.append((name, vni, list(addresses)))

    def address_counts(self, name: str, vni: int) -> Dict[str, int]:
        """Read an Uplink's matched packets from ``address_hits``."""
        return dict(self.address_hits.get(vni, {}))

    def install_keepalive_counter(self, name: str, vni: int) -> None:
        """Record a keepalive counting flow installed."""
        self.keepalive_counters.append((name, vni))

    def keepalive_count(self, name: str, vni: int) -> int:
        """Read a Cross-connect's counted keepalives from ``keepalives``, recording the thread."""
        self.keepalive_reads.append(threading.current_thread())
        return self.keepalives.get(name, 0)

    def install_ring_probe_flows(self, name: str, devices: Sequence[str], source_mac: bytes) -> None:
        """Record a ring probe flow set installed."""
        self.ring_flows.append((name, list(devices)))

    def ring_return_count(self, name: str, skip: Sequence[str] = ()) -> Optional[int]:
        """Read a count of returned probes from ``ring_returns``; a list is read in turn and its last item stays."""
        value = self.ring_returns.get(name, 0)
        if isinstance(value, list):
            return cast(Optional[int], value.pop(0) if len(value) > 1 else value[0])
        return cast(Optional[int], value)

    def send_keepalive(self, name: str, vni: int) -> None:
        """Record a keepalive frame sent."""
        self.sent.append(name)

    def send_keepalive_datagram(self, far_end: FarEnd) -> None:
        """Record a keepalive datagram sent."""
        self.datagrams.append((far_end.address, far_end.port))

    def send_address_probes(self, name: str, vni: int, addresses: Sequence[str]) -> None:
        """Record the address probes sent."""
        self.probes.append((name, list(addresses)))

    def send_ring_probe(self, name: str, device: str, source_mac: bytes) -> None:
        """Record a ring probe sent."""
        self.ring_probes.append((name, device))

    def ring_probe_mac(self) -> bytes:
        """Return the probe MAC in ``mac``."""
        return self.mac


class FakeRawFrames:
    """Stands in for what the frame senders read and write on the host: a device's MAC and a raw socket.

    Attributes:
        macs: Each device's MAC address, by device name.
        default: The MAC of a device not in ``macs``; None for a device the host does not show,
            which the sender reports as a :class:`LinkError`.
        sockets: The factory that stands for ``socket.socket``; each socket it makes is
            ``sockets.return_value.__enter__.return_value``.
    """

    def __init__(self, macs: Dict[str, bytes], default: Optional[bytes]) -> None:
        self.macs = macs
        self.default = default
        self.sockets = MagicMock()

    @property
    def socket(self) -> MagicMock:
        """The socket the sender wrote to."""
        return cast(MagicMock, self.sockets.return_value.__enter__.return_value)

    def device_mac(self, device: str) -> bytes:
        """Answer a device's MAC address, or refuse a device the host does not show."""
        if device in self.macs:
            return self.macs[device]
        if self.default is None:
            raise LinkError(f'no such device {device}')
        return self.default


def fake_raw_frames(
    test: unittest.TestCase, macs: Optional[Dict[str, bytes]] = None, default: Optional[bytes] = None,
) -> FakeRawFrames:
    """Fake the device MACs and the raw sockets the Cross-connect frame senders use, for one test.

    Only the frame senders see the fake: no other code's sockets are touched.

    Args:
        test: The test case; its cleanups undo the patches.
        macs: The MAC of each device the host shows, by name.
        default: The MAC of any other device; None to refuse a device not in ``macs``.

    Returns:
        The fake, to read what was sent and to change the devices.
    """
    fake = FakeRawFrames(dict(macs or {}), default)
    stub = SimpleNamespace(
        AF_PACKET=socket.AF_PACKET, SOCK_RAW=socket.SOCK_RAW, AF_INET=socket.AF_INET,
        AF_INET6=socket.AF_INET6, SOCK_DGRAM=socket.SOCK_DGRAM, socket=fake.sockets,
    )
    for patcher in (
        patch('mniplab.crossconnect.frames.device_mac', side_effect=fake.device_mac),
        patch('mniplab.crossconnect.frames.socket', stub),
    ):
        patcher.start()
        test.addCleanup(patcher.stop)
    return fake
