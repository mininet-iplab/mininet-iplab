"""The firewall rules that let an Uplink cross a NAT: the nftables source rewrite and the sender filter.
"""

import re
import shlex
import subprocess
from typing import List, Optional, Sequence, Tuple

from mniplab.crossconnect import commands
from mniplab.crossconnect.values import FarEnd, Vni
from mniplab.errors import LinkError


#: Prefix of the nftables table that rewrites an Uplink's source port; the Uplink's VNI follows.
_TABLE_PREFIX = 'mniplab_xu_'

#: Prefix of the comment that tags an Uplink's nftables rule with its VNI.
_TAG_PREFIX = 'mniplab-xu-'

#: The iptables chain that holds the sender filter: an ACCEPT for each Uplink's far end, then a DROP per port.
_SENDER_CHAIN = 'MNIPLAB-XU'

#: The firewall tools that hold the sender filter, one for each address family.
_FIREWALL_COMMANDS = ('iptables', 'ip6tables')

#: A table header in ``nft list chains`` output: the family, the table's name, and the brace that opens it.
_NFT_TABLE_PATTERN = re.compile(r'^table (\S+) (\S+) \{$', re.MULTILINE)

#: The families an Uplink's table is made in: IPv4 and IPv6.
_UPLINK_FAMILIES = ('ip', 'ip6')

#: What nft prints when the table it is asked for is not on the Host machine.
_NFT_ABSENT = 'No such file or directory'


def _uplink_table(vni: Vni) -> str:
    """Return the name of an Uplink's nftables table.

    Args:
        vni: The Uplink's VXLAN Network Identifier.

    Returns:
        The table's name.
    """
    return f'{_TABLE_PREFIX}{vni}'


def _uplink_tag(vni: Vni) -> str:
    """Return the comment that tags an Uplink's rules.

    Args:
        vni: The Uplink's VXLAN Network Identifier.

    Returns:
        The tag, which names the Uplink exactly.
    """
    return f'{_TAG_PREFIX}{vni}'


def _nft_family(far_end: FarEnd) -> str:
    """Return the nftables family for a far end's address: ``ip`` or ``ip6``.

    Args:
        far_end: The far end.

    Returns:
        The family name.
    """
    return 'ip6' if far_end.ipv6 else 'ip'


def _firewall_command(nft_family: str) -> str:
    """Return the iptables command for an nftables family: ``ip6tables`` for ``ip6``, else ``iptables``.

    Args:
        nft_family: ``ip`` or ``ip6``.

    Returns:
        The command's name.
    """
    return 'ip6tables' if nft_family == 'ip6' else 'iptables'


def load_source_rewrite(vni: Vni, far_end: FarEnd) -> None:
    """Install the table that sets the outer UDP source port of an Uplink's datagrams to its port.

    A stateless rule before conntrack, so the flow leaves from the Uplink's
    port both ways and the far end's replies come back on that flow.

    Args:
        vni: The Uplink's VXLAN Network Identifier.
        far_end: The far end's address and the UDP port both ends use.

    Raises:
        LinkError: If nftables refused the table.
    """
    family = _nft_family(far_end)
    destination = 'ip6 daddr' if family == 'ip6' else 'ip daddr'
    script = (
        f'table {family} {_uplink_table(vni)} {{\n'
        '  chain out {\n'
        '    type filter hook output priority raw; policy accept;\n'
        f'    {destination} {far_end.address} udp dport {far_end.port} udp sport set {far_end.port} '
        f'comment "{_uplink_tag(vni)}"\n'
        '  }\n'
        '}\n'
    )
    # nft appends a load to a table of the same name already on the Host machine, so the old one goes first.
    delete_uplink_tables(vni)
    commands.must_succeed(commands.run(['nft', '-f', '-'], commands.COMMAND_TIMEOUT, script), 'nft -f -')


