#!/usr/bin/python3
"""Small, dependency-free NAS dashboard server."""

from __future__ import annotations

import fcntl
import http.cookies
import http.server
import json
import os
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
PRIVILEGED_SOCKET = "/run/serverdash/privileged.sock"
HOST_ROOT = Path(os.environ.get("SERVERDASH_HOST_ROOT", "/"))
ALLOWED_USER = os.environ.get("SERVERDASH_ALLOWED_USER", "")
SESSION_SECONDS = 8 * 60 * 60
PORT = 8443
COOKIE_NAME = "serverdash_session"
MAX_BODY = 8192

SESSIONS: dict[str, tuple[str, float]] = {}
FAILURES: dict[str, list[float]] = {}
STATE_LOCK = threading.Lock()
CPU_PREVIOUS: tuple[int, int] | None = None
NET_PREVIOUS: tuple[str, int, int, float] | None = None
INTERNET_CACHE: tuple[float, dict] = (0.0, {})
CPU_STRESS_SECONDS = 30
CPU_STRESS_WORKER = (
    "import sys, time\n"
    "deadline = time.monotonic() + float(sys.argv[1])\n"
    "value = 1\n"
    "while time.monotonic() < deadline:\n"
    "    value = (value * 1664525 + 1013904223) & 0xffffffff\n"
)
CPU_STRESS_LOCK = threading.Lock()
CPU_STRESS_PROCESSES: list[subprocess.Popen] = []
CPU_STRESS_DEADLINE = 0.0


def read_int(path: str) -> int | None:
    try:
        return int(Path(path).read_text().strip())
    except (OSError, ValueError):
        return None


def route_info() -> tuple[str | None, str | None, str | None]:
    iface = gateway = address = None
    try:
        rows = Path("/proc/net/route").read_text().splitlines()[1:]
        for row in rows:
            fields = row.split()
            if len(fields) < 4 or fields[1] != "00000000":
                continue
            iface = fields[0]
            gateway = socket.inet_ntoa(struct.pack("<I", int(fields[2], 16)))
            break
    except (OSError, ValueError, struct.error):
        pass
    if iface:
        try:
            request = struct.pack("256s", iface.encode("utf-8")[:15])
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                response = fcntl.ioctl(sock.fileno(), 0x8915, request)
            address = socket.inet_ntoa(response[20:24])
        except OSError:
            pass
    return iface, gateway, address


def network_rates(iface: str | None) -> tuple[float, float]:
    global NET_PREVIOUS
    if not iface:
        return 0.0, 0.0
    rx = read_int(f"/sys/class/net/{iface}/statistics/rx_bytes")
    tx = read_int(f"/sys/class/net/{iface}/statistics/tx_bytes")
    now = time.monotonic()
    if rx is None or tx is None:
        return 0.0, 0.0
    with STATE_LOCK:
        old = NET_PREVIOUS
        NET_PREVIOUS = (iface, rx, tx, now)
    if not old or old[0] != iface or now <= old[3]:
        return 0.0, 0.0
    elapsed = now - old[3]
    return max(0.0, (rx - old[1]) * 8 / elapsed / 1_000_000), max(
        0.0, (tx - old[2]) * 8 / elapsed / 1_000_000
    )


def cpu_usage() -> float:
    global CPU_PREVIOUS
    try:
        fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
        values = [int(value) for value in fields]
    except (OSError, ValueError, IndexError):
        return 0.0
    total = sum(values)
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    with STATE_LOCK:
        old = CPU_PREVIOUS
        CPU_PREVIOUS = (total, idle)
    if not old or total <= old[0]:
        return 0.0
    elapsed = total - old[0]
    return round(max(0.0, min(100.0, 100 * (1 - (idle - old[1]) / elapsed))), 1)


def memory_info() -> dict:
    values: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, raw = line.split(":", 1)
            parts = raw.split()
            if parts:
                values[key] = int(parts[0]) * (1024 if len(parts) > 1 and parts[1] == "kB" else 1)
    except (OSError, ValueError):
        pass
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable", 0)
    used = max(0, total - available)
    swap_total = values.get("SwapTotal", 0)
    swap_free = values.get("SwapFree", 0)
    return {
        "total_bytes": total,
        "used_bytes": used,
        "available_bytes": available,
        "percent": round(100 * used / total, 1) if total else 0,
        "swap_total_bytes": swap_total,
        "swap_used_bytes": max(0, swap_total - swap_free),
    }


