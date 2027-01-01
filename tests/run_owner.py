"""Private, fixed read-only report. Verify the archive separately before use."""
from hashlib import sha256
from pathlib import Path
import sys


def main():
    if (not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode
            or sys.argv[1:] != ["--owner"]):
        print('{"error":"invalid_invocation","admitted":false}')
        return 2
    try:
        with Path(__file__).with_name("ollama_report.py").open("rb") as source:
            data = source.read(8193)
        if sha256(data).hexdigest() != "994a79f8e19b4a4d745fbe901ca02bedc60f7b2963e0b078db7e22319c3b2239":
            raise ValueError
    except (OSError, ValueError):
        print('{"error":"invalid_package","admitted":false}')
        return 2
    # Run exactly the checked bytes. Never re-open the path for execution.
    module = {"__name__": "pinned_report"}
    exec(compile(data, "ollama_report.py", "exec"), module)
    return module["main"](["--owner"])


if __name__ == "__main__":
    raise SystemExit(main())
