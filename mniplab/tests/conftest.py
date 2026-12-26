"""Pytest marker handling and shared fixtures for Mininet-IPLab tests."""

import fcntl
import gc
import glob
import logging
import os
import shutil
import subprocess
import tempfile
from collections import Counter
from functools import lru_cache

import pytest

from mniplab.constants import CROSS_CONNECT_PREFIX, LABS_DIR, NETNS_DIR, UPLINK_PREFIX
from mniplab.tests.fakes import CommandRecorder, FakeIntf, FakeNode

KEYMGR_STUB = """#!/usr/bin/env python3
import sys
import os
import json

args = sys.argv[1:]
keys_dir = None

for i, arg in enumerate(args):
    if arg == "-D" and i + 1 < len(args):
        keys_dir = args[i + 1]
        break

if "list" in args:
    if keys_dir and not os.path.exists(os.path.join(keys_dir, "data.mdb")):
        print("[]")
    else:
        keys = [
            {"tag": 2371, "ksk": True, "zsk": False, "algorithm": 13, "size": 256, "id": "stub_ksk", "active": 12345},
            {"tag": 2372, "ksk": False, "zsk": True, "algorithm": 13, "size": 256, "id": "stub_zsk", "active": 12345}
        ]
        print(json.dumps(keys))
    sys.exit(0)

if "generate" in args:
    if keys_dir:
        os.makedirs(keys_dir, exist_ok=True)
        mdb_file = os.path.join(keys_dir, "data.mdb")
        if not os.path.exists(mdb_file):
            with open(mdb_file, "w", encoding="utf-8") as f:
                pass
    sys.exit(0)

if "ds" in args:
    zone = "example.com."
    for i, arg in enumerate(args):
        if arg == "ds" and i > 0 and args[i - 1] != keys_dir:
            zone = args[i - 1]
            break
    print(f"{zone} DS 2371 13 2 489d870428d0859c258d4a6549a1d13f9cbe8ba9065961d152c161ab7eb723ab")
    print(f"{zone} DS 2371 13 1 489d870428d0859c258d4a6549a1d13f9cbe8ba9")
    sys.exit(0)

if "nsec3-salt" in args:
    sys.exit(0)

sys.exit(0)
"""


from typing import Any, Iterator

# Commands that read or change the host's network. A unit test that runs one
# for real passes only on a host shaped like this container (OVS present, a
# Lab's devices absent), so it is refused; a test that fakes subprocess, or
# patches the function calling it, never gets here. A test that means to use
# the host says so with requires_root.
HOST_COMMANDS = frozenset({
    "bridge", "ethtool", "ip", "ip6tables", "iptables", "mnexec", "nft",
    "ovs-appctl", "ovs-ofctl", "ovs-vsctl", "sysctl", "tc", "vtysh",
})


def _command_name(args: Any) -> str:
    """Return the program a Popen call would run, as a bare name."""
    if isinstance(args, (str, bytes)):
        args = os.fsdecode(args).split()
    first = os.fsdecode(args[0]) if args else ""
    return os.path.basename(first)


class _HostCommandGuard(subprocess.Popen):
    """A Popen that refuses HOST_COMMANDS, installed for unit tests."""

    def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
        name = _command_name(args)
        if name in HOST_COMMANDS:
            raise AssertionError(
                f"a unit test ran the host command {name!r} for real ({args!r}); "
                "fake it, or patch the function that calls it"
            )
        super().__init__(args, *rest, **kwargs)


# Modules that took their own reference with ``from subprocess import Popen``,
# which patching ``subprocess.Popen`` alone does not reach.
_OWN_POPEN = ("mininet.util", "mininet.node", "mininet.clean", "mniplab.namespace")


