"""Windows-only synthetic containment. No provider or user command."""
import ctypes as c
import os
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from time import monotonic, sleep

P, D, S = c.c_void_p, c.c_uint32, c.c_size_t


class _Limits(c.Structure):
    # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    _fields_ = [("times", c.c_int64 * 2), ("flags", D), ("working", S * 2),
                ("active", D), ("affinity", S), ("priority", D), ("schedule", D),
                ("io", c.c_uint64 * 6), ("memory", S * 4)]


class _Startup(c.Structure):
    # STARTUPINFOEXW
    _fields_ = [("cb", D), ("names", P * 3), ("geometry", D * 7),
                ("flags", D), ("show", c.c_uint16), ("reserved", c.c_uint16),
                ("data", P), ("stdin", P), ("stdout", P), ("stderr", P),
                ("attributes", P)]


class _Process(c.Structure):
    _fields_ = [("process", P), ("thread", P), ("pid", D), ("tid", D)]


def _kernel():
    k = c.WinDLL("kernel32", use_last_error=True)
    for name, result, args in [
        ("CreateJobObjectW", P, [P, P]),
        ("SetInformationJobObject", D, [P, D, P, D]),
        ("InitializeProcThreadAttributeList", D, [P, D, D, P]),
        ("UpdateProcThreadAttribute", D, [P, D, S, P, S, P, P]),
        ("DeleteProcThreadAttributeList", None, [P]),
        ("CreateProcessW", D, [c.c_wchar_p, P, P, P, D, D, P, P, P, P]),
        ("IsProcessInJob", D, [P, P, P]),
    ]:
        fn = getattr(k, name)
        fn.restype, fn.argtypes = result, args
    return k


def _check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


@contextmanager
def _guard(api):
    with ExitStack() as owned:
        job = api.create()
        lease = ExitStack()
        lease.callback(api.close, job)
        owned.callback(lease.close)
        api.configure(job)
        child = api.spawn(job, owned)
        if not api.member(child, job):
            raise RuntimeError("Missing worker containment")
        yield child, lease.close


class _Windows:
    def __init__(self):
        import _winapi
        self.win = _winapi
        self.k = _kernel()
        self.close = _winapi.CloseHandle

    def create(self):
        job = self.k.CreateJobObjectW(None, None)
        _check(job)
        return job

    def configure(self, job):
        limits = _Limits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        _check(self.k.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits)))

    def member(self, child, job):
        found = D()
        _check(self.k.IsProcessInJob(child, job, c.byref(found)))
        return bool(found.value)

    def _reap(self, child):
        if self.win.WaitForSingleObject(child, 500) == 258:
            self.win.TerminateProcess(child, 98)
            if self.win.WaitForSingleObject(child, 2000) != 0:
                raise RuntimeError("Synthetic exit unconfirmed")

    def spawn(self, job, owned, *, supervisor=None):
        import msvcrt
        with ExitStack() as temp:
            reader, writer = os.pipe()
            temp.callback(os.close, reader)
            self.input = owned.enter_context(os.fdopen(writer, "wb", buffering=0))
            output, sender = os.pipe()
            temp.callback(os.close, sender)
            self.output = owned.enter_context(os.fdopen(output, "rb", buffering=0))
            handles = (P * 2)(msvcrt.get_osfhandle(reader), msvcrt.get_osfhandle(sender))
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            size = S()
            init = self.k.InitializeProcThreadAttributeList
            init(None, 2, 0, c.byref(size))
            if c.get_last_error() != 122 or not size.value:
                raise RuntimeError("Attribute sizing failed")
            attrs = c.create_string_buffer(size.value)
            _check(init(attrs, 2, 0, c.byref(size)))
            temp.callback(self.k.DeleteProcThreadAttributeList, attrs)
            jobs = (P * 1)(job)
            # HANDLE_LIST and JOB_LIST are applied at creation. No breakaway.
            for key, values in [(0x20002, handles), (0x2000D, jobs)]:
                _check(self.k.UpdateProcThreadAttribute(
                    attrs, 0, key, values, c.sizeof(values), None, None))
            si = _Startup(cb=c.sizeof(_Startup), flags=0x100, stdin=handles[0],
                          stdout=handles[1], stderr=handles[1], attributes=c.addressof(attrs))
            info = _Process()
            worker = Path(__file__).with_name("_synthetic_worker.py").resolve()
            args = [sys.executable, "-I", "-S", str(worker)]
            if supervisor is None:
                args.append("--job-probe")
            elif supervisor.offline_sdk:
                args.append("--offline-sdk")
            cmd = c.create_unicode_buffer(subprocess.list2cmdline(args))
            env = c.create_unicode_buffer("SystemRoot=" + os.environ["SystemRoot"] + "\0")
            _check(self.k.CreateProcessW(sys.executable, cmd, None, None, True,
                                         0x08080400, env, None, c.byref(si), c.byref(info)))
            if supervisor is not None:
                # Transfer before temporary handle cleanup can fail.
                supervisor._attach(info.process)
                temp.callback(self.close, info.thread)
                return info.process
            owned.callback(self.close, info.process)
            owned.callback(self._reap, info.process)
            owned.callback(self.input.close)
            temp.callback(self.close, info.thread)
            return info.process


