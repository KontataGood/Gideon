"""End-to-end checks of the documented, standard-library-only command."""

from pathlib import Path
import subprocess
import sys

import pytest


def run_demo(*args, module="gideon.preview_demo"):
    return subprocess.run(
        [sys.executable, "-B", "-S", "-m", module, *args],
        cwd=Path(__file__).resolve().parents[1],
        stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=10,
    )


def test_compare_apply_and_fresh_start():
    before = run_demo()
    applied = run_demo("--apply")
    fresh = run_demo()
    for result in (before, applied, fresh):
        assert result.returncode == 0 and not result.stderr
        assert "Только предпросмотр" in result.stdout
        assert "Совпадения до правки: нет" in result.stdout
        assert "Совпадения при включении: demo-start" in result.stdout
    assert "Итоговая ревизия: 0. Совпадения: нет." in before.stdout
    assert "Итоговая ревизия: 1. Совпадения: demo-start." in applied.stdout
    assert fresh.stdout == before.stdout


def test_demo_help_and_unknown_arguments():
    help_text = run_demo("--help")
    assert help_text.returncode == 0 and "--apply" in help_text.stdout
    assert "Итоговая ревизия" not in help_text.stdout
    error = run_demo("--apply", "private-marker")
    assert error.returncode == 2 and not error.stdout
    assert "Недопустимые параметры" in error.stderr
    assert "private-marker" not in error.stderr and "Traceback" not in error.stderr


def test_demo_refuses_invalid_result_without_partial_output(monkeypatch, capsys):
    from gideon import preview_demo
    from gideon.core.rule_evaluation import Evaluation, EvaluationStatus

    monkeypatch.setattr(sys, "argv", ["preview_demo", "--apply"])
    monkeypatch.setattr(preview_demo, "evaluate_preview",
                        lambda *_: Evaluation(EvaluationStatus.INVALID_RULES, ("private-marker",)))
    assert preview_demo.main() == 1
    out, err = capsys.readouterr()
    assert not out and "Не удалось проверить черновик" in err
    assert "private-marker" not in err


@pytest.mark.parametrize("v2", [False, True])
def test_portable_demo_from_clean_directory(tmp_path, v2):
    from hashlib import sha256
    from io import BytesIO
    import os
    from zipfile import ZipFile

    from tests._demo_bundle import SOURCES, V2_SOURCES, build_demo

    payload = build_demo(Path(__file__).resolve().parents[1], v2=v2)
    expected_hash = ("b16a89832ae8288e8ac349ecdd48176be18bcc8ac5ec38f2b209b3c715e55df8" if v2
                     else "44a427ee412d684a37b6de118a51a6d598f1f1da63f8f203d20a7f75821f7e05")
    assert sha256(payload).hexdigest() == expected_hash
    expected = {*(V2_SOURCES if v2 else SOURCES), "README.txt", "MANIFEST.txt"}
    with ZipFile(BytesIO(payload)) as archive:
        assert len(archive.namelist()) == len(expected)
        assert set(archive.namelist()) == expected
        archive.extractall(tmp_path)
    before = {name: (tmp_path / name).read_bytes() for name in expected}
    for line in before["MANIFEST.txt"].decode().splitlines()[3:]:
        digest, name = line.split("  ")
        assert sha256(before[name]).hexdigest() == digest

    env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
    for mode, args, summary in _demo_cases(v2):
        result = subprocess.run(
            [sys.executable, "-B", "-S", "-m", f"gideon.preview_{mode}", *args],
            cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", timeout=10,
        )
        assert result.returncode == 0 and not result.stderr
        assert "Только предпросмотр" in result.stdout
        assert summary in result.stdout
    after = {p.relative_to(tmp_path).as_posix(): p.read_bytes()
             for p in tmp_path.rglob("*") if p.is_file()}
    assert after == before


