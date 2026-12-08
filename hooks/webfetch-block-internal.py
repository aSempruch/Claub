#!/usr/bin/env python3
"""PreToolUse hook: block WebFetch to internal/private addresses.

Wire it in claub.yaml with hooks.pre_tool_use: tools: [WebFetch].

WebFetch's permission rules match the hostname *string*, so a deny on
`host.docker.internal` is trivially bypassed with the raw IP. This hook instead
RESOLVES the host to its numeric address(es) and rejects any that are not
globally routable (private, loopback, link-local, CGNAT, reserved, ...), closing
both the hostname and the raw-IP path, plus encoded-IP tricks
(http://2130706433/, http://0x7f000001/, IPv4-mapped IPv6), because
getaddrinfo + ipaddress canonicalize them.

LIMITATION: not airtight, by design. This checks the URL the model passed. It
does NOT follow redirects and cannot defend against DNS rebinding, because the
hook's resolution is a separate transaction from WebFetch's own fetch: a
malicious origin can serve a clean answer to any pre-flight and a
redirect-to-internal (or a rebound DNS answer) to WebFetch itself. Truly closing
that requires the fetching client to revalidate every hop against pinned IPs
(as mcps/file-download does); a pre-check hook structurally cannot. This hook is
defense-in-depth against the easy bypasses, not a complete SSRF fix.

Malformed input fails closed.
"""
import ipaddress
import json
import re
import socket
import sys
from urllib.parse import urlsplit

# Claub's own service names (mac-link, exec-bridge, *.claub) resolve to
# private addresses only where Claub runs; block them by name regardless.
BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".claub")
BLOCKED_NAMES = {"localhost", "host.docker.internal", "gateway.docker.internal",
                 "mac-link", "exec-bridge"}


class Blocked(Exception):
    pass


def check(data):
    tool = data.get("tool_name")
    tool_input = data.get("tool_input")
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        raise Blocked("malformed hook input")
    if tool != "WebFetch":
        return
    url = tool_input.get("url")
    if not isinstance(url, str):
        raise Blocked("WebFetch url must be a string")
    cleaned = re.sub(r"[\t\r\n]", "", url).strip("".join(chr(c) for c in range(0x21)))
    cleaned = cleaned.replace("\\", "/")
    if not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", cleaned):
        cleaned = "https://" + cleaned.lstrip("/")
    try:
        parts = urlsplit(cleaned)
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError as e:
        raise Blocked(f"unparseable URL ({e})")
    if parts.scheme.lower() not in ("http", "https"):
        raise Blocked(f"{parts.scheme}: URLs are not allowed")
    if not host:
        raise Blocked(f"WebFetch URL has no host: {url!r}")
    if host in BLOCKED_NAMES or host.endswith(BLOCKED_SUFFIXES):
        raise Blocked(f"{host} is an internal hostname")
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception as e:
        # Fail closed: if we cannot resolve it, we cannot vouch for it.
        raise Blocked(f"cannot resolve {host!r} ({e})")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.version == 6 and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped  # unwrap ::ffff:192.168.5.2 style
        if not ip.is_global:
            raise Blocked(f"{host} resolves to non-public address {ip}")


def main():
    try:
        check(json.load(sys.stdin))
    except Blocked as e:
        print(f"Blocked: {e}", file=sys.stderr)
        sys.exit(2)
    except Exception as e:
        print(f"Blocked: hook failed closed ({type(e).__name__}: {e})", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
