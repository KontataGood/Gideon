from types import SimpleNamespace

import pytest

from gideon.platforms.macos.platform import MacOSPlatform
from gideon.platforms.windows.platform import WindowsPlatform


def completed(returncode=0, stdout="", stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_windows_process_check_matches_exact_image_name(monkeypatch):
    monkeypatch.setattr(
        "gideon.platforms.windows.platform.subprocess.run",
        lambda *args, **kwargs: completed(
            stdout='"steam.exe","123","Console","1","10 K"\n'
        ),
    )

    assert WindowsPlatform().is_process_running("Steam") is True
    assert WindowsPlatform().is_process_running("steam.exe") is True


def test_windows_process_check_does_not_match_substring(monkeypatch):
    monkeypatch.setattr(
        "gideon.platforms.windows.platform.subprocess.run",
        lambda *args, **kwargs: completed(
            stdout='"steamwebhelper.exe","123","Console","1","10 K"\n'
        ),
    )

    assert WindowsPlatform().is_process_running("steam.exe") is False


def test_windows_stop_rejects_missing_process(monkeypatch):
    monkeypatch.setattr(WindowsPlatform, "is_process_running", lambda self, name: False)
    monkeypatch.setattr(
        "gideon.platforms.windows.platform.subprocess.run",
        lambda *args, **kwargs: pytest.fail("taskkill must not run"),
    )

    with pytest.raises(ProcessLookupError):
        WindowsPlatform().stop_process("missing.exe")


def test_windows_stop_checks_taskkill_result_and_final_state(monkeypatch):
    states = iter([True, False])
    monkeypatch.setattr(
        WindowsPlatform,
        "is_process_running",
        lambda self, name: next(states),
    )
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return completed()

    monkeypatch.setattr("gideon.platforms.windows.platform.subprocess.run", fake_run)
    WindowsPlatform().stop_process("steam")

    assert calls == [["taskkill", "/IM", "steam.exe", "/F"]]


def test_windows_process_name_rejects_paths_and_wildcards():
    with pytest.raises(ValueError):
        WindowsPlatform().is_process_running(r"C:\\Windows\\explorer.exe")
    with pytest.raises(ValueError):
        WindowsPlatform().stop_process("*.exe")


def test_macos_process_check_distinguishes_not_found(monkeypatch):
    monkeypatch.setattr(
        "gideon.platforms.macos.platform.subprocess.run",
        lambda *args, **kwargs: completed(returncode=1),
    )

    assert MacOSPlatform().is_process_running("Finder") is False


def test_macos_process_check_raises_on_command_error(monkeypatch):
    monkeypatch.setattr(
        "gideon.platforms.macos.platform.subprocess.run",
        lambda *args, **kwargs: completed(returncode=2, stderr="permission error"),
    )

    with pytest.raises(RuntimeError, match="permission error"):
        MacOSPlatform().is_process_running("Finder")


def test_macos_stop_verifies_process_exit(monkeypatch):
    states = iter([True, False])
    monkeypatch.setattr(
        MacOSPlatform,
        "is_process_running",
        lambda self, name: next(states),
    )
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return completed()

    monkeypatch.setattr("gideon.platforms.macos.platform.subprocess.run", fake_run)
    MacOSPlatform().stop_process("Finder")

    assert calls == [["pkill", "-x", "Finder"]]


def test_macos_process_name_rejects_paths_and_options():
    with pytest.raises(ValueError):
        MacOSPlatform().is_process_running("/Applications/Finder.app")
    with pytest.raises(ValueError):
        MacOSPlatform().stop_process("-signal")


def test_windows_application_search_uses_bounded_candidates(tmp_path, monkeypatch):
    local = tmp_path / "Local"
    program_files = tmp_path / "ProgramFiles"
    app_dir = program_files / "ExampleApp"
    app_dir.mkdir(parents=True)
    executable = app_dir / "ExampleApp.exe"
    executable.write_text("", encoding="utf-8")

    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("ProgramFiles", str(program_files))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "ProgramFilesX86"))

    assert WindowsPlatform()._find_installed_executable("ExampleApp") == executable


def test_windows_application_search_does_not_recurse(tmp_path, monkeypatch):
    root = tmp_path / "ProgramFiles"
    deep = root / "Vendor" / "Nested" / "App"
    deep.mkdir(parents=True)
    (deep / "DeepApp.exe").write_text("", encoding="utf-8")

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("ProgramFiles", str(root))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "ProgramFilesX86"))

    assert WindowsPlatform()._find_installed_executable("DeepApp") is None


def test_windows_url_validation_rejects_non_web_schemes():
    with pytest.raises(ValueError):
        WindowsPlatform().open_url("file:///C:/Windows/win.ini")
    with pytest.raises(ValueError):
        WindowsPlatform().open_url("javascript:alert(1)")


def test_windows_open_url_reports_browser_failure(monkeypatch):
    monkeypatch.setattr(
        "webbrowser.open",
        lambda url: False,
    )
    with pytest.raises(RuntimeError, match="Could not open URL"):
        WindowsPlatform().open_url("https://example.com")


def test_macos_url_validation_rejects_non_web_schemes():
    with pytest.raises(ValueError):
        MacOSPlatform().open_url("file:///etc/passwd")


def test_macos_open_url_checks_open_command(monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return completed()

    monkeypatch.setattr("gideon.platforms.macos.platform.subprocess.run", fake_run)
    MacOSPlatform().open_url("https://example.com")

    assert calls == [["open", "https://example.com"]]


def test_macos_open_url_wraps_command_failure(monkeypatch):
    def fake_run(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args[0], stderr="open failed")

    import subprocess
    monkeypatch.setattr("gideon.platforms.macos.platform.subprocess.run", fake_run)
    with pytest.raises(RuntimeError, match="Could not open URL"):
        MacOSPlatform().open_url("https://example.com")
