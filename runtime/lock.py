"""Per-job flock (план §3): scheduled-прогон и `orc run` одного job не пересекаются.

Kernel сам сбрасывает лок при краше процесса — не заклинивает.
"""

from __future__ import annotations

import errno
import fcntl
import os
from contextlib import contextmanager


@contextmanager
def job_lock(lock_dir: str, name: str):
    os.makedirs(lock_dir, exist_ok=True)
    path = os.path.join(lock_dir, f"{name}.lock")
    f = open(path, "w")
    try:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EACCES):
                raise RuntimeError(f"job {name!r} уже исполняется (lock занят)") from e
            raise
        yield
    finally:
        try:
            fcntl.flock(f, fcntl.LOCK_UN)
        finally:
            f.close()
