"""Unit tests for the web app itself: Lab lifecycle, health probes, composition.

The routes and layers with a subject of their own live beside this module —
test_web_sessions, test_web_session_cap, test_web_instructor_panel,
test_web_topology, test_web_settings, test_web_dhcp_api, test_web_dns_api
and test_web_resolver_api.
"""

import contextlib
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx2

from mniplab.tests.fakes import FakeTerminalRegistry
from mniplab.webserver import auth
from mniplab.labhandle import LocalLabHandle
from mniplab.webserver.services import LabLifecycleService


class LabLifecycleServiceTests(unittest.IsolatedAsyncioTestCase):
    """start_lab holds the Lab without naming its Nodes; stop_lab lets it go."""

    async def test_start_then_stop_round_trips_the_lab(self):
        """The service holds the Lab it started and none after stopping it."""
        service = LabLifecycleService()
        lab = Mock(hosts=[], switches=[])

        with patch('mniplab.utils.update_hosts_file') as update_hosts:
            started = await service.start_lab(lab, 'test_lab')
        self.assertEqual(started['status'], 'running')
        self.assertIs(service.lab, lab)
        update_hosts.assert_not_called()

        stopped = await service.stop_lab(started['key'], FakeTerminalRegistry())
        self.assertEqual(stopped, {'status': 'stopped', 'key': started['key'],
                                   'group': None, 'example': 'test_lab'})
        self.assertIsNone(service.lab)
        lab.stop.assert_called_once_with()


class LabStatusDriftTests(unittest.TestCase):
    """Lab status counts drifted links, and survives a failed read."""

    def _drift(self, lab):
        return LocalLabHandle(lab).status()["link_condition_drift"]

    def test_counts_drifted_links(self):
        lab = Mock(hosts=[], switches=[])
        lab.link_condition_drift.return_value = [{'source': 'r1'}, {'source': 'r2'}]

        self.assertEqual(self._drift(lab), 2)

    def test_unreadable_traffic_control_is_not_drift(self):
        lab = Mock(hosts=[], switches=[])
        lab.link_condition_drift.side_effect = OSError('no such device')

        self.assertEqual(self._drift(lab), 0)


class HealthEndpointTests(unittest.TestCase):
    """Health and readiness endpoints report Lab status without authentication."""

    def _get(self, path: str, status: dict) -> dict:
        """Read one unauthenticated probe while the registry reports *status*.

        Args:
            path: The probe to read, ``/health`` or ``/ready``.
            status: What ``registry.get_status`` answers.

        Returns:
            The probe's JSON body, after asserting the request was accepted.
        """
        from fastapi.testclient import TestClient
        from mniplab.webserver import create_app

        with patch('mniplab.webserver.registry.get_status',
                   new=AsyncMock(return_value=status)):
            response = TestClient(create_app()).get(path)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_health_without_a_lab_reports_ok_version_and_no_drift(self):
        from mniplab import __version__

        body = self._get('/health', {'running': False})

        self.assertEqual(body['status'], 'ok')
        self.assertFalse(body['lab_running'])
        self.assertEqual(body['version'], __version__)
        self.assertEqual(body['link_condition_drift'], 0)

    def test_health_reports_running_lab_details_and_drift(self):
        body = self._get('/health', {
            'running': True,
            'example': 'static-lab',
            'uptime': 42,
            'nodes': 7,
            'active_terminals': 2,
            'link_condition_drift': 2,
        })

        self.assertTrue(body['lab_running'])
        self.assertEqual(body['lab_example'], 'static-lab')
        self.assertEqual(body['nodes'], 7)
        self.assertEqual(body['active_terminals'], 2)
        self.assertEqual(body['link_condition_drift'], 2)

    def test_ready_is_false_without_a_lab(self):
        body = self._get('/ready', {'running': False})

        self.assertFalse(body['ready'])
        self.assertEqual(body['reason'], 'no lab running')

    def test_ready_is_true_with_a_running_lab(self):
        body = self._get('/ready', {'running': True, 'example': 'bgp-lab', 'nodes': 4})

        self.assertTrue(body['ready'])
        self.assertEqual(body['lab'], 'bgp-lab')
        self.assertEqual(body['nodes'], 4)


