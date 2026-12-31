# SPDX-License-Identifier: GPL-3.0-or-later
"""wLib's own code does not know of the remote worker, which extends it."""

import inspect
import ast
import subprocess
import sys
from pathlib import Path

from core.api import Api
from core.remote.api import RemoteApi

ROOT = Path(__file__).resolve().parent.parent

# The worker's own files outside core/remote/ and worker/.
WORKER_FILES = {
    "core/api_mixins/remote_work.py",
    "core/api_mixins/remote_worker.py",
    "core/downloads/nas.py",
}
# Not a method, so it cannot carry @override.
EXTENDED_VALUES = {"_CANCELLABLE_INSTALL_STAGES"}


def imported_modules(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def test_wlib_does_not_import_the_worker():
    worker = {name.removesuffix(".py").replace("/", ".") for name in WORKER_FILES}
    wrong: list[str] = []
    for path in sorted((ROOT / "core").rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        if name in WORKER_FILES or name.startswith("core/remote/"):
            continue
        wrong.extend(
            f"{name}: {module}"
            for module in imported_modules(path)
            if module in worker
            or module.split(".")[0] == "worker"
            or (module + ".").startswith("core.remote.")
        )
    assert wrong == []


def test_the_worker_marks_each_method_it_extends():
    own = {name for cls in Api.__mro__ for name in vars(cls)}
    unmarked = [
        f"{cls.__name__}.{name}"
        for cls in RemoteApi.__mro__
        if cls not in Api.__mro__
        for name, value in vars(cls).items()
        if not (name.startswith("__") and name.endswith("__"))
        and name in own
        and name not in EXTENDED_VALUES
        and not getattr(value, "__override__", False)
    ]
    assert unmarked == []


def test_wlib_starts_without_the_worker(tmp_path):
    script = """
import sys
from core.api import Api
from core.file_worker import FileWorker, file_worker

api = Api()
assert api.get_games() == []
assert api.get_download_queue()["success"]
assert type(file_worker()) is FileWorker
assert not [name for name in sys.modules if name.startswith("core.remote")]
"""
    import os

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={**os.environ, "WLIB_DATA_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_every_install_option_reaches_the_worker():
    """A new option of install_archive() goes to the worker, or is listed as one
    that means something on this device only."""
    from core.archive_install import install_archive
    from core.remote import installs
    from worker import jobs

    options = set(inspect.signature(install_archive).parameters) - {"archive_path"}
    assert options == jobs._INSTALL_ARGS | installs._LOCAL_ARGS
