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
