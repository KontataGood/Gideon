"""Build the reviewed source-only demo in memory. Never publish an artifact."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile, ZipInfo


REVISION = "6117786b3ad7e4852e97a1868f9b25fa947082e4"
SOURCES = (
    "gideon/__init__.py", "gideon/core/__init__.py", "gideon/preview_demo.py",
    "gideon/core/rule_preview.py", "gideon/core/preview_repository.py",
    "gideon/core/rule_evaluation.py", "gideon/core/event.py",
    "gideon/core/event_type.py", "gideon/core/ingress_bridge.py",
)
GUIDE = """Gideon · демонстрация правил
Это демонстрация, не релиз и не рабочий Gideon.

Нужен Python 3.12. Распакуйте ZIP в новую пустую папку.
Откройте терминал в папке с этим файлом и выполните

python -B -S -m gideon.preview_demo

Будет показано сравнение. Черновик останется в ревизии 0.
Чтобы применить правку только в памяти, выполните

python -B -S -m gideon.preview_demo --apply

Ожидается ревизия 1 и совпадение demo-start. Новый запуск начинает с нуля.
Если в Linux Python доступен как python3, замените python на python3.

demo.exe — вымышленное имя. Программа ничего не запускает, не читает
пользовательские данные и не подключается к сети. Установка пакетов,
модель, ключи и права администратора не нужны.
"""


def _digest(files):
    return "".join(f"{sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items()))


V2_REVISION = "e71f2a2e2a4a045e23a074db15c7ea6e26f8bd5d"
V2_SOURCES = SOURCES + (
    "gideon/preview_undo.py", "gideon/preview_schedule.py", "gideon/core/interval_preview.py",
)
V2_GUIDE = """Gideon v2 · Только демонстрация. Это не релиз и не рабочий Gideon.

Распакуйте ZIP в новую пустую папку. Откройте в ней терминал.
Нужен Python 3.12 без дополнительных пакетов. В Linux вместо python
можно использовать python3. Запускайте команды по одной.

Правило выключено, затем пример включения в памяти
python -B -S -m gideon.preview_demo
python -B -S -m gideon.preview_demo --apply

Виртуальные минуты и сравнение интервалов 5 и 10 минут
python -B -S -m gideon.preview_schedule
python -B -S -m gideon.preview_schedule --compare

Включение и отмена с показом ревизий 0, 1 и 2
python -B -S -m gideon.preview_undo

Каждая команда начинает с нуля. Все примеры вымышлены. Демо не запускает
программы или таймеры, не использует сеть и не сохраняет изменения.
"""


def build_demo(root: Path, *, v2: bool = False) -> bytes:
    sources = V2_SOURCES if v2 else SOURCES
    revision = V2_REVISION if v2 else REVISION
    pin = ("30059c61645bc7c44ea5cfb5071bdf927b7cb849fafdd937653599122ace5d82" if v2
           else "f60b33c830bc7717736bdaf646278ece812587183329462e29f97515ef45c696")
    files = {name: (root / name).read_text(encoding="utf-8").encode() for name in sources}
    # Normalize checkout line endings. A new source revision requires review.
    if sha256(_digest(files).encode()).hexdigest() != pin:
        raise ValueError("Unreviewed demo sources")

    # Keep only the signal enum and the in-memory repository prefix.
    bridge = "gideon/core/ingress_bridge.py"
    signal = files[bridge].split(b"class ProcessSignal(Enum):", 1)[1].split(b"class Publication", 1)[0]
    files[bridge] = b"from enum import Enum\n\n\nclass ProcessSignal(Enum):" + signal.rstrip() + b"\n"
    repo = "gideon/core/preview_repository.py"
    files[repo] = files[repo].split(b"class PreviewStore(Protocol):", 1)[0].rstrip() + b"\n"
    files["README.txt"] = (V2_GUIDE if v2 else GUIDE).encode()
    files["MANIFEST.txt"] = (
        f"Gideon preview only | sources {revision}\n"
        "LF, UTF-8. ingress_bridge: ProcessSignal only. preview_repository: memory only.\n"
        "SHA-256\n" + _digest(files)
    ).encode()
    return _archive(files)


def _archive(files):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, data in sorted(files.items()):
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return stream.getvalue()


WHEEL_STEM = "gideon_preview_demo-2.0.0.dev0"
WHEEL_NAME = WHEEL_STEM + "-py3-none-any.whl"


DRAFT_STEM = "gideon_preview_demo-2.0.0.dev1"
DRAFT_NAME = DRAFT_STEM + "-py3-none-any.whl"


def build_preview_wheel(root: Path, *, draft=False) -> bytes:
    """Private CI fixture for an empty venv only. Shares the gideon namespace."""
    from base64 import urlsafe_b64encode

    payload = build_demo(root, v2=True)
    if sha256(payload).hexdigest() != "b16a89832ae8288e8ac349ecdd48176be18bcc8ac5ec38f2b209b3c715e55df8":
        raise ValueError("Unexpected preview archive")
    with ZipFile(BytesIO(payload)) as source:
        files = {name: source.read(name) for name in V2_SOURCES}

    if draft:
        name = "gideon/preview_stdin.py"
        files[name] = (root / name).read_text(encoding="utf-8").encode()
    stem = DRAFT_STEM if draft else WHEEL_STEM
    info = stem + ".dist-info/"
    files[info + "METADATA"] = (
        f"Metadata-Version: 2.1\nName: gideon-preview-demo\nVersion: {stem.split('-')[1]}\n"
        "Requires-Python: >=3.12,<3.13\nSummary: Offline preview only\n\n"
    ).encode("ascii")
    files[info + "WHEEL"] = (
        b"Wheel-Version: 1.0\nGenerator: preview-ci\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    )
    record = info + "RECORD"
    rows = []
    for name, data in sorted(files.items()):
        digest = urlsafe_b64encode(sha256(data).digest()).rstrip(b"=").decode("ascii")
        rows.append(f"{name},sha256={digest},{len(data)}\n")
    files[record] = ("".join(rows) + record + ",,\n").encode("ascii")
    return _archive(files)


def build_private_bundle(root: Path) -> bytes:
    """Return only the pinned wheel, isolated runner, instructions and checksums."""
    files = {
        WHEEL_NAME: build_preview_wheel(root),
        "run_preview.py": (root / "tests/run_preview.py").read_text(encoding="utf-8").encode(),
        "README.txt": """Gideon · частный предпросмотр для CPython 3.12 с venv и ensurepip.
