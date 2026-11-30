import errno
import os
from contextlib import contextmanager
from pathlib import Path


class RunAlreadyActive(RuntimeError):
    pass


@contextmanager
def exclusive_run(lock_path):
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            if path.stat().st_size == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)

            def acquire():
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(
                    handle.fileno(),
                    fcntl.LOCK_EX | fcntl.LOCK_NB,
                )

            def release():
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

        try:
            acquire()
        except OSError as exc:
            if (
                exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)
                or getattr(exc, "winerror", None) == 33
            ):
                raise RunAlreadyActive(
                    "Another repricing run is already active."
                ) from exc
            raise

        try:
            yield
        finally:
            release()