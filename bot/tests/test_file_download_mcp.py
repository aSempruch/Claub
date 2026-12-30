"""Tests for the file-download MCP server (Sam instance).

Security-critical helpers (path confinement, SSRF blocking, scheme validation,
size capping) live in helpers.py with no module-level side effects, so they can
be imported and unit-tested directly. The download itself (server.py) runs
against local HTTP(S) servers with a faked resolver, never the internet.
"""

import os
import socket
import sys

import pytest

# MCP is baked into the image from the repo's mcps/ dir (COPY mcps/ /app/mcps/).
# Load helpers.py under a unique module name — several MCPs have a helpers.py,
# so a bare `import helpers` resolves to whichever MCP's test imported first.
import importlib.util

_FILE_DOWNLOAD_DIR = os.path.join(
    os.path.dirname(__file__), "..", "..", "mcps", "file-download"
)
_spec = importlib.util.spec_from_file_location(
    "file_download_helpers", os.path.join(_FILE_DOWNLOAD_DIR, "helpers.py")
)
_helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helpers)
resolve_allowed = _helpers.resolve_allowed
is_blocked_ip = _helpers.is_blocked_ip
read_capped = _helpers.read_capped
resolve_safe_dest = _helpers.resolve_safe_dest
validate_url = _helpers.validate_url


class TestResolveSafeDest:
    def test_valid_relative_path(self, tmp_path):
        workspace = str(tmp_path)
        assert resolve_safe_dest("img.png", workspace) == str(tmp_path / "img.png")

    def test_subdirectory_path_not_yet_existing(self, tmp_path):
        workspace = str(tmp_path)
        # Parent dir need not exist yet — the server creates it after validation.
        assert resolve_safe_dest("downloads/a/img.png", workspace) == str(
            tmp_path / "downloads" / "a" / "img.png"
        )

    def test_rejects_empty(self, tmp_path):
        with pytest.raises(ValueError, match="empty"):
            resolve_safe_dest("", str(tmp_path))

    def test_rejects_path_traversal(self, tmp_path):
        with pytest.raises(ValueError, match="escapes"):
            resolve_safe_dest("../../etc/passwd", str(tmp_path))

    def test_rejects_absolute_escape(self, tmp_path):
        with pytest.raises(ValueError, match="escapes"):
            resolve_safe_dest("/etc/passwd", str(tmp_path))

    def test_rejects_git_dir(self, tmp_path):
        with pytest.raises(ValueError, match="protected"):
            resolve_safe_dest(".git/hooks/pre-commit", str(tmp_path))

    def test_rejects_protected_authoring_dirs(self, tmp_path):
        for p in (".claude/x", "skills/s.md", "subagents/a.md", "topics/t/skills/s.md", "topics/t/subagents/a.md"):
            with pytest.raises(ValueError, match="protected"):
                resolve_safe_dest(p, str(tmp_path))

    def test_allows_nested_skills_dir_in_a_project(self, tmp_path):
        dest = resolve_safe_dest("topics/dev/project/skills/out.png", str(tmp_path))
        assert dest.endswith("/topics/dev/project/skills/out.png")

    def test_rejects_protected_dir_when_nested(self, tmp_path):
        with pytest.raises(ValueError, match="protected"):
            resolve_safe_dest("sub/.git/config", str(tmp_path))

    def test_rejects_symlink_escape(self, tmp_path):
        workspace = str(tmp_path)
        outside = tmp_path.parent / "outside"
        outside.mkdir()
        link = tmp_path / "escape"
        link.symlink_to(outside)
        with pytest.raises(ValueError, match="escapes"):
            resolve_safe_dest("escape/loot.bin", workspace)

    def test_rejects_existing_directory_target(self, tmp_path):
        (tmp_path / "adir").mkdir()
        with pytest.raises(ValueError, match="directory"):
            resolve_safe_dest("adir", str(tmp_path))


class TestIsBlockedIp:
    @pytest.mark.parametrize(
        "ip",
        [
            "127.0.0.1",
            "::1",
            "10.0.0.1",
            "192.168.1.1",
            "172.16.0.1",
            "169.254.169.254",  # cloud metadata
            "0.0.0.0",
        ],
    )
    def test_blocks_non_public(self, ip):
        assert is_blocked_ip(ip) is True

    @pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "93.184.216.34"])
    def test_allows_public(self, ip):
        assert is_blocked_ip(ip) is False

    @pytest.mark.parametrize(
        "ip",
        [
            "100.64.0.1",  # carrier-grade NAT
            "192.0.0.8",
            "198.18.0.1",  # benchmarking
            "255.255.255.255",
            "224.0.0.1",
            "ff0e::1",  # global-scope multicast
            "fc00::1",
            "fe80::1",
            "2001:db8::1",
            "::ffff:127.0.0.1",  # IPv4-mapped
            "::ffff:169.254.169.254",
            "64:ff9b::7f00:1",  # NAT64 of 127.0.0.1
            "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
            "64:ff9b:1::a00:1",  # local-use NAT64
            "2002:7f00:1::",  # 6to4 of 127.0.0.1
        ],
    )
    def test_blocks_everything_not_globally_routable(self, ip):
        assert is_blocked_ip(ip) is True

    @pytest.mark.parametrize("ip", ["::ffff:8.8.8.8", "64:ff9b::808:808", "2606:4700::1111"])
    def test_allows_public_behind_mapping(self, ip):
        assert is_blocked_ip(ip) is False


