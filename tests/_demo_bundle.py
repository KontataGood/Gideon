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


def build_demo(root: Path) -> bytes:
    files = {name: (root / name).read_text(encoding="utf-8").encode() for name in SOURCES}
    # Normalize checkout line endings. A new source revision requires review.
    if sha256(_digest(files).encode()).hexdigest() != "f60b33c830bc7717736bdaf646278ece812587183329462e29f97515ef45c696":
        raise ValueError("Unreviewed demo sources")

    # Keep only the signal enum and the in-memory repository prefix.
    bridge = "gideon/core/ingress_bridge.py"
    signal = files[bridge].split(b"class ProcessSignal(Enum):", 1)[1].split(b"class Publication", 1)[0]
    files[bridge] = b"from enum import Enum\n\n\nclass ProcessSignal(Enum):" + signal.rstrip() + b"\n"
    repo = "gideon/core/preview_repository.py"
    files[repo] = files[repo].split(b"class PreviewStore(Protocol):", 1)[0].rstrip() + b"\n"
    files["README.txt"] = GUIDE.encode()
    files["MANIFEST.txt"] = (
        f"Gideon preview only | sources {REVISION}\n"
        "LF, UTF-8. ingress_bridge: ProcessSignal only. preview_repository: memory only.\n"
        "SHA-256\n" + _digest(files)
    ).encode()
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, data in sorted(files.items()):
            info = ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return stream.getvalue()
