#!/usr/bin/env python3
"""Built-in Bedrock maintainer for Crafty Controller HA Add-on.

Handles:
1. Automatic sync of server-public-ip in server.properties for Bedrock 1.26.70+ servers.
2. Daily check against Mojang's official Bedrock Linux download API and automatic
   backup + update_executable via Crafty's local API.
"""

import datetime
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request

OPTIONS_FILE = "/data/options.json"
MOJANG_LINKS_URL = "https://net-secondary.web.minecraft-services.net/api/v1.0/download/links"
IP_ENDPOINTS = (
    "https://api.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://ifconfig.me/ip",
)
IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")
BEDROCK_ZIP_RE = re.compile(r"bedrock-server-([0-9.]+)\.zip")
CRAFTY_PORTS = (8443, 8433)

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


def log(msg: str) -> None:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"BedrockMaintainer | {ts} | {msg}", flush=True)


def load_options() -> dict:
    try:
        with open(OPTIONS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def get_public_ip() -> str:
    for url in IP_ENDPOINTS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "CraftyBedrockMaintainer/1.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                ip = resp.read().decode("utf-8", errors="ignore").strip()
                if IPV4_RE.match(ip):
                    return ip
        except Exception:
            continue
    return ""


def get_latest_bedrock_version() -> str:
    try:
        req = urllib.request.Request(MOJANG_LINKS_URL, headers={"User-Agent": "CraftyBedrockMaintainer/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        for link in data.get("result", {}).get("links", []):
            if link.get("downloadType") == "serverBedrockLinux":
                m = BEDROCK_ZIP_RE.search(link.get("downloadUrl", ""))
                if m:
                    return m.group(1)
    except Exception as exc:
        log(f"Failed to check Mojang Bedrock version: {exc}")
    return ""


class CraftyClient:
    def __init__(self, username: str, password: str):
        self.username = username
        self.password = password
        self.base_url = ""
        self.token = ""

    def _request(self, path: str, method: str = "GET", payload=None, auth: bool = True):
        url = f"{self.base_url}{path}"
        headers = {"Content-Type": "application/json"}
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=20, context=SSL_CTX) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return json.loads(raw) if raw else {}

    def connect(self) -> bool:
        if not self.username or not self.password:
            return False
        for port in CRAFTY_PORTS:
            self.base_url = f"https://127.0.0.1:{port}"
            try:
                res = self._request(
                    "/api/v2/auth/login",
                    method="POST",
                    payload={"username": self.username, "password": self.password},
                    auth=False,
                )
                token = res.get("data", {}).get("token", "")
                if token:
                    self.token = token
                    return True
            except Exception:
                continue
        return False

    def get_bedrock_servers(self) -> list:
        try:
            res = self._request("/api/v2/servers")
            return [
                s for s in res.get("data", [])
                if "bedrock" in str(s.get("type", "")).lower()
            ]
        except Exception:
            if self.connect():
                res = self._request("/api/v2/servers")
                return [
                    s for s in res.get("data", [])
                    if "bedrock" in str(s.get("type", "")).lower()
                ]
            return []

    def is_running(self, server_id: str) -> bool:
        try:
            res = self._request(f"/api/v2/servers/{server_id}/stats")
            return bool(res.get("data", {}).get("running", False))
        except Exception:
            return False

    def action(self, server_id: str, action_name: str) -> bool:
        try:
            self._request(f"/api/v2/servers/{server_id}/action/{action_name}", method="POST")
            return True
        except Exception as exc:
            log(f"Crafty action '{action_name}' failed for {server_id}: {exc}")
            return False


def update_server_properties_ip(server_path: str, public_ip: str) -> bool:
    props_path = os.path.join(server_path, "server.properties")
    if not os.path.isfile(props_path):
        return False
    with open(props_path, "r", encoding="utf-8", errors="ignore") as f:
        lines = f.readlines()

    found = False
    changed = False
    new_lines = []
    for line in lines:
        if line.strip().startswith("server-public-ip="):
            found = True
            current_val = line.split("=", 1)[1].strip()
            if current_val != public_ip:
                new_lines.append(f"server-public-ip={public_ip}\n")
                changed = True
            else:
                new_lines.append(line)
        else:
            new_lines.append(line)

    if not found:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] += "\n"
        new_lines.append(f"server-public-ip={public_ip}\n")
        changed = True

    if changed:
        with open(props_path, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
    return changed


def sync_public_ip(client: CraftyClient) -> None:
    public_ip = get_public_ip()
    if not public_ip:
        log("Could not determine public IPv4; skipping IP sync.")
        return

    servers = client.get_bedrock_servers()
    for srv in servers:
        sid = srv.get("server_id")
        spath = srv.get("path", "")
        sname = srv.get("server_name", sid)
        if not spath:
            continue
        if update_server_properties_ip(spath, public_ip):
            log(f"Updated server-public-ip={public_ip} for '{sname}'")
            if client.is_running(sid):
                log(f"Restarting '{sname}' to apply new public IP...")
                client.action(sid, "restart_server")


def check_bedrock_updates(client: CraftyClient) -> None:
    latest = get_latest_bedrock_version()
    if not latest:
        return

    servers = client.get_bedrock_servers()
    for srv in servers:
        sid = srv.get("server_id")
        spath = srv.get("path", "")
        sname = srv.get("server_name", sid)
        if not spath or not os.path.isdir(spath):
            continue

        ver_file = os.path.join(spath, ".bedrock_installed_version")
        if not os.path.isfile(ver_file):
            with open(ver_file, "w", encoding="utf-8") as f:
                f.write(latest)
            log(f"Initialized tracked Bedrock version ({latest}) for '{sname}'")
            continue

        with open(ver_file, "r", encoding="utf-8") as f:
            installed = f.read().strip()

        if installed == latest:
            log(f"'{sname}' is up to date (Bedrock {installed})")
            continue

        log(f"New Bedrock version available for '{sname}': {installed} -> {latest}")
        was_running = client.is_running(sid)
        client.action(sid, "backup_server")
        time.sleep(15)
        if was_running:
            client.action(sid, "stop_server")
            time.sleep(15)
        if client.action(sid, "update_executable"):
            with open(ver_file, "w", encoding="utf-8") as f:
                f.write(latest)
            log(f"Triggered update_executable for '{sname}' -> {latest}")
            time.sleep(20)
            if was_running:
                client.action(sid, "start_server")


def main() -> None:
    opts = load_options()
    auto_ip = bool(opts.get("bedrock_auto_sync_public_ip", True))
    ip_interval = max(1, int(opts.get("bedrock_ip_check_interval_minutes", 10))) * 60
    auto_update = bool(opts.get("bedrock_auto_update", True))
    update_hour = int(opts.get("bedrock_update_hour", 4))

    if not auto_ip and not auto_update:
        log("Both bedrock_auto_sync_public_ip and bedrock_auto_update are disabled; exiting.")
        return

    log(
        f"Started (auto_ip={auto_ip} every {ip_interval // 60}m, "
        f"auto_update={auto_update} at {update_hour:02d}:00)"
    )

    client = CraftyClient(opts.get("username", "admin"), opts.get("password") or "")

    # Wait for Crafty API to come online
    while not client.connect():
        time.sleep(15)
    log(f"Connected to Crafty API at {client.base_url}")

    last_ip_check = 0.0
    last_update_date = ""

    while True:
        now = time.time()
        dt = datetime.datetime.now()

        if auto_ip and (now - last_ip_check >= ip_interval):
            try:
                sync_public_ip(client)
            except Exception as exc:
                log(f"IP sync error: {exc}")
            last_ip_check = now

        today = dt.strftime("%Y-%m-%d")
        if auto_update and dt.hour == update_hour and last_update_date != today:
            try:
                check_bedrock_updates(client)
            except Exception as exc:
                log(f"Update check error: {exc}")
            last_update_date = today

        time.sleep(30)


if __name__ == "__main__":
    main()
