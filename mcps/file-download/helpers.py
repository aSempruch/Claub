"""Validation helpers for the file-download MCP server.

All functions here are pure (no network beyond DNS resolution, no global state)
so they can be unit-tested directly. Security lives here: workspace path
confinement, protected-directory exclusion, URL scheme allow-listing, SSRF
blocking, and download size capping.
"""

import ipaddress
import os
import socket
from typing import Iterable
from urllib.parse import urlparse

# Directories an agent must never be able to write into via a download, because
# files placed there can become live without a shell (git hooks fire on commit;
# .claude/ and topic skills/subagents/ contents are picked up as config, skills
# and subagents).
PROTECTED_DIRS = frozenset({".git", ".claude"})
TOPIC_PROTECTED_DIRS = frozenset({"skills", "subagents"})


def _is_protected(parts: list[str]) -> bool:
    if any(part in PROTECTED_DIRS for part in parts):
        return True
    if parts and parts[0] in TOPIC_PROTECTED_DIRS:
        return True
    if len(parts) >= 3 and parts[0] == "topics" and parts[2] in TOPIC_PROTECTED_DIRS:
        return True
    if len(parts) >= 5 and parts[0] == "machines" and parts[2] == "topics" and parts[4] in TOPIC_PROTECTED_DIRS:
        return True
    return False

ALLOWED_SCHEMES = frozenset({"http", "https"})

# Hostnames that resolve to the host, Claub's services or other containers and
# must never be fetched, blocked by name before any lookup.
BLOCKED_HOSTNAMES = frozenset({"host.docker.internal", "mac-link", "exec-bridge"})
BLOCKED_SUFFIXES = (".claub",)


def resolve_safe_dest(file_path: str, workspace_dir: str, base_dir: str | None = None) -> str:
    """Resolve a download destination relative to *base_dir* (default the workspace), inside the workspace.

    Returns the absolute path to write to. Raises ValueError if the path is
    empty, escapes the workspace (traversal, absolute, or via symlink), targets
    a protected directory, or names an existing directory.
    """
    if not file_path or not file_path.strip():
        raise ValueError("Destination path is empty")

    workspace_dir = os.path.realpath(workspace_dir)
    base_dir = os.path.realpath(base_dir) if base_dir else workspace_dir
    resolved = os.path.realpath(os.path.join(base_dir, file_path))

    if resolved != workspace_dir and not resolved.startswith(workspace_dir + os.sep):
        raise ValueError("Destination escapes the workspace directory")

    rel = os.path.relpath(resolved, workspace_dir)
    components = rel.split(os.sep)
    if _is_protected(components):
        raise ValueError("Destination is inside a protected directory")

    if os.path.isdir(resolved):
        raise ValueError("Destination is an existing directory")

    return resolved


def validate_url(url: str) -> None:
    """Validate the URL scheme and that a host is present.

    Raises ValueError for non-http(s) schemes or a missing host. Does NOT do
    SSRF resolution — call resolve_allowed on the host for that.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise ValueError(f"URL scheme must be http or https, got '{parsed.scheme}'")
    if not parsed.hostname:
        raise ValueError("URL has no host")


# NAT64 prefixes (RFC 6052 well-known, RFC 8215 local-use): the last 32 bits
# are the IPv4 address a NAT64 gateway would connect to.
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv4-mapped, 6to4 or NAT64 address reaches, if any."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if any(ip in net for net in _NAT64):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def is_blocked_ip(ip_str: str) -> bool:
    """True unless the IP is a globally routable unicast address.

    Blocks anything ``ipaddress`` does not call global (private, loopback,
    link-local, CGNAT, benchmarking, documentation, reserved, ...), plus
    multicast and unspecified. An IPv6 address that embeds an IPv4 one
    (IPv4-mapped, 6to4, NAT64) is judged by the embedded address, the one the
    connection reaches.
    """
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = _embedded_ipv4(ip)
        if embedded is not None:
            return is_blocked_ip(str(embedded))  # the address the connection reaches
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def resolve_allowed(host: str) -> str:
    """Resolve *host* and return the address to connect to; ValueError if it is blocked.

    Blocks special Docker names by name, then resolves every A/AAAA record and
    blocks if any resolved address is not globally routable (defends against a
    public name that resolves to an internal IP). The caller must connect to
    the returned address itself, not resolve the name again: a second lookup
    may answer differently (DNS rebinding).
    """
    name = host.lower().rstrip(".")
    if name in BLOCKED_HOSTNAMES or name.endswith(BLOCKED_SUFFIXES):
        raise ValueError(f"Host '{host}' is blocked")

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        raise ValueError(f"Could not resolve host '{host}': {e}") from e
    if not infos:
        raise ValueError(f"Could not resolve host '{host}'")

    for info in infos:
        ip_str = info[4][0]
        if is_blocked_ip(ip_str):
            raise ValueError(
                f"Host '{host}' resolves to a blocked address ({ip_str})"
            )
    return infos[0][4][0]


def read_capped(chunks: Iterable[bytes], max_bytes: int) -> bytes:
    """Concatenate byte chunks, raising ValueError if the total exceeds
    max_bytes. Used to stream a download with a hard size ceiling."""
    out = bytearray()
    for chunk in chunks:
        out.extend(chunk)
        if len(out) > max_bytes:
            raise ValueError(f"Download too large (exceeds {max_bytes} bytes)")
    return bytes(out)
