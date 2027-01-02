"""Build #205 from explicit, LF-normalized sources. No git or installed packages."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZipInfo

PIN = "996e2d9344a88ad92aeac04c31fc80bc1e1da0af"
SOURCES = """
gideon/ai/isolation.py
gideon/ai/_linux_guard.py
gideon/ai/_windows_job.py
gideon/ai/tool_call.py
gideon/ai/context.py
gideon/ai/transport.py
gideon/core/assistant.py
gideon/core/agent.py
gideon/core/request_router.py
gideon/core/request_queue.py
gideon/core/request_control.py
gideon/core/diagnostics.py
gideon/core/outcome.py
gideon/core/event_bus.py
gideon/core/event.py
gideon/core/event_type.py
gideon/core/rule_preview.py
gideon/tools/limits.py
gideon/tools/registry.py
gideon/tools/executor.py
gideon/tools/base.py
gideon/permissions.py
gideon/config/timeouts.py
tests/marker_demo.py
tests/_marker_plan.py
tests/_grant_model.py
tests/_native_grant.py
gideon/journal.py
""".split()

# Import-only substitutes. Builtin placeholders are discarded by MarkerRegistry.
SHELLS = {
    "ai/factory": "AIFactory", "ai/manager": "AIManager",
    "config/manager": "ConfigManager", "ai/async_transport": "OfflineProbe",
    "tools/builtin/calculator": "CalculatorTool", "tools/builtin/process": "ProcessTool",
    "tools/builtin/open_application": "OpenApplicationTool", "tools/builtin/open_url": "OpenUrlTool",
}

RUN = """import sys
from pathlib import Path

if not (sys.version_info[:2] == (3, 12) and sys.flags.isolated and sys.flags.no_site
        and sys.dont_write_bytecode):
    raise SystemExit("Use Python 3.12 with -I -S -B")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import runpy
runpy.run_module("tests.marker_demo", run_name="__main__")
"""

README = """Gideon #205. Только имитация, без модели и реальных действий.
Распакуйте целиком в пустую папку и откройте в ней терминал.
Windows   py -3.12 -I -S -B run_demo.py
Linux     python3.12 -I -S -B run_demo.py
Нужен CPython 3.12. Никаких установок. Используйте только свой ввод.
Введите demo note (mark) или demo star (flag) и нажмите Enter.
Проверьте план. За пять секунд введите yes или no и нажмите Enter.
Любая другая команда требует нового запуска. Один эффект только в памяти.
Не передавайте ввод из чужого файла или программы. Вторая строка может
подтвердить план. После выхода папку можно удалить. Защищённый дочерний
процесс использует собственный временный каталог.
Исходники демо неизменны. Модули провайдеров, платформ, конфигурации,
штатного worker и встроенных инструментов заменены заглушками.
"""


def build():
    root = Path(__file__).resolve().parents[1]
    files = {name: (root / name).read_bytes().replace(b"\r\n", b"\n") for name in SOURCES}
    # Reconstruct the exact #205 source for the historical ZIP only. Its factory
    # is a non-executable stub. Reject any drift against the original archive below.
    source = "gideon/core/assistant.py"
    files[source] = files[source].replace(
        b"        AIFactory.preflight(self.config, section, provider, model, queued, strict, ai)\n", b"", 1
    )
    source = "gideon/ai/isolation.py"
    files[source] = files[source].replace(
        b"""        if mode == "marker" and guarded and admitted:
            from gideon.ai._marker_exchange import _exchange
            status = _exchange(child, uid, call, deadline, attempt)
        elif admitted and monotonic() < deadline:""",
        b"        if admitted and monotonic() < deadline:", 1
    )
    for module, symbol in SHELLS.items():
        body = "pass" if module.startswith("tools/") else 'raise RuntimeError("Disabled")'
        files[f"gideon/{module}.py"] = (
            f"class {symbol}:\n    def __init__(self, *args, **kwargs):\n        {body}\n"
        ).encode()
    files["gideon/platforms/factory.py"] = b"class PlatformFactory:\n    create = None\n"
    files["gideon/ai/_synthetic_worker.py"] = (
        b"ERROR_SAMPLE = None\nFRAME_LIMIT = 0\nSAMPLES = ()\n"
        b"failure_frame = read_text = text_frame = None\n"
    )
    for name in tuple(files):
        for parent in Path(name).parents:
            if parent.parts:
                files[parent.as_posix() + "/__init__.py"] = b""
    files["run_demo.py"] = RUN.encode()
    files["README.txt"] = README.encode()
    files["MANIFEST.txt"] = (f"Source {PIN}\n" + "".join(
        f"{sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items())
    )).encode()
    out = BytesIO()
    with ZipFile(out, "w") as archive:
        for name, data in sorted(files.items()):
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    raw = out.getvalue()
    if sha256(raw).hexdigest() != "80d861a867f114db9afc83e062871c2f8fc413dd20a43e4db68f1dfc1eae6102":
        raise ValueError("Unexpected #205 bundle sources")
    return raw