@pytest.fixture(autouse=True)
def _unit_test_environment(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Enable daemon bypass and stubs, and refuse host commands, for unit tests."""
    if request.node.get_closest_marker("unit") is not None:
        monkeypatch.setenv("MNIPLAB_SKIP_DAEMON_PROBES", "1")
        if request.node.get_closest_marker("requires_root") is None:
            monkeypatch.setattr(subprocess, "Popen", _HostCommandGuard)
            for module in _OWN_POPEN:
                monkeypatch.setattr(f"{module}.Popen", _HostCommandGuard)

        if shutil.which("keymgr") is None:
            stubs_dir = tempfile.mkdtemp(prefix="mniplab_test_stubs_")
            keymgr_path = os.path.join(stubs_dir, "keymgr")
            with open(keymgr_path, "w", encoding="utf-8") as f:
                f.write(KEYMGR_STUB)
            os.chmod(keymgr_path, 0o755)
            monkeypatch.setenv("PATH", f"{stubs_dir}:{os.environ.get('PATH', '')}")
            try:
                yield
            finally:
                shutil.rmtree(stubs_dir, ignore_errors=True)
            return

    yield


def _undeclared_switch(timeout: int = 0) -> None:
    """Refuse a switch to a test that did not declare requires_ovs."""
    del timeout
    raise AssertionError(
        "this test builds a switch or a Cross-connect but is not marked requires_ovs; "
        "mark it, so a host without Open vSwitch skips it instead of hanging"
    )


@pytest.fixture(autouse=True)
def _switches_need_requires_ovs(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make a privileged test that builds a switch declare requires_ovs."""
    node = request.node
    if node.get_closest_marker("requires_root") and not node.get_closest_marker("requires_ovs"):
        monkeypatch.setattr("mniplab.kernel.ensure_ovs_available", _undeclared_switch)
        monkeypatch.setattr("mniplab.net.ensure_ovs_available", _undeclared_switch)


def _undeclared_host_state(*_args: Any, **_kwargs: Any) -> None:
    """Refuse host-wide state to an integration test that did not declare shares_host."""
    raise AssertionError(
        "this test starts an Internet Gateway or joins a Cross-connect but is not marked "
        "shares_host; mark it, so pytest-xdist never runs it beside another test that does"
    )


@pytest.fixture(autouse=True)
def _host_state_needs_shares_host(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make an integration test that uses host-wide state declare shares_host."""
    node = request.node
    if node.get_closest_marker("integration") and not node.get_closest_marker("shares_host"):
        monkeypatch.setattr("mniplab.nodelib.acquire_ip_forward_lease", _undeclared_host_state)
        monkeypatch.setattr("mniplab.crossconnect.bridge.join", _undeclared_host_state)


@pytest.fixture(autouse=True)
def _integration_tests_share_the_host(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Under pytest-xdist, keep every other integration test off a ``whole_host`` test.

    A whole_host test holds the host lock alone; the others hold it together.
    Everyone passes the gate first, so tests that keep starting cannot keep a
    whole_host test waiting.
    """
    node = request.node
    if not os.environ.get("PYTEST_XDIST_WORKER") or not node.get_closest_marker("integration"):
        yield
        return
    leftovers = request.config.workerinput["host_leftovers"]  # type: ignore[attr-defined]
    if leftovers:
        pytest.fail(_leftovers_message(leftovers), pytrace=False)
    # Beside the workers' own directories, so a whole_host sweep leaves it.
    folder = os.path.dirname(os.environ["MNIPLAB_TMP_DIR"])
    os.makedirs(folder, exist_ok=True)
    alone = node.get_closest_marker("whole_host") is not None
    if not alone and not node.get_closest_marker("shares_host"):
        # A Lab's sweep also deletes every empty Cross-connect bridge on the
        # host, which may be one that another worker's test is about to join.
        monkeypatch.setattr("mniplab.crossconnect.bridge.delete_empty_bridges", lambda: None)
    with (open(os.path.join(folder, "gate.lock"), "w", encoding="utf-8") as gate,
          open(os.path.join(folder, "host.lock"), "w", encoding="utf-8") as host):
        fcntl.flock(gate, fcntl.LOCK_EX)
        fcntl.flock(host, fcntl.LOCK_EX if alone else fcntl.LOCK_SH)
        fcntl.flock(gate, fcntl.LOCK_UN)
        yield


@pytest.fixture
def command_recorder() -> CommandRecorder:
    """Return a recorder capturing commands a node would execute."""
    return CommandRecorder()


@pytest.fixture
def fake_node(command_recorder: CommandRecorder) -> FakeNode:
    """Return a fake node backed by the shared command recorder."""
    return FakeNode('h1', command_recorder)


@pytest.fixture
def fake_intf(fake_node: FakeNode) -> FakeIntf:
    """Return a fake interface attached to the shared fake node."""
    intf = FakeIntf('h1-eth0', fake_node)
    fake_node.intfs[0] = intf
    return intf


def _run_probe(command: list[str], timeout: int = 5) -> subprocess.CompletedProcess:
    return subprocess.run(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )


@lru_cache(maxsize=1)
def _has_root_networking() -> tuple[bool, str]:
    """Return whether root Mininet/netlink integration tests can run."""
    if os.geteuid() != 0:
        return False, "requires root privileges"

    if not shutil.which("ip"):
        return False, "requires the iproute2 'ip' command"

    if not shutil.which("mn"):
        return False, "requires Mininet's 'mn' command"

    frr_init = os.environ.get("FRR_INIT_SCRIPT", "/usr/lib/frr/frrinit.sh")
    if not os.path.exists(frr_init):
        return False, f"requires FRR init script at {frr_init}"

    # Interface names are capped at 15 characters (IFNAMSIZ). "mniplab-pytest-"
    # is already 15, so appending a pid overflowed and the probe failed on every
    # machine — silently skipping the whole privileged suite.
    probe_name = f"mnp{os.getpid() % 100000}"
    try:
        add_proc = _run_probe(["ip", "link", "add", probe_name, "type", "dummy"])
    except (OSError, subprocess.SubprocessError):
        return False, "requires CAP_NET_ADMIN/netlink access"

    if add_proc.returncode != 0:
        return False, "requires CAP_NET_ADMIN/netlink access"

    _run_probe(["ip", "link", "del", probe_name])
    return True, ""


@lru_cache(maxsize=1)
def _has_docker() -> tuple[bool, str]:
    """Return whether Docker-backed integration tests can run."""
    if not shutil.which("docker"):
        return False, "requires Docker CLI"

    try:
        proc = _run_probe(["docker", "info"], timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False, "requires a reachable Docker daemon"

    if proc.returncode != 0:
        return False, "requires a reachable Docker daemon"

    return True, ""


@lru_cache(maxsize=1)
def _has_ovs() -> tuple[bool, str]:
    """Return whether switch-based Labs can be built (see ``addSwitch``)."""
    from mniplab.errors import NetworkError
    from mniplab.kernel import ensure_ovs_available

    try:
        ensure_ovs_available()
    except NetworkError as exc:
        return False, f"requires Open vSwitch ({str(exc).splitlines()[0]})"
    return True, ""


@lru_cache(maxsize=1)
def _has_browser() -> tuple[bool, str]:
    """Return whether Playwright's Chromium is installed and launchable."""
    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError:
        return False, "requires the playwright package (pip install playwright)"

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            browser.close()
    except PlaywrightError as exc:
        return False, f"requires 'playwright install chromium' ({exc})"

    return True, ""


BROWSER_AREAS = ("browser_authoring", "browser_services", "browser_classroom", "browser_workspace")


# The most tests of one browser class that pytest-xdist keeps on one worker.
BROWSER_TESTS_PER_GROUP = 20


def _browser_area_errors(items) -> list:
    """Name each browser test without exactly one area, and each other test with one."""
    errors = []
    for item in items:
        areas = sorted({mark.name for mark in item.iter_markers() if mark.name in BROWSER_AREAS})
        if item.get_closest_marker("browser") is None:
            if areas:
                errors.append(f"{item.nodeid}: not a browser test, but marked {', '.join(areas)}")
        elif len(areas) != 1:
            errors.append(f"{item.nodeid}: a browser test needs exactly one of "
                          f"{', '.join(BROWSER_AREAS)}; it has {', '.join(areas) or 'none'}")
    return errors


def pytest_configure(config: pytest.Config) -> None:
    """Under pytest-xdist, schedule by group, so -n alone keeps each group on one worker.

    The controller picks the scheduler from ``dist``; each worker re-reads the
    command line, so it is told separately to send its tests' group names.
    """
    if os.environ.get("PYTEST_XDIST_WORKER"):
        config.option.loadgroup = True
    elif getattr(config.option, "numprocesses", None) and config.option.dist in ("no", "load"):
        config.option.dist = "loadgroup"


def pytest_collection_modifyitems(config, items):
    """Check browser areas, group and mark tests, and skip unavailable ones."""
    errors = _browser_area_errors(items)
    if errors:
        raise pytest.UsageError("\n".join(errors))

    # A unit test that declares requires_root makes real links on the host, so
    # two of them on two pytest-xdist workers collide on a name; they share one.
    if config.pluginmanager.hasplugin("xdist"):
        browser_tests_seen: Counter[type] = Counter()
        for item in items:
            if item.get_closest_marker("integration"):
                # Chromium drops its requests (ERR_NETWORK_CHANGED) whenever an
                # address comes or goes on the host, as shares_host tests make it do.
                if item.get_closest_marker("shares_host") or item.get_closest_marker("requires_browser"):
                    item.add_marker(pytest.mark.xdist_group("host"))
            elif item.get_closest_marker("requires_root"):
                item.add_marker(pytest.mark.xdist_group("host"))
            elif item.get_closest_marker("browser") and item.cls is not None:
                # A class shares one server and one Chromium, so its tests stay
                # together; a long class is cut up, each piece starting its own.
                position = browser_tests_seen[item.cls]
                browser_tests_seen[item.cls] += 1
                piece = position // BROWSER_TESTS_PER_GROUP
                item.add_marker(pytest.mark.xdist_group(f"{item.cls.__qualname__}-{piece}"))

    for item in items:
        if (
            item.get_closest_marker("integration") is None
            and item.get_closest_marker("browser") is None
        ):
            item.add_marker(pytest.mark.unit)

    needs_root = any(item.get_closest_marker("requires_root") for item in items)
    root_ok, root_reason = _has_root_networking() if needs_root else (True, "")

    needs_docker = any(item.get_closest_marker("requires_docker") for item in items)
    docker_ok, docker_reason = _has_docker() if needs_docker else (True, "")

    needs_ovs = any(item.get_closest_marker("requires_ovs") for item in items)
    ovs_ok, ovs_reason = _has_ovs() if needs_ovs else (True, "")

    needs_browser = any(item.get_closest_marker("requires_browser") for item in items)
    browser_ok, browser_reason = _has_browser() if needs_browser else (True, "")

    for item in items:
        if item.get_closest_marker("requires_root") and not root_ok:
            item.add_marker(pytest.mark.skip(reason=root_reason))

        if item.get_closest_marker("requires_docker") and not docker_ok:
            item.add_marker(pytest.mark.skip(reason=docker_reason))

        if item.get_closest_marker("requires_ovs") and not ovs_ok:
            item.add_marker(pytest.mark.skip(reason=ovs_reason))

        if item.get_closest_marker("requires_browser") and not browser_ok:
            item.add_marker(pytest.mark.skip(reason=browser_reason))


def _host_leftovers() -> list[str]:
    """Name what a Lab, a Cross-connect or a privileged test holds on the host now."""
    found = [f"Lab directory {os.path.join(LABS_DIR, key)}" for key in sorted(_lab_dirs())]
    # A killed pytest-xdist run leaves its Labs under each worker's own directory.
    workers = os.path.join(os.path.dirname(LABS_DIR), "xdist", "*", os.path.basename(LABS_DIR), "*")
    found += [f"Lab directory {path}" for path in sorted(glob.glob(workers))]
    try:
        found += [f"namespace {name} (ip netns)" for name in sorted(os.listdir(NETNS_DIR))]
    except FileNotFoundError:
        pass
    try:
        links = sorted(os.listdir("/sys/class/net"))
    except FileNotFoundError:
        links = []
    found += [f"link {name}" for name in links
              if name.startswith((CROSS_CONNECT_PREFIX, UPLINK_PREFIX))]
    return found


def _leftovers_message(leftovers: list[str]) -> str:
    listing = "\n".join(f"  {entry}" for entry in leftovers)
    return ("the host already holds these, from a running Lab or a killed test run:\n"
            f"{listing}\n"
            "Stop the Lab, or remove them (python -m mniplab cleanup, but never in a "
            "container that runs serve, which it would kill), then run again.")


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    """Tell each pytest-xdist worker what the host held before any of them started."""
    if not hasattr(node.config, "_host_leftovers"):
        node.config._host_leftovers = _host_leftovers()
    node.workerinput["host_leftovers"] = node.config._host_leftovers


def pytest_collection_finish(session: pytest.Session) -> None:
    """Stop an integration run at once when the host already holds a Lab's leftovers.

    A run killed part-way leaves namespaces, links and Lab directories behind,
    and the next run then fails dozens of tests far from that cause. A Lab
    still running is refused the same way, since the tests would sweep it.
    """
    # A pytest-xdist worker's exit message never reaches the terminal; there,
    # _integration_tests_share_the_host fails each integration test instead.
    if os.environ.get("PYTEST_XDIST_WORKER"):
        return
    if not any(item.get_closest_marker("integration") for item in session.items):
        return
    leftovers = _host_leftovers()
    if leftovers:
        pytest.exit(_leftovers_message(leftovers), returncode=pytest.ExitCode.USAGE_ERROR)


# A Lab a test starts and never stops keeps its directory under LABS_DIR, and a
# later test that expects a single alive Lab then fails far from the cause.
# Each module's Lab directories are compared before its first test and after
# its last teardown, so class fixtures may hold a Lab across tests.
_lab_dirs_before_module: dict[str, set[str]] = {}
_lab_dir_first_seen: dict[str, str] = {}


def _lab_dirs() -> set[str]:
    try:
        return set(os.listdir(LABS_DIR))
    except FileNotFoundError:
        return set()


# A background task that raises is reported only by asyncio's logger, often
# when the task is collected long after its test passed, so the run stays
# green. Each module's asyncio errors are gathered and fail its last teardown.
class _AsyncioErrors(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        # Only a raised exception; a pending task destroyed at teardown (as
        # Playwright's route handlers are) carries none and is not a failure.
        if record.exc_info:
            self.messages.append(self.format(record))


_asyncio_errors = _AsyncioErrors()
logging.getLogger("asyncio").addHandler(_asyncio_errors)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Iterator[None]:
    """Record the Lab directories that exist before a module's first test."""
    module = item.nodeid.split("::")[0]
    if module not in _lab_dirs_before_module:
        _lab_dirs_before_module[module] = _lab_dirs()
        _asyncio_errors.messages.clear()
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item, nextitem: pytest.Item | None) -> Iterator[None]:
    """Fail a module's last teardown on a leaked Lab directory or asyncio exception."""
    result = yield
    module = item.nodeid.split("::")[0]
    now = _lab_dirs()
    for key in now - _lab_dirs_before_module.get(module, now):
        _lab_dir_first_seen.setdefault(key, item.nodeid)
    if nextitem is not None and nextitem.nodeid.split("::")[0] == module:
        return result
    leaked = sorted(now - _lab_dirs_before_module.pop(module, now))
    if leaked:
        culprits = "\n".join(
            f"  {key}: first seen after {_lab_dir_first_seen[key]}" for key in leaked
        )
        raise AssertionError(
            f"{module} left Lab directories under {LABS_DIR}; a test started a Lab and "
            f"never stopped it (or a Lab was started outside the tests meanwhile):\n{culprits}"
        )
    gc.collect()
    if _asyncio_errors.messages:
        errors = "\n".join(_asyncio_errors.messages)
        _asyncio_errors.messages.clear()
        raise AssertionError(
            f"{module} logged asyncio exceptions, such as a background task that "
            f"raised and was never awaited:\n{errors}"
        )
    return result