def temperature_info() -> list[dict]:
    readings = []
    for hwmon in Path("/sys/class/hwmon").glob("hwmon*"):
        try:
            chip = (hwmon / "name").read_text().strip()
        except OSError:
            chip = "Sensor"
        for input_path in hwmon.glob("temp*_input"):
            value = read_int(str(input_path))
            if value is None or value < 0 or value > 150_000:
                continue
            name = input_path.name.removesuffix("_input")
            try:
                label = (hwmon / f"{name}_label").read_text().strip()
            except OSError:
                label = chip
            readings.append({"label": label or chip, "celsius": round(value / 1000, 1)})
    return readings


def internet_info() -> dict:
    global INTERNET_CACHE
    now = time.monotonic()
    with STATE_LOCK:
        cached_at, cached = INTERNET_CACHE
    if now - cached_at < 10:
        return cached

    dns_ok = False
    try:
        socket.getaddrinfo("www.cloudflare.com", 443, type=socket.SOCK_STREAM)
        dns_ok = True
    except OSError:
        pass

    latency = None
    online = False
    start = time.monotonic()
    try:
        with socket.create_connection(("1.1.1.1", 443), timeout=1.5):
            latency = round((time.monotonic() - start) * 1000, 1)
            online = True
    except OSError:
        pass

    result = {"online": online, "latency_ms": latency, "dns_ok": dns_ok}
    with STATE_LOCK:
        INTERNET_CACHE = (now, result)
    return result


def call_privileged(action: str, **fields) -> dict:
    request = json.dumps({"action": action, **fields}, separators=(",", ":")).encode() + b"\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(12)
        sock.connect(PRIVILEGED_SOCKET)
        sock.sendall(request)
        chunks = bytearray()
        while len(chunks) < 1_000_000:
            part = sock.recv(65536)
            if not part:
                break
            chunks.extend(part)
            if b"\n" in part:
                break
    line = bytes(chunks).split(b"\n", 1)[0]
    return json.loads(line.decode("utf-8"))


def disk_info() -> dict:
    total, used, free = shutil.disk_usage(HOST_ROOT)
    try:
        device_model = Path("/sys/block/sda/device/model").read_text().strip()
    except OSError:
        device_model = "System disk"
    return {
        "device": "/dev/sda",
        "model": device_model,
        "mount": "/",
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": free,
        "percent": round(100 * used / total, 1) if total else 0,
    }


def metrics() -> dict:
    iface, gateway, local_ip = route_info()
    rx_mbps, tx_mbps = network_rates(iface)
    link_mbps = read_int(f"/sys/class/net/{iface}/speed") if iface else None
    uptime = 0
    try:
        uptime = int(float(Path("/proc/uptime").read_text().split()[0]))
    except (OSError, ValueError, IndexError):
        pass
    ops = call_privileged("ops")
    temperatures = temperature_info()
    cpu_temp = next((x["celsius"] for x in temperatures if "package" in x["label"].lower()), None)
    if cpu_temp is None:
        cpu_temp = next((x["celsius"] for x in temperatures if "core" in x["label"].lower()), None)
    power = call_privileged("power")
    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "host": socket.gethostname(),
        "cpu_percent": cpu_usage(),
        "memory": memory_info(),
        "temperature_c": cpu_temp,
        "other_temperatures": temperatures,
        "power": power,
        "uptime_seconds": uptime,
        "disk": disk_info(),
        "network": {
            "interface": iface,
            "local_ip": local_ip,
            "gateway": gateway,
            "link_mbps": link_mbps,
            "rx_mbps": round(rx_mbps, 2),
            "tx_mbps": round(tx_mbps, 2),
            "internet": internet_info(),
            "tailscale": ops.get("tailscale", {}),
        },
        "services": ops.get("services", []),
        "shares": ops.get("shares", []),
        "ports": ops.get("ports", []),
        "cpu_stress": cpu_stress_status(),
    }


