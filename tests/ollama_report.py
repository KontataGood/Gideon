"""Offline diagnostic only. Never grants permission or contacts a service."""
import json
import struct
import sys

VERSION = "0.40.26"
DIGEST = "359d7dd4bcdab3d86b87d73ac27966f4dbb9f5efdfcc75d34a8764a09474fae7"
PORT = 11435
LIMIT = 1024 * 1024


def _rows(raw, family):
    # MIB_TCPROW_OWNER_PID and MIB_TCP6ROW_OWNER_PID, Windows DWORD layout.
    stride, port, owner = {2: (24, 8, 20), 23: (56, 20, 52)}[family]
    if not 4 <= len(raw) <= LIMIT:
        raise ValueError
    count, = struct.unpack_from("<I", raw)
    # The supplied allocation may exceed the table. Only dwNumEntries
    # describes rows. Refuse truncation and any non-zero trailing data.
    end = 4 + count * stride
    if end > len(raw) or any(raw[end:]):
        raise ValueError("Invalid TCP table extent")
    for start in range(4, end, stride):
        if struct.unpack_from(">H", raw, start + port)[0] == PORT:
            exact = family == 2 and raw[start + 4:start + 8] == b"\x7f\0\0\1"
            yield exact, struct.unpack_from("<I", raw, start + owner)[0]


def _listeners():
    import ctypes as c

    # System32 only. TCP_TABLE_OWNER_PID_LISTENER = 3, no connection rows.
    read = c.WinDLL("iphlpapi.dll", winmode=0x800).GetExtendedTcpTable
    read.argtypes = [c.c_void_p, c.POINTER(c.c_uint32), c.c_int, c.c_uint32, c.c_int, c.c_uint32]
    read.restype = c.c_uint32
    rows = []
    for family in (2, 23):
        size = c.c_uint32()
        if read(None, c.byref(size), 0, family, 3, 0) != 122 or not 4 <= size.value <= LIMIT:
            raise OSError("TCP table size unavailable")
        buf = c.create_string_buffer(size.value)
        if read(buf, c.byref(size), 0, family, 3, 0) or size.value > len(buf):
            raise OSError("TCP table read failed")
        rows.extend(_rows(buf.raw[:size.value], family))
    return rows


def _binding(read):
    try:
        first, second = read(), read()
    except (AttributeError, ImportError, OSError, ValueError, struct.error):
        return "unknown"
    if first != second:
        return "changed"
    if not first:
        return "absent"
    if len(first) != 1 or not first[0][0]:
        return "unexpected_binding"
    return "loopback_observed" if first[0][1] else "unknown"


def main(args):
    report = dict(schema=1, expected_version=VERSION, expected_model="qwen3:4b",
                  expected_digest=DIGEST, expected_endpoint="127.0.0.1:11435",
                  reported_version="unknown", reported_digest="unknown",
                  reported_offline="unknown", identity="unverified",
                  isolation="unverified", admitted=False)
    if args:
        if (len(args) != 4 or args[0] != "--reported"
                or args[3] not in ("yes", "no", "unknown")):
            print('{"schema":1,"error":"invalid_arguments","admitted":false}')
            return 2
        report.update(reported_version="match" if args[1] == VERSION else "mismatch",
                      reported_digest="match" if args[2] == DIGEST else "mismatch",
                      reported_offline=args[3])
    report["listener"] = _binding(_listeners) if sys.platform == "win32" else "unsupported"
    print(json.dumps(report, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
