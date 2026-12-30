"""Negative preflight only. Neither outcome authorizes opening a database."""

import stat
from os.path import samestat
from enum import Enum


class Location(Enum):
    DENIED = "denied"
    UNVERIFIED = "unverified"


def _plain_directory(info):
    return (stat.S_ISDIR(info.st_mode) and info.st_ino != 0
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def new_preflight(tmp_path):
    """Only the fixture supplies the trusted parent. Never accept a caller's root."""
    directory = tmp_path / "preview-zone"
    directory.mkdir(mode=0o700, exist_ok=False)
    initial = directory.lstat()

    def inspect(name):
        if type(name) is not str or name != "preview.sqlite":
            return Location.DENIED
        try:
            current = directory.lstat()
            if (not _plain_directory(initial) or not _plain_directory(current)
                    or not samestat(initial, current) or any(directory.iterdir())):
                return Location.DENIED
        except OSError:
            return Location.DENIED
        return Location.UNVERIFIED

    return inspect


def lock_identity(stream):
    from os import fstat

    info = fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or not info.st_ino or info.st_nlink != 1:
        raise ValueError("Invalid lock object")
    return info.st_dev, info.st_ino


def acquire_once(stream, expected):
    """One attempt on an existing fixture file. Keep the stream open while owning it."""
    import sys

    if lock_identity(stream) != expected:
        raise ValueError("Changed lock object")
    if sys.platform == "win32":
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    elif sys.platform == "linux":
        import fcntl
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        raise RuntimeError("Unsupported lock fixture")


def hold_preview_lock(root, expected, channel):
    with channel, (root / "preview.lock").open("r+b", buffering=0) as stream:
        acquire_once(stream, expected)
        channel.send_bytes(b"held")
        if not channel.poll(15) or channel.recv_bytes(8) != b"close":
            raise RuntimeError("Fixture control lost")
