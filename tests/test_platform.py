"""Behavior that must agree between Windows and POSIX hosts."""

from hashlib import sha256
from pathlib import Path, PureWindowsPath
from subprocess import PIPE, Popen
from sys import executable
from threading import Event, Thread, Timer

import pytest
from sqlalchemy.dialects import sqlite

from maskyard.models.path import PathType
from maskyard.pcell_cache import generation_lock, identity
from maskyard.web.job_store import revision
from maskyard.web.shared_files import retry_if_in_use


def test_generation_lock_excludes_other_processes(tmp_path: Path) -> None:
    key = identity("test", str(tmp_path))
    script = (
        "import sys\n"
        "from maskyard.pcell_cache import generation_lock\n"
        "with generation_lock(sys.argv[1]):\n"
        "    print('locked', flush=True)\n"
        "    sys.stdin.read()\n"
    )
    acquired = Event()

    def acquire() -> None:
        with generation_lock(key):
            acquired.set()

    with Popen(  # noqa: S603
        [executable, "-c", script, key], stdin=PIPE, stdout=PIPE, text=True
    ) as process:
        assert process.stdout is not None
        assert process.stdout.readline() == "locked\n"
        thread = Thread(target=acquire)
        thread.start()
        assert not acquired.wait(0.3)
        process.communicate()
        thread.join(timeout=10)
    assert acquired.is_set()


def test_generation_lock_is_released_after_an_error(tmp_path: Path) -> None:
    key = identity("error", str(tmp_path))
    for _ in range(2):
        with pytest.raises(LookupError), generation_lock(key):
            raise LookupError


def test_stored_paths_use_forward_slashes() -> None:
    stored = PathType().process_bind_param(
        PureWindowsPath("cells\\mzi.py"),  # ty: ignore[invalid-argument-type]
        sqlite.dialect(),
    )
    assert stored == "cells/mzi.py"


def test_revision_ignores_platform_path_order(tmp_path: Path) -> None:
    # A case-insensitive sort would visit these files in another order.
    names = ("Z.py", "a.py", "a/b.py")
    (tmp_path / "a").mkdir()
    for name in names:
        (tmp_path / name).write_bytes(name.encode())
    digest = sha256()
    for name in ("Z.py", "a/b.py", "a.py"):
        digest.update(name.encode() + b"\0" + sha256(name.encode()).digest())
    assert revision(tmp_path) == digest.hexdigest()


def test_open_files_can_be_replaced_and_deleted(tmp_path: Path) -> None:
    target, update = tmp_path / "index.json", tmp_path / "index.tmp"
    target.write_text("old")
    update.write_text("new")
    for operation in (lambda: update.replace(target), target.unlink):
        reader = target.open()
        Timer(0.1, reader.close).start()
        retry_if_in_use(operation)
    assert not target.exists()
