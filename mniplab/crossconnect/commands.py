"""Run commands in the Host machine's root namespace: ``ip``, ``ovs-vsctl`` and ``ovs-ofctl``.

Every module of the package that changes the Host machine does it through these helpers,
so a failed or missing tool reaches the caller as one :class:`LinkError`.
"""

import subprocess
from typing import List, Optional

from mniplab.errors import LinkError


#: How long one ``ip`` command may run before it is treated as failed.
COMMAND_TIMEOUT = 10

#: How long ``ovs-vsctl`` waits for its database before it gives up, in seconds.
OVS_TIMEOUT = 10

#: The return code ``ovs-vsctl br-exists`` gives for a bridge that is absent.
OVS_ABSENT = 2


def run(argv: List[str], timeout: int, stdin: Optional[str] = None) -> subprocess.CompletedProcess:
    """Run one command in the root namespace and return its result.

    Args:
        argv: The command and its arguments.
        timeout: Seconds before the command is treated as failed.
        stdin: Text to give the command on its standard input, or None.

    Returns:
        The completed process; a non-zero return code is the caller's to read.

    Raises:
        LinkError: If the command could not be run at all.
    """
    try:
        return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=timeout,
                              input=stdin)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LinkError(f"{' '.join(argv)} could not run: {exc}") from exc


def must_succeed(result: subprocess.CompletedProcess, command: str) -> subprocess.CompletedProcess:
    """Return a command's result, or refuse it when the command failed.

    Args:
        result: The completed process.
        command: The command as text, for the message.

    Returns:
        The completed process, unchanged.

    Raises:
        LinkError: If the command returned a non-zero code.
    """
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise LinkError(f"{command} failed: {detail}")
    return result


def ip(*args: str) -> subprocess.CompletedProcess:
    """Run one ``ip`` command in the root namespace and return its result.

    Args:
        *args: The arguments after ``ip``.

    Returns:
        The completed process; a non-zero return code is the caller's to read.

    Raises:
        LinkError: If the command could not be run at all.
    """
    return run(['ip', *args], COMMAND_TIMEOUT)


def checked(*args: str) -> None:
    """Run one ``ip`` command that must succeed.

    Args:
        *args: The arguments after ``ip``.

    Raises:
        LinkError: If the command fails.
    """
    must_succeed(ip(*args), f"ip {' '.join(args)}")


def ovs(*args: str) -> subprocess.CompletedProcess:
    """Run one ``ovs-vsctl`` command against the Host machine's Open vSwitch and return its result.

    Args:
        *args: The arguments after ``ovs-vsctl``.

    Returns:
        The completed process; a non-zero return code is the caller's to read.

    Raises:
        LinkError: If the command could not be run at all.
    """
    # The process timeout is a little longer than ovs-vsctl's own wait, so its error comes first.
    return run(['ovs-vsctl', f'--timeout={OVS_TIMEOUT}', *args], OVS_TIMEOUT + 5)


def ovs_checked(*args: str) -> subprocess.CompletedProcess:
    """Run one ``ovs-vsctl`` command that must succeed.

    Args:
        *args: The arguments after ``ovs-vsctl``.

    Returns:
        The completed process, for its output.

    Raises:
        LinkError: If the command fails.
    """
    return must_succeed(ovs(*args), f"ovs-vsctl {' '.join(args)}")


def ofctl_checked(*args: str) -> subprocess.CompletedProcess:
    """Run one ``ovs-ofctl`` command against a bridge, and fail when it fails.

    Args:
        *args: The arguments after ``ovs-ofctl``.

    Returns:
        The completed process, for its output.

    Raises:
        LinkError: If the command could not be run or fails.
    """
    return must_succeed(run(['ovs-ofctl', *args], OVS_TIMEOUT), f"ovs-ofctl {' '.join(args)}")


def link_names(listing: str) -> List[str]:
    """Return the device names in ``ip -o link`` output, in the order listed.

    Args:
        listing: The output of ``ip -o link``, one device per line.

    Returns:
        Each device's name, without the ``@peer`` suffix a veth end carries.
    """
    names: List[str] = []
    for line in listing.splitlines():
        parts = line.split(':', 2)
        if len(parts) < 2:
            continue
        names.append(parts[1].strip().split('@', 1)[0])
    return names


def ofport(host_end: str) -> int:
    """Return the OpenFlow port number Open vSwitch gave a host-side end.

    Args:
        host_end: The host-side end's name, a port of a Cross-connect's bridge.

    Returns:
        The port number, at least 1.

    Raises:
        LinkError: If Open vSwitch has not given the end a port number yet.
    """
    reported = ovs_checked('get', 'Interface', host_end, 'ofport').stdout.strip()
    try:
        number = int(reported)
    except ValueError as exc:
        raise LinkError(f"{host_end} has no OpenFlow port yet") from exc
    if number < 1:
        raise LinkError(f"{host_end} has no OpenFlow port yet")
    return number
