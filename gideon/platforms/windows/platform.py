import os
import shutil
import subprocess
from urllib.parse import urlsplit
from pathlib import Path

from gideon.platforms.base import Platform


class WindowsPlatform(Platform):
    """Реализация платформы Gideon для Windows."""

    def open_application(self, application: str) -> None:
        application = application.strip()

        if not application:
            raise ValueError("Application name cannot be empty.")

        path = Path(application).expanduser()

        # 1. Пользователь передал полный или относительный путь.
        if path.is_file():
            os.startfile(str(path.resolve()))
            return

        # 2. Приложение доступно через PATH.
        executable = shutil.which(application)

        if executable:
            subprocess.Popen([executable])
            return

        # 3. Поиск по стандартным каталогам Windows.
        executable = self._find_installed_executable(application)

        if executable is not None:
            os.startfile(str(executable))
            return

        # 4. Поиск зарегистрированных приложений в меню «Пуск».
        app_id = self._find_start_menu_application(application)

        if app_id is not None:
            subprocess.Popen(
                [
                    "explorer.exe",
                    f"shell:AppsFolder\\{app_id}",
                ]
            )
            return

        raise FileNotFoundError(
            f"Application '{application}' was not found."
        )

    def _find_installed_executable(
        self,
        application: str,
    ) -> Path | None:
        """Find an executable using bounded, predictable filesystem checks.

        Avoid recursive scans of Program Files and user profile directories:
        those trees can contain hundreds of thousands of files.
        """
        app_name = Path(application).stem
        roots = [
            Path(os.environ.get("LOCALAPPDATA", "")),
            Path(os.environ.get("APPDATA", "")),
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")),
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")),
        ]

        candidates: list[Path] = []
        for root in roots:
            if not str(root):
                continue
            # Common layouts: <root>/<app>.exe and <root>/<app>/<app>.exe.
            candidates.extend((
                root / f"{app_name}.exe",
                root / app_name / f"{app_name}.exe",
            ))

        # A few well-known applications use non-standard installation paths.
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(
                Path(local_app_data) / "Programs" / app_name / f"{app_name}.exe"
            )
        app_data = os.environ.get("APPDATA")
        if app_data and self._normalize_application_name(application) == "telegram":
            candidates.append(
                Path(app_data) / "Telegram Desktop" / "Telegram.exe"
            )

        for candidate in candidates:
            try:
                if candidate.is_file():
                    return candidate
            except OSError:
                continue

        return None

    def _find_start_menu_application(
        self,
        application: str,
    ) -> str | None:
        target = self._normalize_application_name(application)

        script = (
            "Get-StartApps | "
            "Select-Object Name, AppID | "
            "ConvertTo-Json -Compress"
        )

        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                script,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

        if result.returncode != 0 or not result.stdout.strip():
            return None

        import json

        try:
            apps = json.loads(result.stdout)
        except json.JSONDecodeError:
            return None

        if isinstance(apps, dict):
            apps = [apps]

        for app in apps:
            name = app.get("Name", "")
            app_id = app.get("AppID", "")

            if (
                self._normalize_application_name(name) == target
                and app_id
            ):
                return app_id

        return None

    @staticmethod
    def _normalize_application_name(application: str) -> str:
        return (
            Path(application).stem
            .lower()
            .replace(" ", "")
            .replace("-", "")
            .replace("_", "")
        )

    @staticmethod
    def _validate_process_name(process: str) -> str:
        if not isinstance(process, str) or not process.strip():
            raise ValueError("Process name cannot be empty.")

        process = process.strip()
        if "/" in process or "\\" in process or any(char in process for char in "*?\"<>|"):
            raise ValueError("Provide a process name, not a path or wildcard.")

        if not process.lower().endswith(".exe"):
            process += ".exe"

        return process

    def is_process_running(self, process: str) -> bool:
        process = self._validate_process_name(process)
        result = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {process}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )

        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "Could not query running processes.")

        import csv
        from io import StringIO

        rows = csv.reader(StringIO(result.stdout))
        return any(row and row[0].lower() == process.lower() for row in rows)

    def stop_process(self, process: str) -> None:
        process = self._validate_process_name(process)

        if not self.is_process_running(process):
            raise ProcessLookupError(f"Process is not running: {process}")

        result = subprocess.run(
            ["taskkill", "/IM", process, "/F"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

        if result.returncode != 0:
            details = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(details or f"Could not stop process: {process}")

        if self.is_process_running(process):
            raise RuntimeError(f"Process is still running after stop request: {process}")

    def open_url(self, url: str) -> None:
        import webbrowser

        url = self._validate_url(url)
        if not webbrowser.open(url):
            raise RuntimeError(f"Could not open URL: {url}")

    @staticmethod
    def _validate_url(url: str) -> str:
        if not isinstance(url, str) or not url.strip():
            raise ValueError("URL cannot be empty.")
        url = url.strip()
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Only absolute HTTP and HTTPS URLs are supported.")
        return url