def run_speedtest() -> tuple[int, dict]:
    executable = "/usr/bin/speedtest-cli"
    if not os.path.isfile(executable):
        return 503, {"error": "Speed test is not installed on this NAS."}
    try:
        result = subprocess.run(
            [executable, "--json", "--secure"],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        data = json.loads(result.stdout)
        if result.returncode != 0:
            return 502, {"error": "The speed test could not reach a test server."}
        server = data.get("server", {})
        return 200, {
            "download_mbps": round(float(data.get("download", 0)) * 8 / 1_000_000, 1),
            "upload_mbps": round(float(data.get("upload", 0)) * 8 / 1_000_000, 1),
            "ping_ms": round(float(data.get("ping", 0)), 1),
            "server": server.get("sponsor") or server.get("name") or "Nearby test server",
            "provider": data.get("client", {}).get("isp"),
        }
    except subprocess.TimeoutExpired:
        return 504, {"error": "The speed test timed out. Check the NAS internet connection and try again."}
    except (OSError, ValueError, json.JSONDecodeError):
        return 502, {"error": "The speed test returned an unreadable result."}


def _cpu_stress_status_locked() -> dict:
    global CPU_STRESS_DEADLINE
    CPU_STRESS_PROCESSES[:] = [process for process in CPU_STRESS_PROCESSES if process.poll() is None]
    if not CPU_STRESS_PROCESSES:
        CPU_STRESS_DEADLINE = 0.0
        return {"running": False, "remaining_seconds": 0, "duration_seconds": CPU_STRESS_SECONDS, "workers": 0}
    remaining = max(0, int(CPU_STRESS_DEADLINE - time.monotonic() + 0.999))
    return {
        "running": True,
        "remaining_seconds": remaining,
        "duration_seconds": CPU_STRESS_SECONDS,
        "workers": len(CPU_STRESS_PROCESSES),
    }


def cpu_stress_status() -> dict:
    with CPU_STRESS_LOCK:
        return _cpu_stress_status_locked()


def reap_cpu_stress_after_timeout() -> None:
    time.sleep(CPU_STRESS_SECONDS + 1)
    with CPU_STRESS_LOCK:
        _cpu_stress_status_locked()


def start_cpu_stress() -> tuple[int, dict]:
    global CPU_STRESS_DEADLINE
    with CPU_STRESS_LOCK:
        current = _cpu_stress_status_locked()
        if current["running"]:
            return 200, current
        worker_count = max(1, min(os.cpu_count() or 1, 8))
        started = []
        try:
            for _ in range(worker_count):
                started.append(
                    subprocess.Popen(
                        ["/usr/bin/python3", "-c", CPU_STRESS_WORKER, str(CPU_STRESS_SECONDS)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        close_fds=True,
                    )
                )
        except OSError:
            for process in started:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
            for process in started:
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    process.wait()
            return 503, {"error": "The CPU stress test could not be started."}
        CPU_STRESS_PROCESSES[:] = started
        CPU_STRESS_DEADLINE = time.monotonic() + CPU_STRESS_SECONDS
        threading.Thread(target=reap_cpu_stress_after_timeout, daemon=True).start()
        return 200, _cpu_stress_status_locked()


def stop_cpu_stress() -> dict:
    global CPU_STRESS_DEADLINE
    with CPU_STRESS_LOCK:
        for process in CPU_STRESS_PROCESSES:
            if process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
        for process in CPU_STRESS_PROCESSES:
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                process.wait()
        CPU_STRESS_PROCESSES.clear()
        CPU_STRESS_DEADLINE = 0.0
        return {
            "running": False,
            "remaining_seconds": 0,
            "duration_seconds": CPU_STRESS_SECONDS,
            "workers": 0,
            "message": "Stopped",
        }


def expire_sessions() -> None:
    now = time.time()
    expired = [token for token, (_, deadline) in SESSIONS.items() if deadline <= now]
    for token in expired:
        SESSIONS.pop(token, None)


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    server_version = "serverDash"
    sys_version = ""

    def log_message(self, fmt: str, *args) -> None:
        # Do not log request bodies, usernames, or credentials.
        super().log_message(fmt, *args)

    def common_headers(self, content_type: str, cache: str = "no-store") -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )

    def send_json(self, status: int, data: dict, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(data, separators=(",", ":")).encode()
        self.send_response(status)
        self.common_headers("application/json; charset=utf-8")
        if extra_headers:
            for name, value in extra_headers.items():
                self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path, content_type: str, cache: str = "no-store") -> None:
        try:
            body = path.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.common_headers(content_type, cache)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def token(self) -> str | None:
        cookie = http.cookies.SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            return cookie[COOKIE_NAME].value if COOKIE_NAME in cookie else None
        except http.cookies.CookieError:
            return None

    def authenticated(self) -> bool:
        token = self.token()
        if not token:
            return False
        with STATE_LOCK:
            expire_sessions()
            session = SESSIONS.get(token)
        return bool(session and session[0] == ALLOWED_USER)

    def redirect_login(self) -> None:
        self.send_response(303)
        self.common_headers("text/plain; charset=utf-8")
        self.send_header("Location", "/login")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return False
        parsed = urlsplit(origin)
        return parsed.scheme == "https" and parsed.netloc == self.headers.get("Host", "")

    def read_body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length < 1 or length > MAX_BODY:
            return None
        try:
            data = json.loads(self.rfile.read(length))
            return data if isinstance(data, dict) else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/healthz":
            self.send_json(200, {"ok": True})
        elif path == "/login":
            if self.authenticated():
                self.send_response(303)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self.send_file(STATIC / "login.html", "text/html; charset=utf-8")
        elif path == "/":
            if not self.authenticated():
                self.redirect_login()
            else:
                self.send_file(STATIC / "index.html", "text/html; charset=utf-8")
        elif path == "/static/app.css":
            self.send_file(STATIC / "app.css", "text/css; charset=utf-8", "public, max-age=300")
        elif path == "/static/app.js":
            self.send_file(STATIC / "app.js", "text/javascript; charset=utf-8", "public, max-age=300")
        elif path == "/api/metrics":
            if not self.authenticated():
                self.send_json(401, {"error": "Sign in required"})
                return
            try:
                self.send_json(200, metrics())
            except (OSError, ValueError, json.JSONDecodeError, TimeoutError):
                self.send_json(503, {"error": "A system metric is temporarily unavailable"})
        elif path == "/api/smart":
            if not self.authenticated():
                self.send_json(401, {"error": "Sign in required"})
                return
            try:
                data = call_privileged("smart")
                self.send_json(200, data)
            except (OSError, ValueError, json.JSONDecodeError, TimeoutError):
                self.send_json(503, {"error": "SMART data is temporarily unavailable"})
        elif path == "/api/cpu-stress":
            if not self.authenticated():
                self.send_json(401, {"error": "Sign in required"})
                return
            self.send_json(200, cpu_stress_status())
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        if not self.origin_ok():
            self.send_json(403, {"error": "Request origin rejected"})
            return
        path = urlsplit(self.path).path
        if path == "/api/login":
            body = self.read_body()
            if not body:
                self.send_json(400, {"error": "Invalid sign-in request"})
                return
            peer = self.client_address[0]
            now = time.time()
            with STATE_LOCK:
                recent = [item for item in FAILURES.get(peer, []) if now - item < 900]
                FAILURES[peer] = recent
                blocked = len(recent) >= 8
            if blocked:
                self.send_json(429, {"error": "Too many attempts. Try again in 15 minutes."})
                return
            username = body.get("username")
            password = body.get("password")
            if not isinstance(username, str) or not isinstance(password, str) or username != ALLOWED_USER or not password:
                valid = False
            else:
                try:
                    result = call_privileged("auth", username=username, password=password)
                    valid = result.get("authenticated") is True
                except (OSError, ValueError, json.JSONDecodeError, TimeoutError):
                    valid = False
            if not valid:
                with STATE_LOCK:
                    FAILURES.setdefault(peer, []).append(now)
                self.send_json(401, {"error": "Username or password is incorrect"})
                return
            with STATE_LOCK:
                FAILURES.pop(peer, None)
                expire_sessions()
                token = secrets.token_urlsafe(32)
                SESSIONS[token] = (ALLOWED_USER, time.time() + SESSION_SECONDS)
            cookie = f"{COOKIE_NAME}={token}; Path=/; Max-Age={SESSION_SECONDS}; Secure; HttpOnly; SameSite=Strict"
            self.send_json(200, {"ok": True}, {"Set-Cookie": cookie})
        elif path == "/api/logout":
            token = self.token()
            if token:
                with STATE_LOCK:
                    SESSIONS.pop(token, None)
            cookie = f"{COOKIE_NAME}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Strict"
            self.send_json(200, {"ok": True}, {"Set-Cookie": cookie})
        elif path == "/api/speedtest":
            if not self.authenticated():
                self.send_json(401, {"error": "Sign in required"})
                return
            status, result = run_speedtest()
            self.send_json(status, result)
        elif path in ("/api/cpu-stress", "/api/cpu-stress/stop"):
            if not self.authenticated():
                self.send_json(401, {"error": "Sign in required"})
                return
            if path.endswith("/stop"):
                self.send_json(200, stop_cpu_stress())
            else:
                status, result = start_cpu_stress()
                self.send_json(status, result)
        else:
            self.send_error(404)


def main() -> None:
    cert = os.environ.get("SERVERDASH_TLS_CERT", "/etc/serverdash/tls.crt")
    key = os.environ.get("SERVERDASH_TLS_KEY", "/etc/serverdash/tls.key")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), DashboardHandler)
    server.daemon_threads = True
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()