class TestValidateUrl:
    def test_accepts_http(self):
        validate_url("http://example.com/a.png")

    def test_accepts_https(self):
        validate_url("https://example.com/a.png")

    def test_rejects_file_scheme(self):
        with pytest.raises(ValueError, match="scheme"):
            validate_url("file:///etc/passwd")

    def test_rejects_ftp_scheme(self):
        with pytest.raises(ValueError, match="scheme"):
            validate_url("ftp://example.com/a")

    def test_rejects_missing_host(self):
        with pytest.raises(ValueError, match="host"):
            validate_url("http:///nohost")


class TestResolveAllowed:
    @pytest.mark.parametrize(
        "host",
        ["127.0.0.1", "localhost", "10.0.0.1", "169.254.169.254", "host.docker.internal"],
    )
    def test_blocks_internal(self, host):
        with pytest.raises(ValueError, match="blocked"):
            resolve_allowed(host)

    @pytest.mark.parametrize(
        "host",
        ["host.docker.internal", "HOST.DOCKER.INTERNAL", "mac-link", "Mac-Link.",
         "exec-bridge", "bridge.claub", "voice.mac-link.claub"],
    )
    def test_blocks_claub_service_names_by_name(self, host):
        # By name, before any lookup: they resolve only where Claub runs.
        with pytest.raises(ValueError, match="is blocked"):
            resolve_allowed(host)

    def test_allows_public_ip_literal(self):
        # Literal public IP resolves offline; it is the address to connect to.
        assert resolve_allowed("8.8.8.8") == "8.8.8.8"

    def test_one_blocked_record_blocks_the_host(self, monkeypatch):
        records = [(socket.AF_INET, 1, 6, "", ("8.8.8.8", 0)), (socket.AF_INET, 1, 6, "", ("10.0.0.1", 0))]
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: records)
        with pytest.raises(ValueError, match="blocked"):
            resolve_allowed("mixed.test")


class TestReadCapped:
    def test_under_limit(self):
        assert read_capped([b"abc", b"def"], 10) == b"abcdef"

    def test_at_limit(self):
        assert read_capped([b"abcde", b"fghij"], 10) == b"abcdefghij"

    def test_over_limit_raises(self):
        with pytest.raises(ValueError, match="too large"):
            read_capped([b"a" * 6, b"b" * 6], 10)


def test_a_destination_is_relative_to_the_top_folder_and_confined_to_the_workspace(tmp_path):
    ws = tmp_path / "workspace"
    top = ws / "topics" / "main-abc123"
    top.mkdir(parents=True)
    assert resolve_safe_dest("d/x.pdf", str(ws), str(top)) == os.path.realpath(top / "d" / "x.pdf")
    assert resolve_safe_dest("../other/x", str(ws), str(top)) == os.path.realpath(ws / "topics" / "other" / "x")
    with pytest.raises(ValueError, match="escapes"):
        resolve_safe_dest("../../../x", str(ws), str(top))


# --- The download itself, against local servers ------------------------------------------

import datetime
import http.server
import ssl
import threading
from pathlib import Path

import json as _json


def _load_server(monkeypatch, workspace: Path):
    monkeypatch.setenv("CLAUB_AGENT_NAME", "main")
    monkeypatch.setenv("CLAUB_WORKSPACE", str(workspace))
    monkeypatch.setenv("CLAUB_TOP_DIR", str(workspace))
    monkeypatch.delitem(sys.modules, "helpers", raising=False)
    sys.path.insert(0, _FILE_DOWNLOAD_DIR)
    try:
        spec = importlib.util.spec_from_file_location("file_download_server", os.path.join(_FILE_DOWNLOAD_DIR, "server.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(_FILE_DOWNLOAD_DIR)
        sys.modules.pop("helpers", None)


class _Handler(http.server.BaseHTTPRequestHandler):
    routes: dict = {}

    def do_GET(self):
        route = self.server.routes.get(self.path)
        self.server.seen.append((self.path, self.headers.get("Host")))
        if route is None:
            self.send_response(404)
            self.end_headers()
            return
        status, headers, body = route
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _serve(address: str, port: int, routes: dict, tls: ssl.SSLContext | None = None):
    httpd = http.server.ThreadingHTTPServer((address, port), _Handler)
    httpd.routes = routes
    httpd.seen = []
    if tls is not None:
        httpd.socket = tls.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


@pytest.fixture
def servers():
    started = []

    def start(address, port, routes, tls=None):
        httpd = _serve(address, port, routes, tls)
        started.append(httpd)
        return httpd

    yield start
    for httpd in started:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def fake_dns(monkeypatch):
    """Names -> lists of addresses, one list per lookup (the last repeats), for every resolver in the process."""
    table: dict[str, list[list[str]]] = {}
    calls: dict[str, int] = {}
    real = socket.getaddrinfo

    def getaddrinfo(host, port, *args, **kwargs):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in table:
            return real(host, port, *args, **kwargs)
        n = calls.get(name, 0)
        calls[name] = n + 1
        answers = table[name][min(n, len(table[name]) - 1)]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0)) for ip in answers]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return table


