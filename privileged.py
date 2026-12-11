#!/usr/bin/python3
"""Root-only local helper for PAM, disk SMART, and RAPL readings."""

from __future__ import annotations

import json
import os
import pwd
import re
import socket
import subprocess
import threading
import time
from pathlib import Path

import PAM


SOCKET_PATH = "/run/serverdash/privileged.sock"
ALLOWED_USER = os.environ.get("SERVERDASH_ALLOWED_USER", "")
DISK = os.environ.get("SERVERDASH_DISK", "/dev/sda")
MAX_MESSAGE = 16_384
POWER_PATH = Path("/sys/class/powercap/intel-rapl:0/energy_uj")
POWER_MAX_PATH = Path("/sys/class/powercap/intel-rapl:0/max_energy_range_uj")

power_lock = threading.Lock()
power_state: dict = {"watts": None, "sensor": None, "available": False}


def sample_power() -> None:
    try:
        maximum = int(POWER_MAX_PATH.read_text().strip())
        previous = int(POWER_PATH.read_text().strip())
    except (OSError, ValueError):
        with power_lock:
            power_state.update({"watts": None, "sensor": None, "available": False})
        return
    while True:
        time.sleep(2)
        try:
            current = int(POWER_PATH.read_text().strip())
        except (OSError, ValueError):
            with power_lock:
                power_state.update({"watts": None, "sensor": None, "available": False})
            continue
        delta = current - previous if current >= previous else maximum - previous + current
        previous = current
        watts = round(delta / 2_000_000, 1)
        with power_lock:
            power_state.update({"watts": watts, "sensor": "Intel RAPL package-0", "available": True})


def authenticate(username: str, password: str) -> bool:
    if username != ALLOWED_USER or not password or len(password) > 1024:
        return False
    auth = PAM.pam()

    def conversation(_auth, prompts, _data):
        replies = []
        for _message, style in prompts:
            if style == PAM.PAM_PROMPT_ECHO_OFF:
                answer = password
            elif style == PAM.PAM_PROMPT_ECHO_ON:
                answer = username
            elif style in (PAM.PAM_ERROR_MSG, PAM.PAM_TEXT_INFO):
                answer = ""
            else:
                return None
            replies.append((answer, 0))
        return replies

    try:
        auth.start("serverdash")
        auth.set_item(PAM.PAM_USER, username)
        auth.set_item(PAM.PAM_CONV, conversation)
        auth.authenticate()
        auth.acct_mgmt()
        return True
    except (PAM.error, RuntimeError, TypeError):
        return False