def test_virtual_schedule_command_and_rejected_apply():
    module = "gideon.preview_schedule"
    run = run_demo(module=module)
    assert run.returncode == 0 and not run.stderr
    assert "Только предпросмотр расписания" in run.stdout
    assert "Явный старт на минуте 41." in run.stdout
    assert [line.strip() for line in run.stdout.splitlines() if "мин |" in line] == [
        "0 мин | новых отметок нет",
        "5 мин | отметка 5",
        "23 мин | отметка 20, пропущено без повтора — 2",
        "23 мин | новых отметок нет",
        "41 мин | новых отметок нет",
        "45 мин | новых отметок нет",
        "46 мин | отметка 46",
    ]
    help_text = run_demo("--help", module=module)
    assert help_text.returncode == 0 and "без таймера" in help_text.stdout
    error = run_demo("--apply", "private-marker", module=module)
    assert error.returncode == 2 and not error.stdout
    assert "private-marker" not in error.stderr and "Traceback" not in error.stderr


def test_schedule_compare_reports_latest_ticks_and_distinct_missed_counts():
    module = "gideon.preview_schedule"
    result = run_demo("--compare", module=module)
    assert result.returncode == 0 and not result.stderr
    assert "Только предпросмотр" in result.stdout
    rows = [line.split("|") for line in result.stdout.splitlines() if line.lstrip()[:1].isdigit()]
    assert [tuple(cell.strip() for cell in row) for row in rows] == [
        ("5", "5", "—"),
        ("12", "10", "10"),
        ("23", "20", "20"),
        ("23", "—", "—"),
        ("30", "30", "30"),
    ]
    assert "интервал 5 мин — 2, интервал 10 мин — 0" in result.stdout
    assert "--compare" in run_demo("--help", module=module).stdout
    error = run_demo("--compare", "--apply", module=module)
    assert error.returncode == 2 and not error.stdout


def test_demo_undo_restores_content_in_a_new_revision():
    module = "gideon.preview_undo"
    result = run_demo(module=module)
    assert result.returncode == 0 and not result.stderr
    assert "Только предпросмотр" in result.stdout
    assert result.stdout.splitlines()[2:5] == [
        "До правки · ревизия 0 · совпадения: нет",
        "После включения · ревизия 1 · совпадения: demo-start",
        "После отмены · ревизия 2 · совпадения: нет",
    ]
    assert "Содержимое восстановлено" in result.stdout
    error = run_demo("--apply", "private-marker", module=module)
    assert error.returncode == 2 and not error.stdout and "private-marker" not in error.stderr


def test_demo_undo_conflict_keeps_intervening_edit(monkeypatch, capsys):
    from gideon import preview_undo
    from gideon.core.preview_repository import PreviewRepository, ReplaceRule
    from gideon.core.rule_preview import ProcessStartedPreview

    edit = PreviewRepository.edit_selected
    winner = ProcessStartedPreview("private-marker", "other.exe", True)
    observed = []

    def interleave(repo, change, *, selected):
        if selected.revision == 1:
            edit(repo, ReplaceRule(change.id, winner), selected=selected)
            observed.append(repo)
        return edit(repo, change, selected=selected)

    monkeypatch.setattr(PreviewRepository, "edit_selected", interleave)
    monkeypatch.setattr(sys, "argv", ["preview_undo"])
    assert preview_undo.main() == 1
    out, err = capsys.readouterr()
    assert not out and "Черновик изменился" in err and "private-marker" not in err
    repo, = observed
    assert repo.snapshot().revision == 2 and repo.snapshot().entries[0].preview == winner


def _demo_cases(v2):
    initial = ("demo", [], "Итоговая ревизия: 0. Совпадения: нет.")
    cases = [initial, ("demo", ["--apply"], "Итоговая ревизия: 1. Совпадения: demo-start."), initial]
    if v2:
        cases.extend([
            ("schedule", [], "46 мин | отметка 46"),
            ("schedule", ["--compare"], "интервал 5 мин — 2, интервал 10 мин — 0"),
            ("undo", [], "После отмены · ревизия 2 · совпадения: нет"),
        ])
    return cases


