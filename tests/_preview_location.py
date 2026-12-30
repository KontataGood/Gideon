"""Negative preflight only. Neither outcome authorizes opening a database."""

import os
import stat
import sys
from contextlib import ExitStack, contextmanager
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


@contextmanager
def owned_slot(root, directory_id, expected_lock, memory, *, checkpoint=None):
    """Single sequential client per lease. Only a trusted pytest root is accepted."""
    from gideon.core.rule_preview import decode_preview_set

    limit = 8 + 8192
    with ExitStack() as stack:
        if sys.platform == "linux":
            directory = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
            stack.callback(os.close, directory)

            def check_root():
                info = os.fstat(directory)
                if (info.st_dev, info.st_ino) != directory_id or not samestat(info, root.lstat()):
                    raise ValueError("Changed directory")

            def opened(name, flags, mode):
                fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
                return os.fdopen(fd, mode, buffering=0)

            def check(name, stream):
                lock_identity(stream)  # Regular, single-link object.
                if not samestat(os.fstat(stream.fileno()),
                                os.stat(name, dir_fd=directory, follow_symlinks=False)):
                    raise ValueError("Changed object")

            check_root()
            lock = stack.enter_context(opened("preview.lock", os.O_RDWR, "r+b"))
        elif sys.platform == "win32":
            if memory is None:
                pin = make_windows_pin()
                stack.enter_context(pin(root.parent, True, 1))
                stack.enter_context(pin(root, True, 3))

                def inspect(path):
                    with pin(path, False), path.open("rb", buffering=0) as stream:
                        return lock_identity(stream), stream.read(limit + 1)

            lock = stack.enter_context((root / "preview.lock").open("r+b", buffering=0))
        else:
            raise RuntimeError("Unsupported test host")
        acquire_once(lock, expected_lock)

        def verify():
            if lock.closed or lock_identity(lock) != expected_lock:
                raise PermissionError("Inactive lease")
            if sys.platform == "linux":
                check_root()
                check("preview.lock", lock)

        class Slot:
            def read(self):
                verify()
                if sys.platform == "linux":
                    with opened("preview.bin", os.O_RDONLY, "rb") as source:
                        check("preview.bin", source)
                        data = source.read(limit + 1)
                        if len(data) != os.fstat(source.fileno()).st_size:
                            raise ValueError("Incomplete record")
                elif memory is None:
                    _, data = inspect(root / "preview.bin")
                else:
                    data = bytes(memory).rstrip(b"\0")
                if not 8 < len(data) <= limit:
                    raise ValueError("Invalid record")
                decode_preview_set(data[8:])
                return int.from_bytes(data[:8], "big"), data[8:]

            def compare_exchange(self, expected, replacement):
                if self.read() != expected:
                    return False
                if memory is None:
                    self.require_clean_stage()
                revision, raw = replacement
                if type(revision) is not int or revision != expected[0] + 1:
                    raise ValueError("Invalid revision")
                decode_preview_set(raw)
                data = revision.to_bytes(8, "big") + raw
                if sys.platform == "linux":
                    with opened("pending.bin", os.O_WRONLY | os.O_CREAT | os.O_EXCL, "wb") as out:
                        if out.write(data) != len(data):
                            raise OSError("Incomplete record")
                        if self.read() != expected:
                            return False
                        check("pending.bin", out)
                        verify()
                        if checkpoint:
                            checkpoint("before")
                        os.replace("pending.bin", "preview.bin",
                                   src_dir_fd=directory, dst_dir_fd=directory)
                elif memory is None:
                    target, pending = root / "preview.bin", root / "pending.bin"
                    before = inspect(target)
                    with pending.open("xb") as out:
                        if out.write(data) != len(data):
                            raise OSError("Incomplete record")
                        staged = lock_identity(out), data
                    if (self.read() != expected or inspect(target) != before
                            or inspect(pending) != staged):
                        return False
                    verify()
                    if checkpoint:
                        checkpoint("before")
                    pending.replace(target)
                    if inspect(target) != staged:
                        raise OSError("Unconfirmed replacement")
                else:
                    memory[:] = data.ljust(limit, b"\0")
                if checkpoint:
                    checkpoint("after")
                return True

            def require_clean_stage(self):
                verify()
                try:
                    if sys.platform == "linux":
                        os.stat("pending.bin", dir_fd=directory, follow_symlinks=False)
                    else:
                        (root / "pending.bin").lstat()
                except FileNotFoundError:
                    return
                raise FileExistsError("Unresolved candidate")

        yield Slot()


def commit_under_lease(args, raw, channel):
    from gideon.core.preview_repository import StoredPreviews

    with channel, owned_slot(*args) as slot:
        for stage in (b"held", b"committed"):
            channel.send_bytes(stage)
            if not channel.poll(15) or channel.recv_bytes(8) != b"next":
                raise RuntimeError("Missing fixture acknowledgement")
            if stage == b"held":
                StoredPreviews(slot).replace(raw, expected_revision=0)


def expect_busy_owner(root, expected):
    """Spawn target: try the known lock once, never touch the data file."""
    import errno

    with (root / "preview.lock").open("r+b", buffering=0) as stream:
        try:
            acquire_once(stream, expected)
        except OSError as error:
            if error.errno in (errno.EACCES, errno.EAGAIN):
                return
            raise
        raise AssertionError("Concurrent owner admitted")


def make_windows_pin():
    import ctypes as c
    from ctypes import wintypes as w
    from contextlib import contextmanager

    kernel = c.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE)
    create.restype = w.HANDLE
    info = kernel.GetFileInformationByHandleEx
    info.argtypes = (w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
    info.restype = w.BOOL
    close = kernel.CloseHandle
    close.argtypes = (w.HANDLE,)
    close.restype = w.BOOL

    @contextmanager
    def pin(path, directory, share=1):
        # GENERIC_READ, default FILE_SHARE_READ, OPEN_EXISTING, OPEN_REPARSE_POINT.
        flags = 0x00200000 | (0x02000000 if directory else 0)  # BACKUP_SEMANTICS
        handle = create(str(path), 0x80000000, share, None, 3, flags, None)
        if handle == w.HANDLE(-1).value:
            raise c.WinError(c.get_last_error())
        try:
            attributes = (w.DWORD * 2)()  # FileAttributeTagInfo
            if not info(handle, 9, attributes, c.sizeof(attributes)):
                raise c.WinError(c.get_last_error())
            if attributes[0] & 0x400:
                raise ValueError("Reparse point")
            if bool(attributes[0] & 0x10) != directory:
                raise ValueError("Unexpected object")
            yield
        finally:
            if not close(handle):
                raise c.WinError(c.get_last_error())

    return pin


def exit_at_replace(args, raw, cut):
    from gideon.core.preview_repository import StoredPreviews

    def checkpoint(stage):
        if stage == cut:
            os._exit(23)  # Only this spawned fixture owner, before any CAS reply.

    with owned_slot(*args, checkpoint=checkpoint) as slot:
        StoredPreviews(slot).replace(raw, expected_revision=0)
    raise AssertionError("Crash boundary missed")
