"""Coordinate PCell generation between worker processes."""

from __future__ import annotations

import sys
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from pickle import PicklingError, dumps
from tempfile import gettempdir
from typing import TYPE_CHECKING

if sys.platform == "win32":
    from msvcrt import LK_NBLCK, LK_UNLCK, locking
    from time import sleep
else:
    from fcntl import LOCK_EX, LOCK_UN, flock

if TYPE_CHECKING:
    from collections.abc import Generator
    from io import BufferedRandom

    from sqlalchemy.engine import Engine

_LOCK_DIRECTORY = Path(gettempdir()) / "maskyard-pcell-locks"


def serialize_hashkey(key: object) -> bytes:
    """Encode a normalized PCell key with a version byte and a pickle payload.

    Args:
        key: Picklable cache key to store or compare.

    Returns:
        The versioned key bytes.

    Raises:
        TypeError: If the key cannot be pickled.
    """
    try:
        return b"\x01" + dumps(key, protocol=5)
    except (AttributeError, PicklingError, TypeError) as error:
        raise TypeError(
            "PCell parameters must be picklable for process-wide caching"
        ) from error


def identity(*parts: str) -> str:
    """Hash length-prefixed strings to identify a PCell or registration lock."""
    digest = sha256()
    for part in parts:
        value = part.encode()
        digest.update(len(value).to_bytes(8, "big"))
        digest.update(value)
    return digest.hexdigest()


def _lock(lock_file: BufferedRandom) -> None:
    """Wait for an exclusive lock on an open file."""
    if sys.platform == "win32":
        # The blocking mode gives up after ten seconds, so poll instead.
        lock_file.seek(0)
        while True:
            try:
                locking(lock_file.fileno(), LK_NBLCK, 1)
            except PermissionError:
                sleep(0.01)
            else:
                return
    else:
        flock(lock_file, LOCK_EX)


def _unlock(lock_file: BufferedRandom) -> None:
    """Release a lock taken by `_lock`."""
    if sys.platform == "win32":
        lock_file.seek(0)
        locking(lock_file.fileno(), LK_UNLCK, 1)
    else:
        flock(lock_file, LOCK_UN)


@contextmanager
def generation_lock(key: str, engine: Engine | None = None) -> Generator[None]:
    """Hold an exclusive lock while checking and generating one cache entry.

    Args:
        key: Digest identifying the cache entry or PCell registration.
        engine: PostgreSQL coordinates workers across hosts when configured.

    Yields:
        None while the exclusive lock is held.
    """
    if engine is not None and engine.dialect.name == "postgresql":
        from sqlalchemy import text

        # Use an independent transaction so PCell commits never release the lock.
        lock_id = int.from_bytes(bytes.fromhex(key[:16]), signed=True)
        with engine.connect() as connection:
            connection.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id}
            )
            yield
        return
    _LOCK_DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (_LOCK_DIRECTORY / f"{key}.lock").open("a+b") as lock_file:
        _lock(lock_file)
        try:
            yield
        finally:
            _unlock(lock_file)