def test_private_preview_install(tmp_path, capsys):
    import os
    from hashlib import sha256
    from io import BytesIO
    from zipfile import ZipFile

    from tests._demo_bundle import V2_SOURCES, WHEEL_NAME, WHEEL_STEM, build_preview_wheel

    root = Path(__file__).resolve().parents[1]
    wheel = tmp_path / WHEEL_NAME
    data = build_preview_wheel(root)
    assert build_preview_wheel(root) == data
    wheel.write_bytes(data)
    with capsys.disabled():
        print("Preview wheel SHA256", sha256(data).hexdigest(), flush=True)
    with ZipFile(BytesIO(data)) as archive:
        names = {WHEEL_STEM + ".dist-info/" + n for n in ("METADATA", "WHEEL", "RECORD")}
        assert sorted(archive.namelist()) == sorted(names.union(V2_SOURCES))
        sources = {n: archive.read(n) for n in V2_SOURCES}

    env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
    env.update(PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
               PIP_NO_CACHE_DIR="1", TMPDIR=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path))
    home = tmp_path / "clean"
    python = home / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    def run(*args, exe=python):
        return subprocess.run(
            [str(exe), "-I", "-B", *args], cwd=tmp_path, env=env, check=True,
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", timeout=60,
        )

    run("-m", "venv", str(home), exe=sys.executable)
    absent = "import importlib.util as u; assert u.find_spec('gideon') is None"
    run("-c", absent)
    site = Path(run("-c", "import sysconfig; print(sysconfig.get_path('purelib'))").stdout.strip())
    assert site.resolve().is_relative_to(home.resolve())
    run("-m", "pip", "install", "--no-index", "--no-deps", "--no-compile", str(wheel))
    for name, expected in sources.items():
        assert (site / name).read_bytes() == expected
    for mode, args, summary in _demo_cases(True):
        result = run("-m", f"gideon.preview_{mode}", *args)
        assert not result.stderr and "Только предпросмотр" in result.stdout
        assert summary in result.stdout
    run("-m", "pip", "uninstall", "-y", "gideon-preview-demo")
    run("-c", absent)
    assert not (site / (WHEEL_STEM + ".dist-info")).exists()
    assert wheel.read_bytes() == data


def test_private_delivery(tmp_path, capsys):
    import os
    from hashlib import sha256
    from io import BytesIO
    from zipfile import ZipFile

    from tests._demo_bundle import build_private_bundle, WHEEL_NAME

    data = build_private_bundle(Path(__file__).resolve().parents[1])
    with capsys.disabled():
        print("Private bundle SHA256", sha256(data).hexdigest(), flush=True)
    with ZipFile(BytesIO(data)) as archive:
        assert sorted(archive.namelist()) == sorted(
            ["run_preview.py", WHEEL_NAME, "README.txt", "SHA256SUMS.txt"])
        archive.extractall(tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    for line in before["SHA256SUMS.txt"].decode().splitlines():
        digest, name = line.split("  ")
        assert sha256(before[name]).hexdigest() == digest

    env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
    env.update(TMPDIR=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path))

    def launch(**extra):
        return subprocess.run(
            [sys.executable, "-I", "-S", "-B", "run_preview.py"],
            cwd=tmp_path, env={**env, **extra}, stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", timeout=120,
        )

    assert launch(VIRTUAL_ENV=str(tmp_path)).returncode == 2
    assert launch(CONDA_PREFIX=str(tmp_path)).returncode == 2
    result = launch()
    assert result.returncode == 0 and not result.stderr, result.stdout
    for _, _, summary in _demo_cases(True):
        assert summary in result.stdout
    assert result.stdout.rstrip().endswith("Временное окружение удалено.")
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before

    # Fail the second command after a real install and first preview. Keep
    # the runner and wheel byte-identical and observe uninstall before cleanup.
    fault = """
import runpy
import subprocess
from pathlib import Path

real_run = subprocess.run
events = []

def observe(cmd, **kwargs):
    if cmd[-2:] == ['gideon.preview_demo', '--apply']:
        events.append('timeout')
        raise subprocess.TimeoutExpired(cmd, 60, stderr=b'private-fault-marker')
    result = real_run(cmd, **kwargs)
    if cmd[-1] == 'gideon.preview_demo':
        events.append('preview')
    if 'uninstall' in cmd:
        assert Path(cmd[0]).is_file()
        real_run([cmd[0], '-I', '-B', '-c',
                  "import importlib.util as u; assert u.find_spec('gideon') is None"], **kwargs)
        events.append('removed')
    return result

subprocess.run = observe
try:
    runpy.run_path('run_preview.py', run_name='__main__')
finally:
    assert events == ['preview', 'timeout', 'removed'], events
"""
    failed = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", fault],
        cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
        capture_output=True, encoding="utf-8", timeout=120,
    )
    assert failed.returncode == 1 and not failed.stderr
    assert "Проверка не завершена" in failed.stdout
    assert "private-fault-marker" not in failed.stdout
    assert "Временное окружение удалено." not in failed.stdout
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before

    from tests.run_preview import _run_demo
    existing = tmp_path / "venv"
    existing.mkdir()
    marker = existing / "keep"
    marker.write_bytes(b"unchanged")
    with pytest.raises(FileExistsError):
        _run_demo(tmp_path, before[WHEEL_NAME])
    (tmp_path / WHEEL_NAME).write_bytes(b"invalid")
    refused = launch()
    assert refused.returncode == 2 and "Контрольная сумма" in refused.stdout
    assert marker.read_bytes() == b"unchanged"


