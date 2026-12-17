import subprocess
from urllib.parse import urlsplit

from gideon.platforms.base import Platform


class MacOSPlatform(Platform):
    """
    Реализация платформы Gideon для macOS.
    """

    def open_application(self, application: str) -> None:
        application = application.strip()

        if not application:
            raise ValueError(
                "Application name cannot be empty."
            )

        try:
            subprocess.run(
                ["open", "-a", application],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError(f"Could not open application '{application}': {error}") from error

    def open_url(self, url: str) -> None:
        url = url.strip()

        if not url:
            raise ValueError("URL cannot be empty.")
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Only absolute HTTP and HTTPS URLs are supported.")

        try:
            subprocess.run(
                ["open", url],
                check=True,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError(f"Could not open URL '{url}': {error}") from error

    @staticmethod
    def _validate_process_name(process: str) -> str:
        if not isinstance(process, str) or not process.strip():
            raise ValueError("Process name cannot be empty.")

        process = process.strip()
        if process.startswith("-") or "/" in process:
            raise ValueError("Provide a process name, not a path or option.")

        return process

    def is_process_running(self, process: str) -> bool:
        process = self._validate_process_name(process)
        result = subprocess.run(
            ["pgrep", "-x", process],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )

        if result.returncode == 0:
            return True
        if result.returncode == 1:
            return False
        raise RuntimeError(result.stderr.strip() or "Could not query running processes.")

    def stop_process(self, process: str) -> None:
        process = self._validate_process_name(process)

        if not self.is_process_running(process):
            raise ProcessLookupError(f"Process is not running: {process}")

        result = subprocess.run(
            ["pkill", "-x", process],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )

        if result.returncode == 1:
            raise ProcessLookupError(f"Process is no longer running: {process}")
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or f"Could not stop process: {process}")

        if self.is_process_running(process):
            raise RuntimeError(f"Process is still running after stop request: {process}")