def probe(*, drop_job: bool):
    """Single-threaded Windows CI only. Hold the writer open during Job loss."""
    import msvcrt
    api = _Windows()
    with _guard(api) as (child, release):
        frame = b"v2 stall " + b"a" * 32 + b" " + b"b" * 16 + b"\n"
        if api.input.write(frame) != len(frame):
            raise RuntimeError("Short probe write")
        deadline = monotonic() + 3
        pipe = msvcrt.get_osfhandle(api.output.fileno())
        while not api.win.PeekNamedPipe(pipe, 0)[0]:
            if monotonic() >= deadline:
                raise TimeoutError("Worker readiness")
            sleep(0.01)
        if api.output.read(1) != b"R" or api.win.WaitForSingleObject(child, 0) != 258:
            raise RuntimeError("Worker not ready")
        if drop_job:
            release()
        else:
            api.input.close()
        if api.win.WaitForSingleObject(child, 2000) != 0:
            raise TimeoutError("Worker exit")
        return api.win.GetExitCodeProcess(child)


class _JobChild:
    """One supervisor, then at most one retained owner. Never reopen by PID."""

    def __init__(self, *, offline_sdk=False):
        self.offline_sdk = offline_sdk
        self.api = _Windows()
        self.job = self.process = self.returncode = None
        self._started = False

    @property
    def attached(self):
        return self.process is not None or self.returncode is not None

    def _attach(self, process):
        self.process = process
        self.stdin, self.stdout = self.api.input, self.api.output

    def start(self):
        if self._started:
            raise RuntimeError("Single-use Job")
        self._started = True
        with ExitStack() as rollback:
            self.job = self.api.create()
            rollback.callback(self.api.close, self.job)
            self.api.configure(self.job)
            try:
                self.api.spawn(self.job, rollback, supervisor=self)
            finally:
                if self.process is not None:
                    # Supervisor owns the streams and both handles from here.
                    rollback.pop_all()
        return self.api.member(self.process, self.job)

    def wait(self, timeout):
        if self.returncode is None:
            result = self.api.win.WaitForSingleObject(self.process, int(timeout * 1000))
            if result == 258:
                raise subprocess.TimeoutExpired("synthetic", timeout)
            if result != 0:
                raise OSError("Unknown worker wait status")
            self.returncode = self.api.win.GetExitCodeProcess(self.process)
        # A partial close retries only the handle that is still owned.
        if self.process is not None:
            self.api.close(self.process)
            self.process = None
        if self.job is not None:
            self.api.close(self.job)
            self.job = None
        return self.returncode

    def poll(self):
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def terminate(self):
        if self.returncode is None:
            self.api.win.TerminateProcess(self.process, 98)

    kill = terminate
