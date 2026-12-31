"""End-to-end checks of the documented, standard-library-only command."""

from pathlib import Path
import subprocess
import sys

import pytest


def run_demo(*args):
    return subprocess.run(
        [sys.executable, "-B", "-S", "-m", "gideon.preview_demo", *args],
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
