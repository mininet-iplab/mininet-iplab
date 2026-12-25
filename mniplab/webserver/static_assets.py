"""The Web UI's static files, served under an address that names their version.

A page refers to its assets under ``/static-v/<version>/``, where the version
changes whenever any static file does.  A browser can then keep every asset
for good: an edited file is asked for at a new address on the next page load,
with no build step and no server restart.
"""

import hashlib
import json
import os
from pathlib import Path

from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.types import Scope

STATIC_DIR = Path(__file__).parent / "static"
VERSIONED_PREFIX = "/static-v"

_MODULE_SCRIPT = '<script type="module"'


class VersionedStaticFiles(StaticFiles):
    """Serve the files of one directory at ``/static-v/{version}``, and the pages naming them.

    Mount it at a path with a ``version`` parameter.  Any version serves the
    file as it is now, so a page opened before an edit keeps working; only
    the file its own version describes is ``immutable``.
    """

    def __init__(self, directory: Path) -> None:
        """Take the first version of the files in *directory*.

        Args:
            directory: The directory holding the pages and their assets.
        """
        super().__init__(directory=directory, check_dir=False)
        # Resolved, to match the path StaticFiles resolves a request to.
        self._root = os.path.realpath(directory)
        self._read_version()

    def _read_version(self) -> str:
        """Read every file's size and time, and return the version they make."""
        files: dict[str, tuple[int, int]] = {}
        for folder, _, names in os.walk(self._root):
            for name in names:
                path = os.path.join(folder, name)
                try:
                    stat = os.stat(path)
                except FileNotFoundError:
                    # An editor replaced it between the listing and here.
                    continue
                files[path] = (stat.st_size, stat.st_mtime_ns)
        described = [(os.path.relpath(path, self._root), *files[path]) for path in sorted(files)]
        self._files = files
        self._version = hashlib.sha256(json.dumps(described).encode()).hexdigest()[:16]
        return self._version

    def page(self, name: str) -> HTMLResponse:
        """Return an HTML page that names its assets under the current version.

        Args:
            name: The page's file name in the static directory.

        Returns:
            The page, which the browser must ask for again on every load.
        """
        base = f"{VERSIONED_PREFIX}/{self._read_version()}/"
        html = Path(self._root, name).read_text(encoding="utf-8")
        html = html.replace("/static/", base)
        # A module imported by its plain address is the page's own instance,
        # not a second copy with empty state.
        import_map = json.dumps({"imports": {"/static/": base}})
        html = html.replace(
            _MODULE_SCRIPT, f'<script type="importmap">{import_map}</script>\n    {_MODULE_SCRIPT}', 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    def file_response(
        self, full_path: "os.PathLike[str] | str", stat_result: os.stat_result, scope: Scope,
        status_code: int = 200,
    ) -> Response:
        """Serve one file, ``immutable`` only when the requested version describes it.

        Args:
            full_path: The file, resolved inside the static directory.
            stat_result: The file's size and time as it is being served.
            scope: The request, whose path parameters carry the version.
            status_code: The status to answer with.

        Returns:
            The file, or a 304 when the browser already holds it.
        """
        response = super().file_response(full_path, stat_result, scope, status_code)
        served = (stat_result.st_size, stat_result.st_mtime_ns)
        current = (scope["path_params"]["version"] == self._version
                   and self._files.get(os.fspath(full_path)) == served)
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if current else "no-cache")
        return response
