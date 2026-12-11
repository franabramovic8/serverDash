#!/usr/bin/env python3
"""Interactively change the NAS Jellyfin and Transmission passwords."""

from __future__ import annotations

import base64
import getpass
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


DEFAULT_JELLYFIN_URL = "http://127.0.0.1:8096"
TRANSMISSION_UNITS = ("transmission-daemon.service", "transmission.service")
TRANSMISSION_SETTINGS_CANDIDATES = (
    "/etc/transmission-daemon/settings.json",
    "/var/lib/transmission-daemon/info/settings.json",
    "/var/lib/transmission-daemon/settings.json",
    "/var/lib/transmission/config/settings.json",
    "/var/lib/transmission/.config/transmission-daemon/settings.json",
    "/home/transmission/.config/transmission-daemon/settings.json",
)
DEFAULT_CREDENTIALS_FILE = "/root/nas-service-credentials.txt"


class ChangeError(RuntimeError):
    pass


def run_systemctl(action: str, unit: str, *, check: bool = True) -> bool:
    result = subprocess.run(
        ["systemctl", action, unit],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if check and result.returncode != 0:
        raise ChangeError(f"systemctl {action} {unit} failed.")
    return result.returncode == 0


def is_unit_loaded(unit: str) -> bool:
    result = subprocess.run(
        ["systemctl", "show", "--property=LoadState", "--value", unit],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    return result.returncode == 0 and result.stdout.strip() == "loaded"


def find_transmission_unit() -> tuple[str, bool]:
    requested = os.environ.get("TRANSMISSION_SERVICE")
    candidates = (requested,) if requested else TRANSMISSION_UNITS
    for unit in candidates:
        if unit and is_unit_loaded(unit):
            active = subprocess.run(
                ["systemctl", "is-active", "--quiet", unit],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            ).returncode == 0
            return unit, active
    raise ChangeError(
        "Could not find Transmission's system service. Set TRANSMISSION_SERVICE if it uses a custom service name."
    )


def load_transmission_settings() -> tuple[Path, dict]:
    override = os.environ.get("TRANSMISSION_SETTINGS")
    candidates = [Path(override)] if override else [Path(p) for p in TRANSMISSION_SETTINGS_CANDIDATES]
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            path = candidate.resolve(strict=True)
        except (FileNotFoundError, OSError):
            continue
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        try:
            with path.open("r", encoding="utf-8") as handle:
                settings = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(settings, dict) and "rpc-password" in settings:
            if settings.get("rpc-authentication-required") is not True:
                raise ChangeError(
                    f"Transmission RPC authentication is not enabled in {path}; refusing to set a password that would not be required."
                )
            return path, settings
    hint = " Set TRANSMISSION_SETTINGS to its settings.json path." if not override else ""
    raise ChangeError("Could not find a readable Transmission settings.json with RPC authentication enabled." + hint)


def make_backup(path: Path) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = path.with_name(path.name + ".backup-" + stamp)
    shutil.copy2(path, backup)
    os.chmod(backup, 0o600)
    return backup


def atomic_write(path: Path, data: bytes, source_stat: os.stat_result, *, force_mode: int | None = None) -> None:
    fd, temporary_name = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    temporary = Path(temporary_name)
    mode = stat.S_IMODE(source_stat.st_mode) if force_mode is None else force_mode
    try:
        os.fchmod(fd, mode)
        os.fchown(fd, source_stat.st_uid, source_stat.st_gid)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def jellyfin_headers(token: str | None = None) -> dict[str, str]:
    auth_value = 'MediaBrowser Client="NAS password changer", Device="NAS", DeviceId="serverdash-password-change", Version="1.0"'
    if token:
        auth_value += ', Token="' + token + '"'
    headers = {
        "Content-Type": "application/json",
        "X-Emby-Authorization": auth_value,
        "Authorization": auth_value,
    }
    if token:
        headers["X-Emby-Token"] = token
    return headers


def post_json(url: str, payload: dict, headers: dict[str, str] | None = None) -> dict | None:
    request_headers = {"Content-Type": "application/json"}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=request_headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = response.read()
    except urllib.error.HTTPError as error:
        raise ChangeError(f"The Jellyfin server returned HTTP {error.code}.") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ChangeError("Could not connect to Jellyfin on the NAS. Check that Jellyfin is running and JELLYFIN_URL is correct.") from None
    if not body:
        return None
    try:
        result = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ChangeError("Jellyfin returned an unexpected response.") from None
    if not isinstance(result, dict):
        raise ChangeError("Jellyfin returned an unexpected response.")
    return result


def jellyfin_sign_in(base_url: str, username: str, password: str) -> tuple[str, str]:
    url = base_url.rstrip("/") + "/Users/AuthenticateByName"
    result = post_json(url, {"Username": username, "Pw": password}, jellyfin_headers())
    if not result:
        raise ChangeError("Jellyfin sign-in returned no account details.")
    user = result.get("User") or {}
    user_id = user.get("Id")
    token = result.get("AccessToken")
    if not user_id or not token:
        raise ChangeError("Jellyfin sign-in succeeded but did not return an account token.")
    return str(user_id), str(token)


def change_jellyfin_password(base_url: str, username: str, current_password: str, new_password: str) -> None:
    user_id, token = jellyfin_sign_in(base_url, username, current_password)
    encoded_id = urllib.parse.quote(user_id, safe="")
    post_json(
        base_url.rstrip("/") + "/Users/" + encoded_id + "/Password",
        {"CurrentPw": current_password, "NewPw": new_password},
        jellyfin_headers(token),
    )
    jellyfin_sign_in(base_url, username, new_password)


def transmission_rpc_url(settings: dict) -> str:
    bind_address = str(settings.get("rpc-bind-address") or "127.0.0.1")
    if bind_address in ("0.0.0.0", "::", "", "0:0:0:0:0:0:0:0"):
        host = "127.0.0.1"
    else:
        host = bind_address
    if ":" in host and not host.startswith("["):
        host = "[" + host + "]"
    port = int(settings.get("rpc-port", 9091))
    rpc_path = str(settings.get("rpc-url") or "/transmission/")
    if not rpc_path.startswith("/"):
        rpc_path = "/" + rpc_path
    rpc_path = rpc_path.rstrip("/")
    if not rpc_path.endswith("/rpc"):
        rpc_path += "/rpc"
    return f"http://{host}:{port}{rpc_path}"


def verify_transmission_login(url: str, username: str, password: str) -> None:
    credentials = base64.b64encode((username + ":" + password).encode("utf-8")).decode("ascii")
    payload = json.dumps({"method": "session-get"}).encode("utf-8")
    session_id: str | None = None
    for _ in range(2):
        headers = {
            "Authorization": "Basic " + credentials,
            "Content-Type": "application/json",
        }
        if session_id:
            headers["X-Transmission-Session-Id"] = session_id
        request = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                body = response.read()
                result = json.loads(body.decode("utf-8"))
                if result.get("result") == "success":
                    return
                raise ChangeError("Transmission accepted the connection but did not confirm the RPC login.")
        except urllib.error.HTTPError as error:
            if error.code == 409 and error.headers.get("X-Transmission-Session-Id"):
                session_id = error.headers["X-Transmission-Session-Id"]
                continue
            if error.code == 401:
                raise ChangeError("Transmission rejected the new RPC login (HTTP 401).") from None
            raise ChangeError(f"Transmission RPC verification returned HTTP {error.code}.") from None
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            raise ChangeError("Could not verify Transmission's RPC login on the NAS.") from None
    raise ChangeError("Transmission did not complete its RPC session check.")


def wait_for_service(unit: str, active: bool, timeout: int = 30) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = subprocess.run(
            ["systemctl", "is-active", "--quiet", unit],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if (result.returncode == 0) == active:
            return True
        time.sleep(1)
    return False


def update_transmission_password(
    path: Path, settings: dict, new_password: str, unit: str, was_active: bool
) -> tuple[Path, os.stat_result]:
    backup: Path | None = None
    original_stat = path.stat()
    try:
        if was_active:
            run_systemctl("stop", unit)
        backup = make_backup(path)
        settings["rpc-password"] = new_password
        content = (json.dumps(settings, indent=4, ensure_ascii=False) + "\n").encode("utf-8")
        atomic_write(path, content, original_stat)
        if was_active:
            run_systemctl("start", unit)
            if not wait_for_service(unit, True):
                raise ChangeError("Transmission did not start after its password was updated.")
            verify_transmission_login(
                transmission_rpc_url(settings),
                str(settings.get("rpc-username") or ""),
                new_password,
            )
        return backup, original_stat
    except Exception:
        if backup and backup.exists():
            try:
                if was_active:
                    run_systemctl("stop", unit, check=False)
                shutil.copy2(backup, path)
                os.chmod(path, stat.S_IMODE(original_stat.st_mode))
                os.chown(path, original_stat.st_uid, original_stat.st_gid)
                if was_active:
                    run_systemctl("start", unit, check=False)
                    wait_for_service(unit, True)
            except Exception:
                pass
        raise


def rollback_transmission(
    path: Path, backup: Path, original_stat: os.stat_result, unit: str, was_active: bool
) -> bool:
    try:
        if was_active:
            run_systemctl("stop", unit)
        shutil.copy2(backup, path)
        os.chmod(path, stat.S_IMODE(original_stat.st_mode))
        os.chown(path, original_stat.st_uid, original_stat.st_gid)
        if was_active:
            run_systemctl("start", unit)
            return wait_for_service(unit, True)
        return True
    except Exception:
        return False


def update_saved_credentials(jellyfin_password: str, transmission_password: str) -> bool:
    path = Path(os.environ.get("SERVICE_CREDENTIALS_FILE", DEFAULT_CREDENTIALS_FILE))
    if not path.is_file():
        return False
    original_stat = path.stat()
    text = path.read_text(encoding="utf-8")
    replacements = {
        "jellyfin": jellyfin_password,
        "transmission": transmission_password,
    }
    updated: list[str] = []
    found = {name: False for name in replacements}
    pattern = re.compile(r"^(.*?(?:password|passwd|pass)\s*[:=]\s*).*$", re.IGNORECASE)
    for line in text.splitlines(keepends=True):
        ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
        body = line[:-len(ending)] if ending else line
        lowered = body.lower()
        service = next((name for name in replacements if name in lowered), None)
        match = pattern.match(body) if service else None
        if match:
            updated.append(match.group(1) + replacements[service] + ending)
            found[service] = True
        else:
            updated.append(line)
    if not all(found.values()):
        return False
    backup = make_backup(path)
    del backup
    atomic_write(path, "".join(updated).encode("utf-8"), original_stat, force_mode=0o600)
    return True


def prompt_secret(prompt: str) -> str:
    value = getpass.getpass(prompt)
    if not value:
        raise ChangeError("Passwords cannot be blank.")
    return value


def prompt_confirmed_secret(label: str) -> str:
    while True:
        value = prompt_secret(f"New {label} password: ")
        confirmation = prompt_secret(f"Confirm new {label} password: ")
        if value == confirmation:
            return value
        print("Those passwords did not match. Please try again.", file=sys.stderr)


def main() -> int:
    if os.geteuid() != 0:
        print("Run this script on the NAS with sudo: sudo python3 scripts/change_service_passwords.py", file=sys.stderr)
        return 2

    jellyfin_url = os.environ.get("JELLYFIN_URL", DEFAULT_JELLYFIN_URL).rstrip("/")
    jellyfin_username = input("Jellyfin username [franabramovic]: ").strip() or "franabramovic"
    jellyfin_current = prompt_secret("Current Jellyfin password: ")
    jellyfin_new = prompt_confirmed_secret("Jellyfin")
    transmission_new = prompt_confirmed_secret("Transmission")
    if transmission_new.startswith("{"):
        raise ChangeError("Transmission passwords cannot start with '{'; Transmission treats those as already-hashed values.")

    # Validate both services before changing either password.
    settings_path, settings = load_transmission_settings()
    transmission_unit, was_active = find_transmission_unit()
    if not settings.get("rpc-username"):
        raise ChangeError("Transmission has no RPC username configured, so its login cannot be verified safely.")
    jellyfin_sign_in(jellyfin_url, jellyfin_username, jellyfin_current)

    print(f"Updating Transmission using {settings_path}…")
    transmission_backup, transmission_original_stat = update_transmission_password(
        settings_path, settings, transmission_new, transmission_unit, was_active
    )
    if was_active:
        print("Transmission password changed and RPC login verified.")
    else:
        print("Transmission is stopped; its new password will take effect the next time it starts.")

    try:
        print("Updating Jellyfin…")
        change_jellyfin_password(jellyfin_url, jellyfin_username, jellyfin_current, jellyfin_new)
    except Exception as error:
        rolled_back = rollback_transmission(
            settings_path, transmission_backup, transmission_original_stat, transmission_unit, was_active
        )
        if rolled_back:
            raise ChangeError(f"Jellyfin password change failed ({error}). Transmission was rolled back to its previous password.") from None
        raise ChangeError(f"Jellyfin password change failed ({error}); Transmission rollback also failed. Check both services before retrying.") from None

    print("Jellyfin password changed and sign-in verified.")
    try:
        saved = update_saved_credentials(jellyfin_new, transmission_new)
    except (OSError, UnicodeError):
        saved = None
    if saved:
        print("The existing root-only service credentials note was updated.")
    elif saved is False:
        print("The service passwords were changed. The root-only service credentials note was not updated because its format was not recognized.")
    else:
        print("The service passwords were changed, but the root-only service credentials note could not be updated.")
    print(f"Transmission's previous configuration is backed up at {transmission_backup}.")
    print("You may need to sign in again to Jellyfin and Transmission clients. The NAS/SSH and dashboard login passwords were not changed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ChangeError as error:
        print(f"Error: {error}", file=sys.stderr)
        raise SystemExit(1)
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        raise SystemExit(130)

