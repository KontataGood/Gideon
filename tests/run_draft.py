"""Private offline preview. Forward only a pipe and the two documented flags."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


NAME = "gideon_preview_demo-2.0.0.dev1-py3-none-any.whl"
DIGEST = "75343d59810bf6d48e35dc013212a2458322db1e2911eddc4128079da87df45f"


def _preview(work, data, args):
    home = work / "venv"
    home.mkdir()
    wheel = work / NAME
    with wheel.open("xb") as stream:
        stream.write(data)
    python = home / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
    env.update(PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
               PIP_NO_CACHE_DIR="1", TMPDIR=str(work), TEMP=str(work), TMP=str(work))

    def run(*command, exe=python, preview=False):
        return subprocess.run(
            [str(exe), "-I", "-B", "-X", "utf8", *command], cwd=work, env=env,
            stdin=sys.stdin if preview else subprocess.DEVNULL,
            capture_output=True, check=not preview, timeout=60,
        )

    run("-S", "-m", "venv", str(home), exe=sys.executable)
    clean = (
        "import sys, importlib.util as u, importlib.metadata as m; "
        "sys.exit(sys.prefix == sys.base_prefix or u.find_spec('gideon') is not None "
        "or any(d.name != 'pip' for d in m.distributions()))"
    )
    run("-c", clean)
    run("-m", "pip", "install", "--no-index", "--no-deps", "--no-compile", str(wheel))
    try:
        result = run("-m", "gideon.preview_stdin", *args, preview=True)
    finally:
        run("-m", "pip", "uninstall", "-y", "gideon-preview-demo")
    run("-c", clean)
    return result


def main():
    args = sys.argv[1:]
    machine = "--json" in args

    def fail(code):
        status = {1: "environment_error", 2: "rejected", 3: "timeout"}[code]
        if machine:
            print(json.dumps({"version": 1, "status": status}))
        else:
            print(status, file=sys.stderr)
        return code

    try:
        if (len(set(args)) != len(args) or not set(args) <= {"--single", "--json"}
                or sys.stdin is None or sys.stdin.isatty()):
            return fail(2)
        if (sys.version_info[:2] != (3, 12) or not sys.flags.isolated or not sys.flags.no_site
                or "VIRTUAL_ENV" in os.environ or "CONDA_PREFIX" in os.environ):
            return fail(1)
        with Path(__file__).with_name(NAME).open("rb") as stream:
            data = stream.read(65537)
        if len(data) > 65536 or hashlib.sha256(data).hexdigest() != DIGEST:
            return fail(1)
        with tempfile.TemporaryDirectory(prefix="draft-") as directory:
            result = _preview(Path(directory), data, args)
    except (OSError, ValueError, subprocess.SubprocessError):
        return fail(1)
    if result.returncode in (2, 3):
        return fail(result.returncode)
    if result.returncode or result.stderr or not result.stdout:
        return fail(1)
    sys.stdout.buffer.write(result.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