@pytest.fixture
def server_mod(monkeypatch, tmp_path):
    mod = _load_server(monkeypatch, tmp_path)
    # Loopback stands in for the internet here: 127.0.0.1 is "public", 127.0.0.2 is the internal service.
    monkeypatch.setitem(mod.resolve_allowed.__globals__, "is_blocked_ip", lambda ip: ip != "127.0.0.1")
    return mod


def _download(mod, url, dest="out.bin"):
    return _json.loads(mod.download_file(url, dest))


def test_a_plain_download_works(server_mod, servers, fake_dns, tmp_path):
    public = servers("127.0.0.1", 0, {"/f": (200, {"Content-Type": "text/plain"}, b"hello")})
    fake_dns["files.test"] = [["127.0.0.1"]]
    result = _download(server_mod, f"http://files.test:{public.server_port}/f")
    assert result["success"], result
    assert (tmp_path / "out.bin").read_bytes() == b"hello"
    assert public.seen == [("/f", f"files.test:{public.server_port}")]


def test_the_connection_goes_to_the_address_that_was_checked(server_mod, servers, fake_dns, tmp_path):
    """DNS rebinding: the first lookup answers a public address, every later one the internal service."""
    public = servers("127.0.0.1", 0, {"/f": (200, {}, b"public")})
    internal = servers("127.0.0.2", public.server_port, {"/f": (200, {}, b"SECRET")})
    fake_dns["rebind.test"] = [["127.0.0.1"], ["127.0.0.2"]]
    result = _download(server_mod, f"http://rebind.test:{public.server_port}/f")
    assert result["success"], result
    assert (tmp_path / "out.bin").read_bytes() == b"public"
    assert internal.seen == []


def test_every_redirect_hop_is_checked_and_pinned(server_mod, servers, fake_dns, tmp_path):
    public = servers("127.0.0.1", 0, {})
    port = public.server_port
    internal = servers("127.0.0.2", port, {"/f": (200, {}, b"SECRET")})
    public.routes.update({
        "/to-internal": (302, {"Location": f"http://internal.test:{port}/f"}, b""),
        "/to-rebind": (302, {"Location": f"http://rebind.test:{port}/f"}, b""),
        "/relative": (302, {"Location": "/f"}, b""),
        "/f": (200, {}, b"public"),
    })
    fake_dns["files.test"] = [["127.0.0.1"]]
    fake_dns["internal.test"] = [["127.0.0.2"]]
    fake_dns["rebind.test"] = [["127.0.0.1"], ["127.0.0.2"]]

    blocked = _download(server_mod, f"http://files.test:{port}/to-internal")
    assert blocked["success"] is False and "blocked" in blocked["error"]

    rebound = _download(server_mod, f"http://files.test:{port}/to-rebind")
    assert rebound["success"], rebound
    assert (tmp_path / "out.bin").read_bytes() == b"public"

    relative = _download(server_mod, f"http://files.test:{port}/relative", "rel.bin")
    assert relative["success"], relative
    assert (tmp_path / "rel.bin").read_bytes() == b"public"
    # A relative Location stays on the original name, not the address it was pinned to.
    assert ("/f", f"files.test:{port}") in public.seen
    assert internal.seen == []


def _self_signed(tmp_path: Path, name: str) -> tuple[Path, Path]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject).issuer_name(subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5)).not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return cert_path, key_path


def test_https_to_a_pinned_address_verifies_the_name(server_mod, servers, fake_dns, tmp_path, monkeypatch):
    """TLS goes to the checked address with the original name as SNI and for certificate checking."""
    certs = tmp_path / "certs"
    certs.mkdir()
    cert, key = _self_signed(certs, "files.test")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    seen_sni = []
    tls.sni_callback = lambda sock, name, ctx: seen_sni.append(name)
    public = servers("127.0.0.1", 0, {"/f": (200, {}, b"secure")}, tls)
    fake_dns["files.test"] = [["127.0.0.1"]]
    fake_dns["other.test"] = [["127.0.0.1"]]
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))

    result = _download(server_mod, f"https://files.test:{public.server_port}/f")
    assert result["success"], result
    assert (tmp_path / "out.bin").read_bytes() == b"secure"
    assert seen_sni == ["files.test"]

    wrong = _download(server_mod, f"https://other.test:{public.server_port}/f", "wrong.bin")
    assert wrong["success"] is False
    assert not (tmp_path / "wrong.bin").exists()