Это демонстрация на вымышленных данных. Не устанавливайте wheel вручную:
он использует то же имя gideon, что и основное приложение.

Сверьте SHA-256 архива с полученным отдельно значением. Распакуйте в новую
пустую папку. Откройте там терминал без активного venv или Conda.
Windows: py -3.12 -I -S -B run_preview.py
Linux: python3.12 -I -S -B run_preview.py

Сценарий проверяет wheel, создаёт отдельное временное окружение и локально
устанавливает пример. Он показывает правило до и после правки, отмену,
виртуальное расписание и сравнение интервалов. Дождитесь сообщения об
удалении окружения. При аварийном прерывании возможен остаток временных
файлов. Не используйте существующее окружение и не запускайте от администратора.
""".encode(),
    }
    files["SHA256SUMS.txt"] = _digest(files).encode()
    return _archive(files)


def build_draft_bundle(root: Path) -> bytes:
    """Separate from the immutable five-command demo."""
    wheel = build_preview_wheel(root, draft=True)
    if sha256(wheel).hexdigest() != "75343d59810bf6d48e35dc013212a2458322db1e2911eddc4128079da87df45f":
        raise ValueError("Unreviewed draft wheel")
    files = {
        DRAFT_NAME: wheel,
        "run_draft.py": (root / "tests/run_draft.py").read_text(encoding="utf-8").encode(),
        "README.txt": """Gideon Preview 2.0.0.dev1 · только синтетические примеры
Модуль stdin из a6d06bf1768d948bbb28c919f94583c5a8a1406b.
Нужен CPython 3.12 с venv и ensurepip. Сверьте SHA-256 ZIP отдельно.
Распакуйте в пустую папку, откройте там терминал вне venv и Conda.
Не устанавливайте wheel вручную и не запускайте от администратора.

Windows PowerShell
$r = '{"version":1,"kind":"PROCESS_STARTED","name":"Sample","process":"demo.exe","enabled":true}'
$r | py -3.12 -I -S -B run_draft.py --single --json
('{"version":1,"rules":[{"id":"sample","preview":' + $r + '}]}') | py -3.12 -I -S -B run_draft.py --json

Linux
echo '{"version":1,"kind":"PROCESS_STARTED","name":"Sample","process":"demo.exe","enabled":true}' | python3.12 -I -S -B run_draft.py --single --json

Ожидается status ok, rules 1, matches 0, possible 1. Все правила выключены.
Уберите --json для текста. Один объект с --single до 4096 байт, иначе
набор до 16 правил и 8192 байт. UTF-8 без BOM. Закройте канал.
Коды выхода: 0 успех, 1 environment_error, 2 rejected, 3 timeout.
5 секунд на чтение после установки. Окружение создаётся и удаляется
при каждом запуске. При аварии или ошибке очистка не гарантирована.
Не вводите личные данные или секреты. Команды могут остаться в истории.
""".encode(),
    }
    files["SHA256SUMS.txt"] = _digest(files).encode()
    return _archive(files)


def build_owner_report(root: Path) -> bytes:
    """Standalone diagnostic, no application, transport or TCP test harness."""
    files = {name: (root / "tests" / name).read_text(encoding="utf-8").encode()
             for name in ("ollama_report.py", "run_owner.py")}
    files["README.txt"] = """Gideon · проверка владельца порта Windows · #175
Исходник 5a5e955f5f5f2a1e190e219d541dff1a77696d7a