def _nft(args: List[str], stdin: Optional[str] = None) -> Optional[subprocess.CompletedProcess]:
    """Run one ``nft`` command in the root namespace, or return None when the ``nft`` binary is not installed.

    A Host machine without ``nft`` holds no table, so there is none for the caller to act on.

    Args:
        args: The arguments after ``nft``.
        stdin: Text to give nft on its standard input, or None.

    Returns:
        The completed process; a non-zero return code is the caller's to read.
        None when the binary is not installed.

    Raises:
        LinkError: If ``nft`` could not be run for any other reason.
    """
    try:
        return commands.run(['nft', *args], commands.COMMAND_TIMEOUT, stdin)
    except LinkError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return None
        raise


def _parse_nft_tables(listing: str) -> List[Tuple[str, str]]:
    """Return the tables named in ``nft list chains`` output, as their families and names, in the order listed.

    ``nft list tables`` crashes on some Host machines (nftables 1.0.6, where OrbStack's
    own ``inet`` table is present), so the Host-wide sweep of Uplink tables reads the
    headers that ``nft list chains`` prints for every table instead.

    Args:
        listing: The output of ``nft list chains``.

    Returns:
        Each table's family and name, whatever its family.
    """
    return _NFT_TABLE_PATTERN.findall(listing)


def _nft_tables() -> List[Tuple[str, str]]:
    """Return every nftables table on the Host machine as its family and name.

    Returns:
        Each table's family and name, in ``nft list chains`` order. Empty only
        when the Host machine has no ``nft`` binary, so holds no table at all.

    Raises:
        LinkError: If ``nft`` fails or crashes. A failed listing is never
            read as a Host machine with no tables.
    """
    listing = _nft(['list', 'chains'])
    if listing is None:
        return []
    if listing.returncode != 0:
        raise LinkError(
            f"nft list chains failed (rc {listing.returncode}): {(listing.stderr or listing.stdout).strip()}"
        )
    return _parse_nft_tables(listing.stdout)


def _nft_delete_table(family: str, table: str) -> None:
    """Delete one nftables table by its name; a table that is not on the Host machine is already gone.

    Args:
        family: The table's family, such as ``ip`` or ``ip6``.
        table: The table's name.

    Raises:
        LinkError: If nftables failed for any reason other than the table being absent,
            including a crash.
    """
    result = _nft(['delete', 'table', family, table])
    if result is None or result.returncode == 0 or _NFT_ABSENT in result.stderr:
        return
    raise LinkError(
        f"nft delete table {family} {table} failed (rc {result.returncode}): "
        f"{(result.stderr or result.stdout).strip()}"
    )


def delete_uplink_tables(vni: Vni) -> None:
    """Delete an Uplink's rewrite table in both families, by its VNI, whether or not either is on the Host machine.

    Args:
        vni: The Uplink's VXLAN Network Identifier.

    Raises:
        LinkError: If nftables failed for any reason other than a table being absent.
    """
    for family in _UPLINK_FAMILIES:
        _nft_delete_table(family, _uplink_table(vni))


def _firewall_checked(command: str, *args: str) -> None:
    """Run one firewall command that must succeed.

    Args:
        command: ``iptables`` or ``ip6tables``.
        *args: The arguments after the command's name.

    Raises:
        LinkError: If the command could not be run, or fails.
    """
    commands.must_succeed(commands.run([command, *args], commands.COMMAND_TIMEOUT), f"{command} {' '.join(args)}")


def _sender_chain_exists(command: str) -> bool:
    """Return whether a firewall tool holds the sender filter's chain.

    A tool that is not installed holds no chain.

    Args:
        command: ``iptables`` or ``ip6tables``.

    Returns:
        True when the chain is on the Host machine.
    """
    try:
        return commands.run([command, '-S', _SENDER_CHAIN], commands.COMMAND_TIMEOUT).returncode == 0
    except LinkError:
        return False


def _remove_sender_chain(command: str) -> None:
    """Take one firewall tool's sender filter down: its INPUT jump, then its chain. Idempotent.

    Args:
        command: ``iptables`` or ``ip6tables``.

    Raises:
        LinkError: If the jump or the chain is there and could not be removed.
    """
    for rule in _sender_jumps(command):
        _firewall_checked(command, *rule)
    if _sender_chain_exists(command):
        _firewall_checked(command, '-F', _SENDER_CHAIN)
        _firewall_checked(command, '-X', _SENDER_CHAIN)