def test_preview_stdin_only_reports_aggregate_counts():
    from gideon.core.rule_preview import PreviewEntry, ProcessStartedPreview, encode_preview_set

    def entry(i):
        return PreviewEntry(f"private-{i}", ProcessStartedPreview(
            "HiddenMarker", "demo.exe" if i < 2 else "hidden.exe", i % 2 == 0))

    raw = encode_preview_set(tuple(entry(i) for i in range(16)))
    command = [sys.executable, "-B", "-S", "-m", "gideon.preview_stdin"]
    root = Path(__file__).resolve().parents[1]

    def run(data, *args):
        result = subprocess.run([*command, *args], cwd=root, input=data,
                                capture_output=True, timeout=15)
        output = result.stdout + result.stderr
        for marker in (b"private-", b"HiddenMarker", b"hidden.exe", b"Traceback"):
            assert marker not in output
        return result

    from gideon.core.rule_preview import encode_preview

    single = encode_preview(entry(0).preview).ljust(4096)

    def check_json(data, args, code, expected):
        import json

        result = run(data, *args)
        assert result.returncode == code and not result.stderr
        assert len(result.stdout.splitlines()) == 1 and len(result.stdout) <= 128
        assert json.loads(result.stdout) == {"version": 1, **expected}

    check_json(raw, ["--json"], 0, {"status": "ok", "rules": 16, "matches": 0, "possible": 2})
    for args in (["--single", "--json"], ["--json", "--single"]):
        check_json(single, args, 0, {"status": "ok", "rules": 1, "matches": 0, "possible": 1})
    for data, args in ((raw[:-1], []), (raw, ["--single"]), (single, []),
                       (raw, ["--json"]), (raw, ["private-marker"]), (raw.ljust(8193), [])):
        check_json(data, ["--json", *args], 2, {"status": "rejected"})

    one = run(single, "--single")
    assert one.returncode == 0 and not one.stderr
    assert "Правил: 1. Все выключены. Совпадений: 0." in one.stdout.decode()
    assert "по одному: 1." in one.stdout.decode()
    for data, args in ((single, ()), (raw, ("--single",)), (single + b" ", ("--single",)),
                       (single, ("--single", "--single")), (single, ("--single", "private-path"))):
        refused = run(data, *args)
        assert refused.returncode == 2 and not refused.stdout and refused.stderr

    full = raw.ljust(8192)
    ok = run(full)
    assert ok.returncode == 0 and not ok.stderr
    assert "Правил: 16. Все выключены. Совпадений: 0." in ok.stdout.decode()
    assert "по одному: 2." in ok.stdout.decode()
    assert run(raw, "private-path").returncode == 2
    for invalid in (b"", b"\xff", full + b" ", raw[:-1], b'{"version":2,"rules":[]}',
                    b'{"version":1,' + raw[1:], raw[:-1] + b',"actions":["HiddenMarker"]}'):
        refused = run(invalid)
        assert refused.returncode == 2 and not refused.stdout and refused.stderr


@pytest.mark.parametrize("args", [(), ("--single",), ("--json",)])
def test_preview_stdin_stalled_pipe_has_no_partial_result(args):
    with subprocess.Popen(
        [sys.executable, "-B", "-S", "-m", "gideon.preview_stdin", *args],
        cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        try:
            process.stdin.write(b'{"private-marker":')
            process.stdin.flush()
            assert process.wait(timeout=20) == 3
            if "--json" in args:
                import json

                assert json.loads(process.stdout.read()) == {"version": 1, "status": "timeout"}
                assert not process.stderr.read()
            else:
                assert not process.stdout.read()
                assert process.stderr.read().decode().strip() == "Время чтения истекло."
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)


