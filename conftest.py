"""Keep a developer's env file out of the test suite.

The web server's ``Settings`` reads its env file at class definition, and
``mniplab/tests/conftest.py`` imports the package while it is itself still
loading, so a per-test patch comes too late: whatever ``.env`` holds in the
checkout -- a Multi-Lab scenario, a class roster -- would decide what the
suite sees as the defaults. This file loads first, imports nothing from the
package, and points every reader (``Settings`` and the lab entry points'
``load_lab_environment``) at ``os.devnull`` instead. Shell exports are left
alone: ``MNIPLAB_PRIVATE_NAMESPACES=0 python -m pytest -m integration`` is
a supported way to run the privileged tier.
"""

import os

os.environ["MNIPLAB_ENV_FILE"] = os.devnull

# Each pytest-xdist worker gets its own temporary directory, set here for the
# same reason: ``mniplab.constants`` fixes it, and the Lab directories under
# it, at import. Workers sharing one would see each other's Labs as leaked by
# the test that was running, and allocate each other's Lab keys.
_worker = os.environ.get("PYTEST_XDIST_WORKER")
if _worker:
    _base = os.environ.get("MNIPLAB_TMP_DIR", "/tmp/mniplab")
    os.environ["MNIPLAB_TMP_DIR"] = os.path.join(_base, "xdist", _worker)
