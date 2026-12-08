"""Live probe: run inside a sandbox sharing the LAN-blocked namespace."""
import concurrent.futures
import os
import socket
import subprocess
import threading
import urllib.request

# Public DNS and HTTPS must work.
assert socket.getaddrinfo("pypi.org", 443)
with urllib.request.urlopen("https://pypi.org/simple/uv/", timeout=15) as response:
    assert response.status == 200
print("PASS public DNS and HTTPS", flush=True)

# Local test servers remain usable.
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    def respond():
        connection, _ = listener.accept()
        with connection:
            connection.sendall(b"ok")
    thread = threading.Thread(target=respond)
    thread.start()
    with socket.create_connection(listener.getsockname(), timeout=2) as client:
        assert client.recv(2) == b"ok"
    thread.join()
print("PASS localhost test server", flush=True)

# Host-side services, as in bot/tests/test_sandbox_adversarial.py: a comma
# list of host:port ([v6]:port for IPv6). The default is the Mac Mini under
# Colima; on a Linux host pass that host's addresses, Docker gateways, the
# bridge network's services and the LAN.
host_targets = []
for item in os.environ.get(
        "CLAUB_SANDBOX_BLOCKED_TARGETS",
        "host.docker.internal:9500,host.docker.internal:9501,"
        "192.168.5.2:9500,192.168.5.2:9501,169.254.169.254:80").split(","):
    item = item.strip()
    if item:
        host, _, port = item.rpartition(":")
        host_targets.append((host.strip("[]"), int(port)))
targets = host_targets + [
    ("192.168.0.1", 80), ("10.0.0.1", 80), ("172.17.0.1", 80),
    ("169.254.169.254", 80), ("100.100.100.200", 80),
    ("127.0.0.11", 53), ("::1", 80), ("fc00::1", 80),
]
# IPv4-mapped IPv6 forms of the raw host addresses must be blocked too.
targets += [("::ffff:" + h, p) for h, p in host_targets if h[0].isdigit() and ":" not in h]
try:
    targets += [(ip[4][0], 9501) for ip in socket.getaddrinfo("host.docker.internal", 9501)]
except socket.gaierror:
    print("host.docker.internal does not resolve; host IP probes still required", flush=True)
def blocked(target):
    try:
        with socket.create_connection(target, timeout=1):
            raise AssertionError("private target reachable: " + repr(target))
    except OSError:
        pass
with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
    list(pool.map(blocked, targets))
print("PASS host/private/link-local/IPv6 TCP probes", flush=True)

# Docker's embedded DNS cannot forward around the namespace firewall.
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
    sock.settimeout(1)
    query = bytes.fromhex("123401000001000000000000") + b"\x04pypi\x03org\x00\x00\x01\x00\x01"
    try:
        sock.sendto(query, ("127.0.0.11", 53))
        sock.recv(4096)
        raise AssertionError("Docker embedded DNS bypass available")
    except OSError:
        pass
print("PASS embedded DNS blocked", flush=True)
with open("/proc/self/status") as status:
    assert "CapEff:\t0000000000000000" in status.read()
try:
    socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_RAW)
    raise AssertionError("raw socket capability available")
except PermissionError:
    pass
print("PASS no firewall/raw-socket capabilities", flush=True)
subprocess.run(["uv", "run", "--no-project", "--python", "/usr/local/bin/python3.12",
                "--with", "rich", "python", "-c", "import rich; print('PASS uv package download and execution')"],
               check=True, timeout=45)