@pytest.mark.parametrize("mode", ["closed", "failed"])
def test_preview_stdin_unavailable_stream_is_redacted(mode):
    import json

    script = """
import runpy, sys
class BadPipe:
    def isatty(self):
        raise OSError("private-marker")
if sys.argv.pop(1) == "closed":
    sys.stdin.close()
else:
    sys.stdin = BadPipe()
runpy.run_module("gideon.preview_stdin", run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-B", "-S", "-c", script, mode, "--json"],
        cwd=Path(__file__).resolve().parents[1], stdin=subprocess.DEVNULL,
        capture_output=True, timeout=10,
    )
    assert result.returncode == 2 and not result.stderr
    assert json.loads(result.stdout) == {"version": 1, "status": "rejected"}


def test_private_draft_delivery(tmp_path, capsys):
    import json
    import os
    from hashlib import sha256
    from io import BytesIO
    from zipfile import ZipFile

    from tests._demo_bundle import DRAFT_NAME, build_draft_bundle

    data = build_draft_bundle(Path(__file__).resolve().parents[1])
    assert sha256(data).hexdigest() == "2edc75e913f7fff4681f4f8fe57ca0417487d4c8772356e7a0ea4aacd0408d7d"
    with ZipFile(BytesIO(data)) as archive:
        assert sorted(archive.namelist()) == sorted(
            [DRAFT_NAME, "run_draft.py", "README.txt", "SHA256SUMS.txt"])
        archive.extractall(tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    for line in before["SHA256SUMS.txt"].decode().splitlines():
        digest, name = line.split("  ")
        assert sha256(before[name]).hexdigest() == digest
    with capsys.disabled():
        print("Draft ZIP SHA256", sha256(data).hexdigest(), flush=True)
        print("Draft wheel SHA256", sha256(before[DRAFT_NAME]).hexdigest(), flush=True)

    env = {"SystemRoot": os.environ["SystemRoot"]} if os.name == "nt" else {}
    env.update(TMPDIR=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path))

    def launch(raw, *flags, code=0, **extra):
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "run_draft.py", *flags],
            cwd=tmp_path, env={**env, **extra}, input=raw, capture_output=True, timeout=150,
        )
        assert result.returncode == code and not result.stderr
        assert b"private-marker" not in result.stdout
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
        return result.stdout

    single = (b'{"version":1,"kind":"PROCESS_STARTED","name":"private-marker",'
              b'"process":"demo.exe","enabled":true}')
    batch = b'{"version":1,"rules":[{"id":"private-marker","preview":' + single + b'}]}'
    assert json.loads(launch(single, "--single", "--json")) == {
        "version": 1, "status": "ok", "rules": 1, "matches": 0, "possible": 1}
    assert "Правил: 1. Все выключены. Совпадений: 0." in launch(batch).decode()
    assert json.loads(launch(batch[:-1], "--json", code=2)) == {"version": 1, "status": "rejected"}
    error = {"version": 1, "status": "environment_error"}
    assert json.loads(launch(batch, "--json", code=1, VIRTUAL_ENV="active")) == error
    before[DRAFT_NAME] = b"invalid"
    (tmp_path / DRAFT_NAME).write_bytes(before[DRAFT_NAME])
    assert json.loads(launch(batch, "--json", code=1)) == error


def test_operator_listener_observation():
    import struct
    from unittest.mock import Mock
    from tests.ollama_report import _binding, _rows

    def table(pid, address=b"\x7f\0\0\1", port=11435):
        return struct.pack("<II4s", 1, 2, address) + struct.pack(">H", port) + bytes(10) + struct.pack("<I", pid)

    one = list(_rows(table(21), 2))
    assert one == [(True, 21)]
    assert list(_rows(table(21) + bytes(64), 2)) == one
    assert _binding(lambda: list(_rows(table(21) + b"x", 2))) == "unknown"
    assert _binding(lambda: one) == "loopback_observed"
    assert _binding(Mock(side_effect=[one, list(_rows(table(22), 2))])) == "changed"
    assert _binding(lambda: list(_rows(table(21, port=11434), 2))) == "absent"
    assert _binding(lambda: list(_rows(table(21, bytes(4)), 2))) == "unexpected_binding"
    v6 = struct.pack("<I", 1) + bytes(20) + struct.pack(">H", 11435) + bytes(30) + struct.pack("<I", 23)
    assert _binding(lambda: one + list(_rows(v6, 23))) == "unexpected_binding"
    assert _binding(lambda: list(_rows(table(0), 2))) == "unknown"
    assert _binding(lambda: list(_rows(table(1)[:-1], 2))) == "unknown"
    assert _binding(Mock(side_effect=[one, OSError("private-marker")])) == "unknown"


def test_operator_report_command(tmp_path):
    import json
    from tests.ollama_report import VERSION, DIGEST

    script = tmp_path / "ollama_report.py"
    script.write_bytes(Path(__file__).with_name(script.name).read_bytes())

    def report(*args, code=0):
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", script.name, *args],
            cwd=tmp_path, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        assert result.returncode == code and not result.stderr
        assert len(result.stdout) < 512 and b"private-marker" not in result.stdout
        data = json.loads(result.stdout)
        assert data["admitted"] is False
        return data

    observed = report()
    assert observed["reported_offline"] == observed["reported_version"] == observed["reported_digest"] == "unknown"
    if sys.platform == "win32":
        if observed["listener"] == "unknown":
            # Surface a safe API/structure failure in CI without logging rows.
            from tests.ollama_report import _listeners
            _listeners()
        assert observed["listener"] in ("absent", "changed", "unexpected_binding", "loopback_observed")
    else:
        assert observed["listener"] == "unsupported"
    match = report("--reported", VERSION, DIGEST, "yes")
    assert match["reported_version"] == match["reported_digest"] == "match"
    assert match["identity"] == match["isolation"] == "unverified"
    mismatch = report("--reported", "private-marker", "private-marker", "no")
    assert mismatch["reported_version"] == mismatch["reported_digest"] == "mismatch"
    assert mismatch["reported_offline"] == "no"
    assert report("private-marker", code=2)["error"] == "invalid_arguments"
    assert list(tmp_path.iterdir()) == [script]


@pytest.mark.parametrize("case,expected", [
    ("same", "consistent_samples"), ("reused", "changed"), ("changed", "changed"),
    ("denied", "unknown"), ("exit", "unknown"), ("ambiguous", "not_selected"),
])
def test_operator_owner_races(case, expected, monkeypatch, capsys):
    from contextlib import contextmanager
    import json
    from tests import ollama_report as probe

    opened, closed = [], []
    samples = iter([[(True, 48123)]] * 3 + [[(True, 48124 if case == "changed" else 48123)]] * 2)

    @contextmanager
    def acquire(pid):
        assert pid == 48123
        if case == "denied" and opened:
            raise PermissionError("private-marker")
        index = len(opened)
        opened.append(index)

        def stamp():
            if case == "exit" and index == 0 and len(opened) == 2:
                raise OSError("private-marker")
            return 987654321 + int(case == "reused" and index == 1)

        try:
            yield stamp
        finally:
            closed.append(index)

    def read():
        return [(False, 48123)] if case == "ambiguous" else next(samples)

    monkeypatch.setattr(probe, "sys", type("Platform", (), {"platform": "win32"}))
    monkeypatch.setattr(probe, "_listeners", read)
    monkeypatch.setattr(probe, "_owner", acquire)
    assert probe.main(["--owner"]) == 0
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["owner"] == expected and report["admitted"] is False
    assert report["identity"] == report["isolation"] == "unverified"
    assert not err and all(token not in out for token in ("48123", "987654321", "private-marker"))
    assert len(opened) == (0 if case == "ambiguous" else 1 if case in ("denied", "changed") else 2)
    assert closed == opened[::-1]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process handles")
def test_operator_native_handles_only_for_self():
    import os
    from tests.ollama_report import _observe_owner, _owner

    assert _observe_owner(lambda: [(True, os.getpid())], _owner) == "consistent_samples"


def test_private_owner_report(tmp_path, capsys):
    import json
    from hashlib import sha256
    from io import BytesIO
    from zipfile import ZipFile
    from tests._demo_bundle import build_owner_report

    data = build_owner_report(Path(__file__).resolve().parents[1])
    assert sha256(data).hexdigest() == "0303730d8eabddde626a883864f39c652b8bb1a2c507321744d25129bf2d7f3f"
    with capsys.disabled():
        print("Owner report SHA256", sha256(data).hexdigest(), flush=True)
    with ZipFile(BytesIO(data)) as archive:
        assert sorted(archive.namelist()) == ["README.txt", "SHA256SUMS.txt", "ollama_report.py", "run_owner.py"]
        archive.extractall(tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    for line in before["SHA256SUMS.txt"].decode().splitlines():
        digest, name = line.split("  ")
        assert sha256(before[name]).hexdigest() == digest

    def launch(*args, code=0):
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "run_owner.py", *args],
            stdin=subprocess.DEVNULL, cwd=tmp_path, capture_output=True, timeout=10,
        )
        assert result.returncode == code and not result.stderr
        report = json.loads(result.stdout)
        assert report["admitted"] is False
        return report

    if sys.platform == "win32":
        from tests.ollama_report import _listeners
        if _listeners():
            pytest.fail("Reserved diagnostic port occupied on test host")
    report = launch("--owner")
    assert report["listener"] == ("absent" if sys.platform == "win32" else "unsupported")
    assert report["owner"] == "not_selected"
    assert report["identity"] == report["isolation"] == "unverified"
    assert launch("--owner", "private-marker", code=2)["error"] == "invalid_invocation"
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    script = tmp_path / "ollama_report.py"
    script.write_bytes(before[script.name] + b"\n# changed\n")
    assert launch("--owner", code=2) == {"error": "invalid_package", "admitted": False}
    script.unlink()
    assert launch("--owner", code=2) == {"error": "invalid_package", "admitted": False}


def test_batch_demo_compare_and_explicit_memory_only_apply():
    module = "gideon.batch_demo"
    preview = run_demo(module=module)
    applied = run_demo("--apply", module=module)
    for result in (preview, applied):
        assert result.returncode == 0 and not result.stderr
        assert "До импорта (ревизия 0): правил 1, выключено 0, совпадений 1." in result.stdout
        assert "При импорте: правил 3, выключено 2, совпадений 1." in result.stdout
    assert "Итог (ревизия 0): правил 1, выключено 0, совпадений 1." in preview.stdout
    assert "Итог (ревизия 1): правил 3, выключено 2, совпадений 1." in applied.stdout
    assert run_demo(module=module).stdout == preview.stdout
    invalid = run_demo("--apply", "private-marker", module=module)
    assert invalid.returncode == 2 and not invalid.stdout and "private-marker" not in invalid.stderr


def test_batch_demo_failed_candidate_never_reaches_apply(monkeypatch, capsys):
    from gideon import batch_demo
    from gideon.core.batch_review import BatchReview
    from gideon.core.rule_evaluation import Evaluation, EvaluationStatus

    evaluate = batch_demo.evaluate_preview

    def reject_batch(raw, event):
        if len(batch_demo.decode_preview_set(raw)) > 1:
            return Evaluation(EvaluationStatus.INVALID_RULES)
        return evaluate(raw, event)

    monkeypatch.setattr(sys, "argv", ["batch_demo", "--apply"])
    monkeypatch.setattr(batch_demo, "evaluate_preview", reject_batch)
    monkeypatch.setattr(BatchReview, "apply", lambda *_: pytest.fail("unexpected apply"))
    assert batch_demo.main() == 1
    out, err = capsys.readouterr()
    assert not out and err.strip() == "Не удалось проверить пакет."


def test_private_batch_zip(tmp_path, capsys):
    import os
    from hashlib import sha256
    from io import BytesIO
    from tempfile import TemporaryDirectory
    from zipfile import ZipFile

    from tests._demo_bundle import BATCH_REVISION, build_batch

    payload = build_batch(Path(__file__).resolve().parents[1])
    digest = sha256(payload).hexdigest()
    assert digest == "1875a6304239cb353c3f4e9e94bfc58a4d61edf939520e8d29a2e1313cfbf208"
    with capsys.disabled():
        print("Batch archive SHA256", digest, len(payload), flush=True)
    with TemporaryDirectory(dir=tmp_path) as directory:
        folder = Path(directory)
        with ZipFile(BytesIO(payload)) as archive:
            assert archive.testzip() is None
            archive.extractall(folder)
        def contents():
            return {path.relative_to(folder).as_posix(): path.read_bytes()
                    for path in folder.rglob("*") if path.is_file()}

        original = contents()
        manifest = original["MANIFEST.txt"].decode()
        assert BATCH_REVISION in manifest and len(original) == 12
        assert manifest.split("SHA-256\n")[1] == "".join(
            f"{sha256(data).hexdigest()}  {name}\n"
            for name, data in sorted(original.items()) if name != "MANIFEST.txt")
        for args, revision in [([], 0), (["--apply"], 1), (["--bad"], None), ([], 0)]:
            result = subprocess.run(
                [sys.executable, "-B", "-S", "-m", "gideon.batch_demo", *args],
                cwd=folder, env={k: v for k, v in os.environ.items()
                                 if k.upper() == "SYSTEMROOT"},
                stdin=subprocess.DEVNULL, capture_output=True, timeout=10, encoding="utf-8")
            if revision is None:
                assert result.returncode == 2 and not result.stdout and "--bad" not in result.stderr
            else:
                assert result.returncode == 0 and not result.stderr
                assert f"Итог (ревизия {revision})" in result.stdout
            assert contents() == original
    assert not folder.exists()


def test_rule_workflow_package(tmp_path, capsys):
    import os
    from hashlib import sha256
    from io import BytesIO
    from zipfile import ZipFile

    from tests._demo_bundle import build_workflow, WORKFLOW_REVISION

    payload = build_workflow(Path(__file__).resolve().parents[1])
    digest = sha256(payload).hexdigest()
    assert digest == "f5d13054051467fa50651d2d20dd2f9cd787f2c01d2fc38ef6cc9bc5b5da2c9b"
    with capsys.disabled():
        print("Workflow SHA256", digest, len(payload), flush=True)
    with ZipFile(BytesIO(payload)) as archive:
        assert archive.testzip() is None
        archive.extractall(tmp_path)
    manifest = (tmp_path / "MANIFEST.txt").read_text(encoding="utf-8")
    assert WORKFLOW_REVISION in manifest
    files = {p.relative_to(tmp_path).as_posix(): p.read_bytes()
             for p in tmp_path.rglob("*") if p.is_file()}
    assert manifest.split("SHA-256\n")[1] == "".join(
        f"{sha256(data).hexdigest()}  {name}\n"
        for name, data in sorted(files.items()) if name != "MANIFEST.txt")
    for args in ([], ["--apply"], ["--apply", "private-marker"]):
        result = subprocess.run(
            [sys.executable, "-B", "-S", "-m", "gideon.rule_workflow", *args],
            cwd=tmp_path, env={k: v for k, v in os.environ.items() if k.upper() == "SYSTEMROOT"},
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10, encoding="utf-8")
        if len(args) == 2:
            assert result.returncode == 2 and not result.stdout and "private-marker" not in result.stderr
            continue
        assert result.returncode == 0 and not result.stderr
        assert "1 · Импорт двух выключенных правил · совпадения: original" in result.stdout
        assert "Прогноз: first" in result.stdout
        if args:
            assert "2 · Применено · совпадения: first" in result.stdout
            assert "3 · Правки отменены · совпадения: original" in result.stdout
            assert "4 · Исходный набор восстановлен" in result.stdout
        else:
            assert "1 · Выбор отменён без применения" in result.stdout
            assert "2 · Исходный набор восстановлен" in result.stdout
            assert "Применено" not in result.stdout
    assert files == {p.relative_to(tmp_path).as_posix(): p.read_bytes()
                     for p in tmp_path.rglob("*") if p.is_file()}


def test_rule_workflow_conflict_before_final_restore(monkeypatch, capsys):
    from gideon import rule_workflow as workflow

    commit = workflow.PreviewRepository.replace
    observed = []

    def interleave(repo, raw, *, expected_revision):
        if expected_revision == 3:
            current = repo.snapshot()
            winner = commit(repo, repo.export_current(current), expected_revision=3)
            observed.append((repo, winner))
        return commit(repo, raw, expected_revision=expected_revision)

    monkeypatch.setattr(workflow.PreviewRepository, "replace", interleave)
    monkeypatch.setattr(sys, "argv", ["rule_workflow", "--apply"])
    assert workflow.main() == 1
    (repo, winner), = observed
    assert repo.snapshot() is winner and len(winner.entries) == 3
    out, err = capsys.readouterr()
    assert not out and "Итог не подтверждён" in err
