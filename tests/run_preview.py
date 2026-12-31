"""Run only the reviewed demo wheel in a disposable CPython 3.12 venv."""

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile


NAME = "gideon_preview_demo-2.0.0.dev0-py3-none-any.whl"
DIGEST = "3cf9f678046261e4ce0898c9ad29dfefa0199e22d51e3a13d5455d4be5024b46"


class InvalidWheel(Exception):
    pass


def _run_demo(work, data):
    if len(data) > 65536 or hashlib.sha256(data).hexdigest() != DIGEST:
        raise InvalidWheel
    home = work / "venv"
    home.mkdir()  # Never adopt an existing environment, even an empty one.
    wheel = work / NAME
    with wheel.open("xb") as stream:
        stream.write(data)
    python = home / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
    env.update(PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
               PIP_NO_CACHE_DIR="1", TMPDIR=str(work), TEMP=str(work), TMP=str(work))

    def run(*args, exe=python):
        result = subprocess.run(
            [str(exe), "-I", "-B", "-X", "utf8", *args], cwd=work, env=env, check=True,
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60,
        )
        return result.stdout

    run("-S", "-m", "venv", str(home), exe=sys.executable)
    clean = (
        "import sys, importlib.util as u, importlib.metadata as m; "
        "sys.exit(sys.prefix == sys.base_prefix or u.find_spec('gideon') is not None "
        "or any(d.name != 'pip' for d in m.distributions()))"
    )
    run("-c", clean)
    run("-m", "pip", "install", "--no-index", "--no-deps", "--no-compile", str(wheel))
    try:
        for mode, args in (("demo", ()), ("demo", ("--apply",)), ("undo", ()),
                           ("schedule", ()), ("schedule", ("--compare",))):
            print(run("-m", f"gideon.preview_{mode}", *args), end="")
    finally:
        run("-m", "pip", "uninstall", "-y", "gideon-preview-demo")
    run("-c", clean)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    if (sys.version_info[:2] != (3, 12) or not sys.flags.isolated or not sys.flags.no_site
            or len(sys.argv) != 1 or "VIRTUAL_ENV" in os.environ or "CONDA_PREFIX" in os.environ):
        print("Нужен Python 3.12 вне окружения: python -I -S -B run_preview.py")
        return 2
    try:
        with Path(__file__).with_name(NAME).open("rb") as source:
            data = source.read(65537)
        with tempfile.TemporaryDirectory(prefix="preview-") as directory:
            _run_demo(Path(directory), data)
    except InvalidWheel:
        print("Контрольная сумма не совпала. Установка отменена.")
        return 2
    except (OSError, subprocess.SubprocessError, UnicodeError):
        print("Проверка не завершена. Удаление временного окружения не подтверждено.")
        return 1
    print("Временное окружение удалено.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
