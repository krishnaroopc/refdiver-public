"""Non-blocking exclusive lock on byte 0 of an open file, on Windows and POSIX.

Shared by the single-instance guard (``single_instance``) and the watch lock
(``desktop_watch``, also taken by ``python -m refdiver watch``). Both open a
lock file with ``os.open`` and keep the descriptor for as long as they own it.

- **Windows**: ``msvcrt.locking(fd, LK_NBLCK, 1)`` on byte 0. The lock belongs
  to the open handle, so a second handle excludes it even inside the same
  process.
- **POSIX**: ``fcntl.flock(fd, LOCK_EX | LOCK_NB)``. A ``flock`` lock belongs
  to the open file description, so a second ``os.open`` of the same file
  (same process or another) is refused too, like on Windows. (``fcntl`` /
  ``lockf`` record locks would not do: they are per process, so two opens in
  one process would both "win".) The lock is advisory: it stops other
  refdiver processes, which all take it, not unrelated programs.

On both systems the OS drops the lock when the descriptor is closed or the
owning process dies, so a lock file left behind is harmless. ``msvcrt`` and
``fcntl`` are imported when a lock is taken, not when this module is
imported, so every module that uses it imports on every platform.

Limit: on network file systems ``flock`` may be emulated or unsupported (on
Linux NFS it becomes a per-process byte-range lock); ``try_lock`` then still
refuses other processes, or raises ``OSError`` when locking is unsupported.
It never reports success for a lock it did not get.
"""

from __future__ import annotations

import errno
import os
import sys

# errno values meaning "someone else holds the lock" (flock gives EWOULDBLOCK,
# which equals EAGAIN on Linux; an fcntl-based emulation may give EACCES).
_HELD_ERRNOS = frozenset({errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES})


def try_lock(fd: int) -> bool:
    """Lock byte 0 of the open file ``fd`` exclusively, without waiting.

    Returns True when this descriptor now holds the lock, False when another
    descriptor (in this or another process) holds it. On Windows any failure
    counts as held, as before; on POSIX an error other than "held" (for
    example locking unsupported on the file system) is raised, never
    reported as success.
    """
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in _HELD_ERRNOS:
            return False
        raise
    return True


def unlock(fd: int) -> None:
    """Release the lock ``try_lock`` took on ``fd``; the caller then closes ``fd``.

    Errors are ignored: closing the descriptor drops the lock anyway.
    """
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return

    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
