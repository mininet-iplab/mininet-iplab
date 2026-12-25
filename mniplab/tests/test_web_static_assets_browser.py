"""How a real browser loads, keeps and refreshes the Web UI's static files."""

import contextlib
import shutil
import tempfile
from pathlib import Path
from typing import Iterator
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from starlette.types import ASGIApp, Receive, Scope, Send

from mniplab.tests.browser import LiveServerCase, Page
from mniplab.webserver import STATIC_DIR, create_app

pytestmark = pytest.mark.browser_workspace


class StaticAssetsBrowserTests(LiveServerCase):
    """Serve an editable copy of the static files, and record what reaches the server."""

    static: Path
    requested: list[str]

    @classmethod
    def setUpClass(cls) -> None:
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        cls.static = Path(folder.name) / "static"
        shutil.copytree(STATIC_DIR, cls.static)
        cls.requested = []

        class Recorder:
            """Note the path of every HTTP request the server receives."""

            def __init__(self, app: ASGIApp) -> None:
                self.app = app

            async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
                if scope["type"] == "http":
                    cls.requested.append(scope["path"])
                await self.app(scope, receive, send)

        def recorded_app() -> FastAPI:
            app = create_app()
            app.add_middleware(Recorder)
            return app

        with patch("mniplab.webserver.STATIC_DIR", cls.static), \
                patch("mniplab.tests.browser.create_app", recorded_app):
            super().setUpClass()

    def _static_requests(self) -> list[str]:
        """The static files asked of the server since the record was last cleared."""
        return [path for path in self.requested if path.startswith("/static")]

    @contextlib.contextmanager
    def _no_errors(self, page: Page) -> Iterator[None]:
        """Fail if *page* reports a console or page error inside the block."""
        errors: list[str] = []
        page.on("console", lambda message: errors.append(message.text)
                if message.type == "error" else None)
        page.on("pageerror", lambda error: errors.append(str(error)))
        yield
        self.assertEqual(errors, [])

    def test_a_reload_asks_the_server_for_no_static_file(self) -> None:
        with self.signed_in_page() as page:
            page.wait_for_load_state("networkidle")
            self.assertGreater(len(self._static_requests()), 50)
            self.requested.clear()

            page.reload(wait_until="networkidle")
            page.wait_for_selector("#app:not(.hidden)")

            self.assertIn("/", self.requested)
            self.assertEqual(self._static_requests(), [])

    def test_a_normal_reload_shows_an_edit(self) -> None:
        with self.signed_in_page() as page:
            module = self.static / "js/state/app-state.js"
            original = module.read_text()
            self.addCleanup(module.write_text, original)
            module.write_text(original + "\nwindow.__editedModule = true;\n")

            page.reload()

            page.wait_for_function("() => window.__editedModule === true")

    def test_a_plain_import_is_the_module_the_page_uses(self) -> None:
        with self.signed_in_page() as page:
            shared = page.evaluate("""async () => {
                const main = document.querySelector('script[type="module"][src]').src;
                const own = await import(new URL('./state/app-state.js', main).href);
                const plain = await import('/static/js/state/app-state.js');
                return { same: own === plain, versioned: main.includes('/static-v/'),
                         connected: plain.appState.labsWs?.readyState === 1 };
            }""")

            self.assertEqual(shared, {"same": True, "versioned": True, "connected": True})

    def test_every_page_loads_without_errors(self) -> None:
        with self.signed_in_page() as page:
            for path, ready in (
                ("/", "#app:not(.hidden)"),
                ("/labs/abc123", "#app:not(.hidden)"),
                ("/authoring", "#canvas-region"),
                ("/guide", "#guide-status"),
                ("/terminal", "#app:not(.hidden)"),
            ):
                with self.subTest(path=path), self._no_errors(page):
                    page.goto(self.base_url + path, wait_until="networkidle")
                    page.wait_for_selector(ready, state="attached")
                    self.assertFalse([asked for asked in self.requested
                                      if asked.startswith("/static/")])