Сверьте SHA-256 ZIP с отдельно переданным значением. Распакуйте в новую
пустую папку и откройте там PowerShell. Нужен CPython 3.12, без установки
пакетов и прав администратора. Не запускайте сервер специально.

py -3.12 -I -S -B run_owner.py --owner

При необходимости передайте только строку JSON. Ключи и логи не нужны.
Проверяется хеш скрипта, затем читаются системные таблицы слушающих TCP
портов IPv4 и IPv6. Только для единственного точного 127.0.0.1:11435
проверяется время создания и живость владельца. Нет подключений, POST,
управления процессами, записи отчёта или запуска модели.

listener absent — слушатель не найден. Это нормально при выключенном сервере.
unexpected_binding — другая или лишняя привязка. changed — выборки различаются.
loopback_observed — наблюдался ожидаемый адрес. unsupported — не Windows.
owner consistent_samples — выборки владельца согласованы. changed — разошлись.
not_selected — цель не выбрана. unknown — проверка не дала надёжного результата.
Не повышайте права при отказе. При invalid_package прекратите проверку.

expected_* — исторические ориентиры. Версия сервера, модель и изоляция сети
не проверяются. Подлинность процесса и привязка к конкретному соединению
не доказаны. admitted всегда false. Это диагностика, не разрешение на запуск.
Эксперимент #176 с TCP существует только в тестах и в комплект не входит.
""".encode()
    files["SHA256SUMS.txt"] = _digest(files).encode()
    return _archive(files)


BATCH_REVISION = "8d641388ab2cb8aeb487344eacb62ce1ffbc8760"
BATCH_MODULES = ("gideon/batch_demo.py", "gideon/core/batch_review.py")


def build_batch(root: Path) -> bytes:
    """Reuse the pinned enum and memory-only slices, excluding the old entry point."""
    with ZipFile(BytesIO(build_demo(root))) as demo:
        files = {name: demo.read(name) for name in SOURCES if name != "gideon/preview_demo.py"}
    additions = {name: (root / name).read_text(encoding="utf-8").encode() for name in BATCH_MODULES}
    pin = "52660f58c38ee31d55bab3351e46074900486553b21720c388baaa673c4ff57a"
    if sha256(_digest(additions).encode()).hexdigest() != pin:
        raise ValueError("Unreviewed batch modules")
    files.update(additions)
    files["README.txt"] = """Gideon · пакетный импорт · автономная демонстрация
Распакуйте в пустую папку и откройте терминал в ней. Нужен Python 3.12.
В Linux можно заменить python на python3. Установка не требуется.

Сравнение без изменения черновика (ревизия 0)
python -B -S -m gideon.batch_demo

Применение только в памяти (ревизия 1)
python -B -S -m gideon.batch_demo --apply

К исходному правилу добавляются два выключенных. Совпадение остаётся одно.
demo.exe — условное имя. Все данные встроены. Никаких действий и сохранения.
Каждый запуск начинается заново. Для удаления достаточно удалить распакованную
папку. Это демонстрация. Рабочее приложение и установщик в комплект не входят.
""".encode()
    files["MANIFEST.txt"] = (
        f"Gideon batch preview | sources {BATCH_REVISION}\n"
        "LF, UTF-8. ingress_bridge: ProcessSignal only. preview_repository: memory only.\n"
        "SHA-256\n" + _digest(files)
    ).encode()
    return _archive(files)


WORKFLOW_REVISION = "8c70983654471079a253d04e018d430dc84ca384"


def build_workflow(root: Path) -> bytes:
    """Keep only one entry point, built on the reviewed Batch 184 subset."""
    with ZipFile(BytesIO(build_batch(root))) as batch:
        files = {name: batch.read(name) for name in batch.namelist()
                 if name.endswith(".py") and name != "gideon/batch_demo.py"}
    for name in ("gideon/rule_workflow.py", "gideon/core/toggle_review.py",
                 "gideon/core/batch_undo.py"):
        files[name] = (root / name).read_text(encoding="utf-8").encode()
    files["README.txt"] = """Gideon · Демонстрация правил в памяти
Распакуйте в пустую папку. Откройте в ней терминал с Python 3.12.
В Linux вместо python можно использовать python3. Установка не нужна.

Посмотреть прогноз и отменить выбор
python -B -S -m gideon.rule_workflow

Применить переключения в памяти и автоматически отменить их
python -B -S -m gideon.rule_workflow --apply

В обоих случаях программа импортирует два выключенных примера и в конце
проверяет восстановление исходного набора. В режиме --apply совпадение
изменится с original на first и вернётся к original. demo.exe — только
строка. Нет реальных действий, сохранения, моделей и подключения к сети.
Каждый запуск независим. Для удаления достаточно удалить папку.
""".encode()
    files["MANIFEST.txt"] = (
        f"Gideon workflow | sources {WORKFLOW_REVISION}\n"
        "LF, UTF-8. ProcessSignal only. In-memory repository only.\nSHA-256\n" + _digest(files)
    ).encode()
    return _archive(files)
