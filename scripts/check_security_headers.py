"""Report duplicate, contradictory, or multi-line security headers on a deployed URL.

    python -m scripts.check_security_headers https://savegeo.len.co.id/api/live

Exit status 1 when a problem is found, so it can gate an nginx change. Only header
names and a verdict are printed; values are shown for the security headers only.
"""
from __future__ import annotations

import socket
import ssl
import sys
from collections import defaultdict
from urllib.parse import urlsplit

SECURITY_HEADERS = {
    "content-security-policy", "strict-transport-security", "x-frame-options", "x-content-type-options",
    "referrer-policy", "permissions-policy", "x-xss-protection", "cross-origin-opener-policy",
}


def fetch_raw_headers(url: str, timeout: float = 15.0) -> list[tuple[str, str]]:
    """Return headers as sent, keeping repeats and folded lines (an HTTP client library would merge them)."""
    parts = urlsplit(url)
    host, port = parts.hostname or "", parts.port or (443 if parts.scheme == "https" else 80)
    request = f"GET {parts.path or '/'}{'?' + parts.query if parts.query else ''} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\nUser-Agent: savegeo-header-check\r\n\r\n"
    raw = socket.create_connection((host, port), timeout=timeout)
    if parts.scheme == "https":
        raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    with raw:
        raw.sendall(request.encode("ascii"))
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 65536:
            chunk = raw.recv(4096)
            if not chunk:
                break
            data += chunk
    return parse_header_block(data.split(b"\r\n\r\n", 1)[0].decode("latin-1"))


def parse_header_block(block: str) -> list[tuple[str, str]]:
    headers: list[tuple[str, str]] = []
    for line in block.split("\r\n")[1:]:
        if line[:1] in {" ", "\t"} and headers:  # obsolete line folding: a multi-line value
            name, value = headers[-1]
            headers[-1] = (name, value + "\n" + line.strip())
        elif ":" in line:
            name, _, value = line.partition(":")
            headers.append((name.strip(), value.strip()))
    return headers


def analyse(headers: list[tuple[str, str]]) -> list[str]:
    by_name: dict[str, list[str]] = defaultdict(list)
    for name, value in headers:
        by_name[name.lower()].append(value)
    problems = []
    for name in sorted(SECURITY_HEADERS & by_name.keys()):
        values = by_name[name]
        if len(values) > 1:
            distinct = {" ".join(value.split()).lower() for value in values}
            kind = "contradictory" if len(distinct) > 1 else "duplicated"
            problems.append(f"{name}: sent {len(values)} times ({kind}): " + " | ".join(" ".join(v.split())[:90] for v in values))
        if any("\n" in value for value in values):
            problems.append(f"{name}: value spans several lines (rejected by some HTTP parsers)")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    problems = analyse(fetch_raw_headers(argv[1]))
    for problem in problems:
        print("PROBLEM", problem)
    print("OK: one value per security header" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