def _rebuild_sender_chain(command: str, uplinks: Sequence[FarEnd]) -> None:
    """Make one firewall tool's sender filter hold exactly the given Uplinks, rebuilt in full.

    The chain takes an ACCEPT for each Uplink's far end on its port, then one
    DROP for each port in use, so a UDP datagram to a port is dropped unless
    it comes from one of that port's far ends. The chain is flushed and
    refilled rather than edited, so its order is always that one. A datagram
    that arrives during the refill is not filtered. The INPUT jump is added
    only when it is missing.

    Args:
        command: ``iptables`` or ``ip6tables``.
        uplinks: The far end and UDP port of each Uplink in this family.

    Raises:
        LinkError: If a firewall command failed.
    """
    if not uplinks:
        _remove_sender_chain(command)
        return
    if not _sender_chain_exists(command):
        _firewall_checked(command, '-N', _SENDER_CHAIN)
    _firewall_checked(command, '-F', _SENDER_CHAIN)
    for far_end in uplinks:
        _firewall_checked(command, '-A', _SENDER_CHAIN, '-p', 'udp', '--dport', str(far_end.port),
                          '-s', far_end.address, '-j', 'ACCEPT')
    for port in sorted({far_end.port for far_end in uplinks}):
        _firewall_checked(command, '-A', _SENDER_CHAIN, '-p', 'udp', '--dport', str(port), '-j', 'DROP')
    if not _sender_jumps(command):
        _firewall_checked(command, '-I', 'INPUT', '-p', 'udp', '-j', _SENDER_CHAIN)


def sync_sender_filter(uplinks: Sequence[FarEnd]) -> None:
    """Make the Host machine's sender filter hold exactly the given Uplinks, on both firewall tools.

    Each Uplink's far end is accepted on its port, and each port in use is
    dropped for every other address. Given no Uplink, the filter is taken down
    on both tools. The caller passes every Uplink the server holds, so the
    filter is never patched incrementally.

    Args:
        uplinks: The far end and UDP port of every Uplink that should hold the filter.

    Raises:
        LinkError: If a firewall tool refused a rule, or could not be run.
    """
    for command in _FIREWALL_COMMANDS:
        _rebuild_sender_chain(command, [far_end for far_end in uplinks if _firewall_command(_nft_family(far_end)) == command])


def _sender_jumps(command: str) -> List[List[str]]:
    """Return the arguments that delete the INPUT rules that jump to the sender filter's chain.

    A tool that is not installed has no jump to delete.

    Args:
        command: ``iptables`` or ``ip6tables``.

    Returns:
        One argument list per jump, each to pass after the command name.
    """
    try:
        listing = commands.run([command, '-S', 'INPUT'], commands.COMMAND_TIMEOUT)
    except LinkError:
        return []
    if listing.returncode != 0:
        return []
    jumps: List[List[str]] = []
    for line in listing.stdout.splitlines():
        try:
            words = shlex.split(line)
        except ValueError:
            continue
        if words[:2] == ['-A', 'INPUT'] and words[-2:] == ['-j', _SENDER_CHAIN]:
            jumps.append(['-D', 'INPUT', *words[2:]])
    return jumps


def remove_sender_filter() -> None:
    """Remove the sender filter from the Host machine: its chain and the INPUT jump, for both firewall tools.

    Raises:
        LinkError: If a firewall tool refuses to remove it.
    """
    for command in _FIREWALL_COMMANDS:
        _remove_sender_chain(command)


def remove_uplink_tables() -> None:
    """Delete every Uplink's source rewrite table on the Host machine, whatever its VNI.

    Raises:
        LinkError: If a table is there and could not be removed.
    """
    for family, found in _nft_tables():
        if found.startswith(_TABLE_PREFIX):
            _nft_delete_table(family, found)