class ResponseCompressionTests(unittest.TestCase):
    """Text of 1,000 bytes or more is gzipped for a client that accepts it."""

    def setUp(self) -> None:
        from fastapi import Response
        from fastapi.responses import StreamingResponse
        from fastapi.testclient import TestClient
        from mniplab.webserver import create_app

        app = create_app()
        app.add_api_route("/test/json/{length}", lambda length: Response(
            b"1" * int(length), media_type="application/json"))
        # What a Packet Capture download answers with.
        app.add_api_route("/test/capture", lambda: StreamingResponse(
            iter([b"packet" * 1000] * 3), media_type="application/octet-stream"))
        self.client = TestClient(app)

    def _encoding(self, path: str, accept: str = "gzip") -> str | None:
        response = self.client.get(path, headers={"Accept-Encoding": accept})
        self.assertEqual(response.status_code, 200)
        return response.headers.get("content-encoding")

    def test_page_script_stylesheet_and_json_are_gzipped(self) -> None:
        for path in ("/", "/static/js/main.js", "/static/css/main.css", "/test/json/1000"):
            with self.subTest(path=path):
                self.assertEqual(self._encoding(path), "gzip")

    def test_a_client_that_does_not_accept_gzip_gets_the_plain_body(self) -> None:
        self.assertIsNone(self._encoding("/static/js/main.js", accept="identity"))

    def test_a_response_under_1000_bytes_is_not_gzipped(self) -> None:
        self.assertIsNone(self._encoding("/test/json/999"))

    def test_a_packet_capture_download_is_not_gzipped(self) -> None:
        self.assertIsNone(self._encoding("/test/capture"))

    def test_compression_is_level_1(self) -> None:
        """Level 9 made cold loads slower; a gzip header records the fastest level as 4."""
        with self.client.stream("GET", "/test/json/5000", headers={"Accept-Encoding": "gzip"}) as response:
            header = b"".join(response.iter_raw())[:10]

        self.assertEqual(header[:2], b"\x1f\x8b")
        self.assertEqual(header[8], 4)


class StaticCachingTests(unittest.TestCase):
    """The plain ``/static/`` address is revalidated on every use.

    The pages refer to their assets by version instead; this address stays
    for anything that names a file directly. Without a caching directive a
    browser may reuse a stale copy on heuristic freshness.
    """

    def _get(self, path: str):
        from fastapi.testclient import TestClient
        from mniplab.webserver import create_app

        return TestClient(create_app()).get(path)

    def test_a_plain_address_must_be_revalidated(self) -> None:
        response = self._get('/static/js/console/network-tools.js')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get('cache-control'), 'no-cache')
        self.assertIn('etag', response.headers)

    def test_an_unchanged_module_costs_a_304_not_a_download(self) -> None:
        from fastapi.testclient import TestClient
        from mniplab.webserver import create_app

        client = TestClient(create_app())
        etag = client.get('/static/js/main.js').headers['etag']

        again = client.get('/static/js/main.js', headers={'If-None-Match': etag})

        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.headers.get('cache-control'), 'no-cache')


