"""Access cache files that other threads and processes may be using."""

from __future__ import annotations

import sys
from time import sleep
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

_RETRY_DELAYS = (0.001, 0.005, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0)


def retry_if_in_use[T](operation: Callable[[], T]) -> T:
    """Run a file operation, waiting for other users of the file on Windows.

    Windows refuses to replace or delete a file while it is open elsewhere, and to
    open a file while it is being replaced. POSIX systems allow both.

    Args:
        operation: Operation that is safe to repeat after it fails.

    Returns:
        The result of the operation.

    Raises:
        PermissionError: If the file is still unavailable after about two seconds.
    """
    if sys.platform == "win32":
        for delay in _RETRY_DELAYS:
            try:
                return operation()
            except PermissionError:
                sleep(delay)
    return operation()