def smart_data() -> dict:
    try:
        result = subprocess.run(
            ["/usr/sbin/smartctl", "-j", "-a", DISK],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if not result.stdout:
            return {"available": False}
        data = json.loads(result.stdout)
        data["available"] = True
        return data
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return {"available": False}


def ops_data() -> dict:
    tailscale = {}
    try:
        result = subprocess.run(
            ["/usr/bin/tailscale", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if result.returncode == 0:
            own = json.loads(result.stdout).get("Self", {})
            tailscale = {
                "online": bool(own.get("Online", True)),
                "hostname": own.get("HostName"),
                "dns_name": (own.get("DNSName") or "").rstrip("."),
                "ips": own.get("TailscaleIPs", []),
            }
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        pass

    checks = [
        ("Pi-hole DNS", "pihole-FTL.service"),
        ("File sharing", "smbd.service"),
        ("Tailscale", "tailscaled.service"),
        ("SSH", "ssh.service"),
        ("Cockpit", "cockpit.service"),
        ("Transmission", "transmission-daemon.service"),
        ("Jellyfin", "jellyfin.service"),
    ]
    services = []
    for label, unit in checks:
        try:
            result = subprocess.run(
                ["/usr/bin/systemctl", "is-active", unit],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            services.append({"name": label, "active": result.stdout.strip() == "active"})
        except (OSError, subprocess.TimeoutExpired):
            services.append({"name": label, "active": False})

    try:
        result = subprocess.run(
            ["/usr/sbin/ufw", "status"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        firewall_active = "Status: active" in result.stdout
        firewall_status = "Active" if firewall_active else "Inactive"
    except (OSError, subprocess.TimeoutExpired):
        firewall_active = False
        firewall_status = "Unavailable"
    services.append({"name": "Host firewall", "active": firewall_active, "status": firewall_status})

    shares = []
    try:
        result = subprocess.run(
            ["/usr/bin/testparm", "-s", "--suppress-prompt"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        for line in result.stdout.splitlines():
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                name = line[1:-1]
                if name.lower() not in {"global", "printers", "print$"}:
                    shares.append(name)
    except (OSError, subprocess.TimeoutExpired):
        pass
    ports = listening_ports()
    return {"tailscale": tailscale, "services": services, "shares": shares, "ports": ports}


PORT_PURPOSES = {
    ("tcp", 22): ("SSH", "Secure remote administration"),
    ("tcp", 53): ("Pi-hole DNS", "DNS queries over TCP"),
    ("udp", 53): ("Pi-hole DNS", "DNS queries over UDP"),
    ("udp", 68): ("DHCP client", "Local network address assignment"),
    ("tcp", 80): ("Pi-hole web", "Pi-hole administration · HTTP"),
    ("tcp", 123): ("NTP", "Time synchronization"),
    ("udp", 123): ("NTP", "Time synchronization"),
    ("tcp", 139): ("SMB", "Windows file sharing · NetBIOS"),
    ("tcp", 443): ("Pi-hole web", "Pi-hole administration · HTTPS"),
    ("tcp", 445): ("SMB", "Windows file sharing"),
    ("udp", 41641): ("Tailscale", "Encrypted Tailscale transport"),
    ("udp", 6771): ("Transmission", "Torrent peer discovery on the local network"),
    ("tcp", 51413): ("Transmission", "Torrent peer connections"),
    ("udp", 51413): ("Transmission", "Torrent peer connections"),
    ("tcp", 8096): ("Jellyfin", "Media streaming · HTTP"),
    ("udp", 7359): ("Jellyfin", "Media server discovery on the local network"),
    ("tcp", 8443): ("serverDash", "Private NAS dashboard · HTTPS"),
    ("tcp", 8920): ("Jellyfin", "Media streaming · HTTPS"),
    ("tcp", 9090): ("Cockpit", "NAS administration · HTTPS"),
    ("tcp", 9091): ("Transmission", "Torrent manager · HTTP"),
    ("udp", 323): ("Chrony", "Time synchronization"),
    ("tcp", 323): ("Chrony", "Time synchronization"),
}


def listening_ports() -> list[dict]:
    try:
        result = subprocess.run(
            ["/usr/bin/ss", "-H", "-lntup"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []

    grouped: dict[tuple[str, int, str], dict] = {}
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        protocol = fields[0].lower()
        endpoint = fields[4]
        try:
            address, raw_port = endpoint.rsplit(":", 1)
            port = int(raw_port)
        except ValueError:
            continue
        process_text = " ".join(fields[6:]) if len(fields) > 6 else ""
        process_names = list(dict.fromkeys(re.findall(r'"([^"\\]+)"', process_text)))
        process = ", ".join(process_names) if process_names else "Unknown process"
        service, purpose = PORT_PURPOSES.get(
            (protocol, port), (process, "Listening service")
        )
        if process == "tailscaled" and (protocol, port) not in PORT_PURPOSES:
            service, purpose = "Tailscale", "Encrypted mesh networking"
        key = (protocol, port, service)
        if key not in grouped:
            grouped[key] = {
                "protocol": protocol,
                "port": port,
                "service": service,
                "purpose": purpose,
                "process": process,
                "addresses": [],
            }
        clean_address = address.strip("[]")
        if clean_address not in grouped[key]["addresses"]:
            grouped[key]["addresses"].append(clean_address)
    return sorted(grouped.values(), key=lambda item: (item["port"], item["protocol"]))


def dispatch(request: dict) -> dict:
    action = request.get("action")
    if action == "auth":
        valid = authenticate(request.get("username", ""), request.get("password", ""))
        return {"authenticated": valid}
    if action == "smart":
        return smart_data()
    if action == "ops":
        return ops_data()
    if action == "power":
        with power_lock:
            return dict(power_state)
    return {"error": "unsupported action"}


def peer_is_dashboard(conn: socket.socket) -> bool:
    try:
        import struct

        pid, uid, _gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        return uid == pwd.getpwnam("serverdash").pw_uid and pid > 0
    except (OSError, KeyError, ValueError):
        return False


def handle(conn: socket.socket) -> None:
    with conn:
        conn.settimeout(12)
        if not peer_is_dashboard(conn):
            return
        data = bytearray()
        try:
            while len(data) <= MAX_MESSAGE:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                data.extend(chunk)
                if b"\n" in chunk:
                    break
            if len(data) > MAX_MESSAGE:
                return
            request = json.loads(bytes(data).split(b"\n", 1)[0].decode("utf-8"))
            response = dispatch(request if isinstance(request, dict) else {})
        except Exception:
            # Never log the exception: authentication requests contain a password.
            response = {"error": "request failed"}
        try:
            conn.sendall(json.dumps(response, separators=(",", ":")).encode() + b"\n")
        except OSError:
            pass


def main() -> None:
    group_id = __import__("grp").getgrnam("serverdash").gr_gid
    os.makedirs(os.path.dirname(SOCKET_PATH), mode=0o750, exist_ok=True)
    os.chown(os.path.dirname(SOCKET_PATH), 0, group_id)
    os.chmod(os.path.dirname(SOCKET_PATH), 0o750)
    try:
        os.unlink(SOCKET_PATH)
    except FileNotFoundError:
        pass
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(SOCKET_PATH)
    os.chown(SOCKET_PATH, 0, group_id)
    os.chmod(SOCKET_PATH, 0o660)
    listener.listen(16)
    threading.Thread(target=sample_power, daemon=True).start()
    while True:
        conn, _ = listener.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()