class VersionedStaticTests(unittest.TestCase):
    """Pages name their assets by version; only the current version is kept for good."""

    IMMUTABLE = "public, max-age=31536000, immutable"
    MODULE = "js/state/app-state.js"

    def setUp(self) -> None:
        """Serve a copy of the static files that a test may edit."""
        from fastapi.testclient import TestClient
        from mniplab.webserver import STATIC_DIR, create_app

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.static = Path(folder.name) / "static"
        shutil.copytree(STATIC_DIR, self.static)
        (Path(folder.name) / "secret.txt").write_text("outside the static directory")
        with patch("mniplab.webserver.STATIC_DIR", self.static):
            self.client = TestClient(create_app())

    def _version(self) -> str:
        """Load the page, and return the one version its asset addresses carry."""
        versions = set(re.findall(r"/static-v/([^/\"]+)/", self.client.get("/").text))
        self.assertEqual(len(versions), 1, versions)
        return versions.pop()

    def _asset(self, version: str, path: str = MODULE, **headers: str) -> httpx2.Response:
        return self.client.get(f"/static-v/{version}/{path}", headers=headers)

    def test_every_page_names_its_assets_under_the_current_version(self) -> None:
        instructor = {"username": "teacher", "role": "instructor"}
        pages = {
            "index": ("/", None),
            "lab": ("/labs/abc123", None),
            "authoring sign-in": ("/authoring", None),
            "authoring": ("/authoring", instructor),
            "guide": ("/guide", None),
            "terminal": ("/terminal", None),
        }
        version = self._version()
        for name, (path, user) in pages.items():
            with self.subTest(page=name):
                signed_in = (patch("mniplab.webserver.auth.get_current_user_with_role",
                                   new=AsyncMock(return_value=user))
                             if user else contextlib.nullcontext())
                with signed_in:
                    response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-type"], "text/html; charset=utf-8")
                self.assertEqual(response.headers["cache-control"], "no-cache")
                self.assertNotIn("?v=", response.text)
                self.assertEqual(set(re.findall(r"/static-v/([^/\"]+)/", response.text)), {version})
                # The import map's key is the one plain address left.
                plain = 0 if name == "terminal" else 1
                self.assertEqual(response.text.count("/static/"), plain)
                if plain:
                    self.assertLess(response.text.index('<script type="importmap">'),
                                    response.text.index('<script type="module"'))
                for asset in re.findall(r"""["'](/static-v/[^"']+[^/"'])["']""", response.text):
                    self.assertEqual(self.client.get(asset).status_code, 200, asset)

    def test_a_page_that_loads_modules_maps_the_plain_address_first(self) -> None:
        version = self._version()
        expected = {"imports": {"/static/": f"/static-v/{version}/"}}
        for path in ("/", "/guide"):
            with self.subTest(path=path):
                page = self.client.get(path).text
                found = re.search(r'<script type="importmap">(.*?)</script>', page, re.S)
                assert found is not None
                self.assertEqual(json.loads(found[1]), expected)
                self.assertLess(found.start(), page.index('<script type="module"'))

    def test_a_current_asset_is_immutable(self) -> None:
        response = self._asset(self._version())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], self.IMMUTABLE)
        self.assertEqual(response.content, (self.static / self.MODULE).read_bytes())

    def test_an_edit_changes_the_version_and_the_old_one_still_serves_the_file(self) -> None:
        old = self._version()
        (self.static / self.MODULE).write_text("export const edited = true;")

        # Before any page has been loaded again, then after.
        for moment in ("edited", "page reloaded"):
            with self.subTest(moment=moment):
                response = self._asset(old)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.text, "export const edited = true;")
                self.assertEqual(response.headers["cache-control"], "no-cache")
            new = self._version()
        self.assertNotEqual(new, old)
        self.assertEqual(self._asset(new).headers["cache-control"], self.IMMUTABLE)
        # An unedited file is not promised under a version no page names now.
        self.assertEqual(self._asset(old, "js/main.js").headers["cache-control"], "no-cache")

    def test_any_change_to_the_files_changes_the_version(self) -> None:
        module = self.static / self.MODULE

        def touch() -> None:
            stat = module.stat()
            os.utime(module, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))

        def edit_within_one_timestamp() -> None:
            stat = module.stat()
            module.write_text("x")
            os.utime(module, ns=(stat.st_atime_ns, stat.st_mtime_ns))

        changes = {
            "time": touch,
            "size": edit_within_one_timestamp,
            "name": lambda: (self.static / "js/main.js").rename(self.static / "js/renamed.js"),
            "added": lambda: (self.static / "js/added.js").write_text(""),
            "removed": lambda: (self.static / "js/added.js").unlink(),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                before = self._version()
                self.assertEqual(self._version(), before)
                change()
                self.assertNotEqual(self._version(), before)

    def test_an_error_is_never_immutable(self) -> None:
        version = self._version()
        for response, status in (
            (self._asset(version, "js/missing.js"), 404),
            (self._asset(version, "js"), 404),
            (self._asset(version, Range="bytes=999999999-"), 416),
            (self._asset(version, Range="lines=1-2"), 400),
        ):
            with self.subTest(status=status, url=str(response.url)):
                self.assertEqual(response.status_code, status)
                self.assertNotIn("immutable", response.headers.get("cache-control", ""))

    def test_a_path_outside_the_static_directory_is_refused(self) -> None:
        for base in ("/static", f"/static-v/{self._version()}", "/static-v/stale"):
            for escape in ("%2e%2e/secret.txt", "..%2fsecret.txt", "js/%2e%2e/%2e%2e/secret.txt",
                           "%2e%2e/%2e%2e/secret.txt", f"/{self.static.parent}/secret.txt"):
                with self.subTest(base=base, escape=escape):
                    response = self.client.get(f"{base}/{escape}")
                    self.assertEqual(response.status_code, 404)

    def test_the_vendor_scripts_are_deferred_in_order_before_main(self) -> None:
        page = self.client.get("/").text

        scripts = re.findall(r'<script ([^>]*)src="[^"]*/js/([^"]+)"([^>]*)>', page)
        self.assertEqual([name for _, name, _ in scripts], [
            "lib/d3.v7.min.js", "lib/marked.umd.js", "lib/purify.min.js", "lib/xterm.min.js",
            "lib/xterm-addon-fit.js", "lib/xterm-addon-canvas.js", "main.js"])
        for before, name, after in scripts[:-1]:
            self.assertIn("defer", before + after, name)


class LabPageRouteTests(unittest.TestCase):
    """``/labs/{key}`` serves the same app shell as ``/``, so a bookmarked or
    shared Lab URL — and a page reload while on one — never 404s.  The client
    resolves the key against its own status once signed in; this route only
    has to exist.
    """

    def _get(self, path: str):
        from fastapi.testclient import TestClient
        from mniplab.webserver import create_app

        return TestClient(create_app()).get(path)

    def test_a_lab_key_path_serves_the_same_shell_as_the_root(self) -> None:
        root = self._get('/')
        keyed = self._get('/labs/abc123')

        self.assertEqual(keyed.status_code, 200)
        self.assertEqual(keyed.headers['content-type'], root.headers['content-type'])
        self.assertEqual(keyed.text, root.text)

    def test_an_unrelated_path_under_labs_is_not_matched(self) -> None:
        # Only the one-segment `/labs/{key}` form is a page route; the JSON
        # API's own `/api/labs/{key}/...` routes are untouched by this.
        response = self._get('/labs/abc123/nested')

        self.assertEqual(response.status_code, 404)


class CompositionRootTests(unittest.TestCase):
    """create_app connects the auth layer to the real Terminal registry.

    The AST guard in AuthDependencyDirectionTests proves auth never imports the
    registry.  That leaves the opposite risk unchecked: an app that never wires
    the two together at all, in which case destroying a Session would silently
    leak every Terminal it owned.
    """

    def setUp(self) -> None:
        """Restore whatever closer was registered before this test ran."""
        original_closer = auth._terminal_closer
        self.addCleanup(auth.set_terminal_closer, original_closer)

    def test_create_app_registers_the_registry_as_terminal_closer(self) -> None:
        """create_app should hand auth the real registry's close method."""
        from mniplab.webserver import create_app
        from mniplab.webserver.session import registry

        auth.set_terminal_closer(None)
        create_app()

        # Reads the private attribute deliberately: the wire itself is what is
        # under test, and auth exposes a setter but no getter.
        self.assertEqual(auth._terminal_closer, registry.close_session_terminals)
