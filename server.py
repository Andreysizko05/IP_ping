"""Small local ping dashboard. Requires only Python 3.9+."""

from __future__ import annotations

import ipaddress
import json
import locale
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse


BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "targets.json"
HOST = "127.0.0.1"
PORT = 8765
PING_INTERVAL_SECONDS = 60

targets: list[dict[str, Any]] = []
data_lock = threading.Lock()
ping_lock = threading.Lock()
stop_event = threading.Event()


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_targets() -> None:
    global targets
    if not DATA_FILE.exists():
        targets = []
        return
    try:
        saved = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if not isinstance(saved, list):
            raise ValueError("The target list is not an array")
        targets = [item for item in saved if isinstance(item, dict) and item.get("id") and item.get("host")]
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Cannot read {DATA_FILE.name}: {exc}", file=sys.stderr)
        targets = []


def save_targets() -> None:
    temporary = DATA_FILE.with_suffix(".tmp")
    temporary.write_text(json.dumps(targets, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(DATA_FILE)


def public_target(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item["id"],
        "host": item["host"],
        "status": item.get("status", "unknown"),
        "latency_ms": item.get("latency_ms"),
        "last_checked": item.get("last_checked"),
        "message": item.get("message", "Проверка ещё не выполнялась"),
    }


def ping_once(host: str) -> tuple[str, int | None, str]:
    """Returns status, latency in milliseconds, and a short human-readable message."""
    is_windows = platform.system().lower().startswith("win")
    command = ["ping", "-n" if is_windows else "-c", "1", "-w" if is_windows else "-W", "3000" if is_windows else "3", host]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding=locale_encoding(),
            errors="replace",
            timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        return "down", None, "Время ожидания истекло"
    except OSError as exc:
        return "down", None, f"Не удалось запустить ping: {exc}"

    output = f"{result.stdout}\n{result.stderr}"
    if result.returncode != 0:
        if "could not find host" in output.lower() or "не удается обнаружить" in output.lower():
            return "down", None, "Хостнейм не найден"
        return "down", None, "Нет ответа"

    # A zero exit code alone is not enough: a host is considered available only
    # when ping returns a regular Windows echo reply, not an error reply from a router.
    match = re.search(
        r"^\s*Reply from [^:\r\n]+:\s*bytes=32\s+time[=<]\s*<?\s*(\d+(?:[.,]\d+)?)\s*ms\s+TTL=\d+\s*$",
        output,
        re.IGNORECASE | re.MULTILINE,
    )
    if match:
        return "up", round(float(match.group(1).replace(",", "."))), "Доступен"
    return "down", None, "Некорректный ответ ping"


def locale_encoding() -> str:
    if platform.system().lower().startswith("win"):
        return locale.getpreferredencoding(False)
    return "utf-8"


def ping_all() -> None:
    if not ping_lock.acquire(blocking=False):
        return
    try:
        with data_lock:
            snapshot = [(item["id"], item["host"]) for item in targets]
        results = {target_id: ping_once(host) for target_id, host in snapshot}
        with data_lock:
            for item in targets:
                result = results.get(item["id"])
                if result is None:
                    continue
                item["status"], item["latency_ms"], item["message"] = result
                item["last_checked"] = now_iso()
            save_targets()
    finally:
        ping_lock.release()


def ping_target(target_id: str) -> None:
    """Check one saved target while keeping ping requests serialized."""
    if not ping_lock.acquire(blocking=False):
        return
    try:
        with data_lock:
            target = next((item for item in targets if item["id"] == target_id), None)
            if target is None:
                return
            host = target["host"]
        status, latency_ms, message = ping_once(host)
        with data_lock:
            target = next((item for item in targets if item["id"] == target_id), None)
            if target is None:
                return
            target["status"] = status
            target["latency_ms"] = latency_ms
            target["message"] = message
            target["last_checked"] = now_iso()
            save_targets()
    finally:
        ping_lock.release()


def monitor_loop() -> None:
    # First check happens immediately, then once per minute.
    while not stop_event.is_set():
        ping_all()
        stop_event.wait(PING_INTERVAL_SECONDS)


def local_ips() -> list[dict[str, str]]:
    """Collect interface addresses using built-in Windows tooling, with portable fallback."""
    entries: list[dict[str, str]] = []
    seen: set[str] = set()

    def add(address: str, interface: str) -> None:
        clean = address.split("%")[0]
        try:
            parsed = ipaddress.ip_address(clean)
        except ValueError:
            return
        if parsed.version != 4:
            return
        if clean in seen:
            return
        seen.add(clean)
        entries.append({"address": clean, "family": f"IPv{parsed.version}", "interface": interface})

    if platform.system().lower().startswith("win"):
        command = [
            "powershell", "-NoProfile", "-Command",
            "Get-NetIPAddress -AddressFamily IPv4 | Select-Object IPAddress,InterfaceAlias,AddressFamily | ConvertTo-Json -Compress",
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            raw = json.loads(result.stdout) if result.returncode == 0 and result.stdout.strip() else []
            for item in raw if isinstance(raw, list) else [raw]:
                if isinstance(item, dict):
                    add(str(item.get("IPAddress", "")), str(item.get("InterfaceAlias", "Сетевой адаптер")))
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            pass

    if not entries:
        try:
            for family, _, _, _, sockaddr in socket.getaddrinfo(socket.gethostname(), None):
                if family == socket.AF_INET:
                    add(sockaddr[0], "Это устройство")
        except socket.gaierror:
            pass
        add("127.0.0.1", "Loopback")

    return sorted(entries, key=lambda item: (item["family"], item["interface"], item["address"]))


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "PingDashboard/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[{self.log_date_time_string()}] {format % args}")

    def send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def read_json(self) -> dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 4096:
                raise ValueError("Request is too large")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            return payload if isinstance(payload, dict) else None
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return None

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/":
            index = BASE_DIR / "index.html"
            body = index.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/targets":
            with data_lock:
                self.send_json({"targets": [public_target(item) for item in targets], "checking": ping_lock.locked()})
        elif path == "/api/local-ips":
            self.send_json({"addresses": local_ips()})
        else:
            self.send_json({"error": "Не найдено"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/targets":
            payload = self.read_json()
            host = str(payload.get("host", "")).strip() if payload else ""
            if not host or len(host) > 253 or any(char.isspace() for char in host):
                self.send_json({"error": "Введите корректный IP-адрес или хостнейм без пробелов."}, HTTPStatus.BAD_REQUEST)
                return
            item = {"id": uuid.uuid4().hex, "host": host, "status": "unknown", "latency_ms": None,
                    "last_checked": None, "message": "Проверка ещё не выполнялась"}
            with data_lock:
                targets.append(item)
                save_targets()
            self.send_json({"target": public_target(item)}, HTTPStatus.CREATED)
            threading.Thread(target=ping_all, daemon=True).start()
        elif path == "/api/ping-all":
            if ping_lock.locked():
                self.send_json({"started": False, "message": "Проверка уже выполняется"})
                return
            threading.Thread(target=ping_all, daemon=True).start()
            self.send_json({"started": True, "message": "Проверка запущена"}, HTTPStatus.ACCEPTED)
        elif path.startswith("/api/targets/") and path.endswith("/ping"):
            target_id = unquote(path[len("/api/targets/"):-len("/ping")]).strip("/")
            with data_lock:
                exists = any(item["id"] == target_id for item in targets)
            if not exists:
                self.send_json({"error": "Адрес не найден"}, HTTPStatus.NOT_FOUND)
                return
            if ping_lock.locked():
                self.send_json({"started": False, "message": "Проверка уже выполняется"})
                return
            threading.Thread(target=ping_target, args=(target_id,), daemon=True).start()
            self.send_json({"started": True, "message": "Проверка адреса запущена"}, HTTPStatus.ACCEPTED)
        else:
            self.send_json({"error": "Не найдено"}, HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:  # noqa: N802
        prefix = "/api/targets/"
        path = urlparse(self.path).path
        if not path.startswith(prefix):
            self.send_json({"error": "Не найдено"}, HTTPStatus.NOT_FOUND)
            return
        target_id = unquote(path[len(prefix):])
        with data_lock:
            previous_count = len(targets)
            targets[:] = [item for item in targets if item["id"] != target_id]
            if len(targets) == previous_count:
                self.send_json({"error": "Адрес не найден"}, HTTPStatus.NOT_FOUND)
                return
            save_targets()
        self.send_json({"deleted": True})


def main() -> None:
    load_targets()
    monitor = threading.Thread(target=monitor_loop, name="ping-monitor", daemon=True)
    monitor.start()
    server = ThreadingHTTPServer((HOST, PORT), DashboardHandler)
    address = f"http://localhost:{PORT}"
    print(f"Ping Dashboard запущен: {address}")
    print("Для остановки нажмите Ctrl+C.")
    if os.environ.get("PING_DASHBOARD_NO_BROWSER") != "1":
        threading.Timer(0.5, lambda: webbrowser.open(address)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nОстановка...")
    finally:
        stop_event.set()
        server.server_close()


if __name__ == "__main__":
    main()
