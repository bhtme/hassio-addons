#!/usr/bin/env python3
"""Built-in Bedrock maintainer for Crafty Controller HA Add-on.

Handles:
1. Automatic sync of server-public-ip in server.properties for Bedrock 1.26.70+ servers.
2. Daily check against Mojang's official Bedrock Linux download API with:
   - Real-time player count check via NetherNet /v1/join (with Crafty stats and console 'list' fallbacks).
   - Smart deferral when players are online (rechecks every 5 min until empty, with in-game notice).
   - Real Crafty API state polling for backup (backing_up), stop (running), and update (updating).
"""

import datetime
import http.client
import json
import os
import re
import socket
import ssl
import struct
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
PLAYERS_LIST_RE = re.compile(r"There are (\d+)/(\d+) players online")
CRAFTY_PORTS = (8443, 8433)
DEFERRED_RECHECK_SECONDS = 300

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
            req = urllib.request.Request(url, headers={"User-Agent": "CraftyBedrockMaintainer/1.2"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                ip = resp.read().decode("utf-8", errors="ignore").strip()
                if IPV4_RE.match(ip):
                    return ip
        except Exception:
            continue
    return ""


def get_latest_bedrock_version() -> str:
    try:
        req = urllib.request.Request(MOJANG_LINKS_URL, headers={"User-Agent": "CraftyBedrockMaintainer/1.2"})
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

    def _request(
        self,
        path: str,
        method: str = "GET",
        payload=None,
        auth: bool = True,
        content_type: str = "application/json",
    ):
        url = f"{self.base_url}{path}"
        headers = {"Content-Type": content_type}
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if payload is None:
            data = None
        elif isinstance(payload, (bytes, bytearray)):
            data = bytes(payload)
        elif isinstance(payload, str):
            data = payload.encode("utf-8")
        else:
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=20, context=SSL_CTX) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return json.loads(raw) if raw else {}

    def _authed(self, path: str, method: str = "GET", payload=None, content_type: str = "application/json"):
        try:
            return self._request(path, method=method, payload=payload, auth=True, content_type=content_type)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and self.connect():
                return self._request(path, method=method, payload=payload, auth=True, content_type=content_type)
            raise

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
            res = self._authed("/api/v2/servers")
            return [
                s for s in res.get("data", [])
                if "bedrock" in str(s.get("type", "")).lower()
            ]
        except Exception as exc:
            log(f"Failed to list servers: {exc}")
            return []

    def get_server_info(self, server_id: str) -> dict:
        try:
            return self._authed(f"/api/v2/servers/{server_id}").get("data", {}) or {}
        except Exception:
            return {}

    def get_stats(self, server_id: str) -> dict:
        try:
            return self._authed(f"/api/v2/servers/{server_id}/stats").get("data", {}) or {}
        except Exception:
            return {}

    def is_running(self, server_id: str) -> bool:
        return bool(self.get_stats(server_id).get("running", False))

    def is_backing_up(self, server_id: str) -> bool:
        status = self.get_server_info(server_id).get("status", {}) or {}
        return bool(status.get("backing_up", False))

    def is_updating(self, server_id: str) -> bool:
        status = self.get_server_info(server_id).get("status", {}) or {}
        stats = self.get_stats(server_id)
        return bool(status.get("updating", False) or stats.get("updating", False))

    def action(self, server_id: str, action_name: str) -> bool:
        try:
            self._authed(f"/api/v2/servers/{server_id}/action/{action_name}", method="POST")
            return True
        except Exception as exc:
            log(f"Crafty action '{action_name}' failed for {server_id}: {exc}")
            return False

    def send_command(self, server_id: str, command: str) -> bool:
        try:
            self._authed(
                f"/api/v2/servers/{server_id}/stdin",
                method="POST",
                payload=command,
                content_type="text/plain",
            )
            return True
        except Exception as exc:
            log(f"Failed sending stdin command to {server_id}: {exc}")
            return False

    def get_online_players(self, server_id: str, server_port: int = 19132):
        """Return online player count via NetherNet /v1/join, Crafty stats, or console 'list' fallback."""
        stats = self.get_stats(server_id)
        if not bool(stats.get("running", False)):
            return 0

        # 1. Direct real-time NetherNet HTTP query (zero console log spam, SO_LINGER avoids TIME_WAIT)
        try:
            port = int(stats.get("server_port") or server_port or 19132)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                conn.connect()
                conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                conn.request("GET", "/v1/join")
                with conn.getresponse() as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                        if "players" in data:
                            return int(data["players"])
            finally:
                conn.close()
        except Exception:
            pass

        # 2. Crafty native NetherNet/RakNet stats (when ping succeeded)
        if str(stats.get("int_ping_results", "")).lower() == "true":
            try:
                return int(stats.get("online", 0))
            except (TypeError, ValueError):
                pass

        # 3. Fallback: console 'list' command via stdin
        if not self.send_command(server_id, "list"):
            return None
        time.sleep(2)
        try:
            logs = self._authed(f"/api/v2/servers/{server_id}/logs").get("data", []) or []
            for line in reversed(logs[-25:]):
                m = PLAYERS_LIST_RE.search(str(line))
                if m:
                    return int(m.group(1))
        except Exception as exc:
            log(f"Failed reading logs for player count on {server_id}: {exc}")
        return None


def wait_until(predicate, timeout_seconds: int, poll_interval: int = 5, initial_wait: int = 0) -> bool:
    if initial_wait > 0:
        time.sleep(initial_wait)
    deadline = time.time() + timeout_seconds
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(poll_interval)
    return False


def update_server_properties_ip(server_path: str, public_ip: str) -> bool:
    props_path = os.path.join(os.path.realpath(server_path), "server.properties")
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

    for srv in client.get_bedrock_servers():
        sid = srv.get("server_id")
        spath = srv.get("path", "")
        sname = srv.get("server_name", sid)
        if not spath:
            continue
        if update_server_properties_ip(spath, public_ip):
            log(f"Updated server-public-ip={public_ip} for '{sname}'")
            if client.is_running(sid):
                client.send_command(sid, "say [Servidor] IP publico alterado. Reiniciando em 10s para reconexao...")
                time.sleep(10)
                log(f"Restarting '{sname}' to apply new public IP...")
                client.action(sid, "restart_server")


def check_bedrock_updates(client: CraftyClient, defer_when_online: bool, notified_versions: dict) -> bool:
    """Check and apply Bedrock updates. Returns True if any server still has a deferred update pending."""
    latest = get_latest_bedrock_version()
    if not latest:
        return False

    any_deferred = False

    for srv in client.get_bedrock_servers():
        sid = srv.get("server_id")
        spath = os.path.realpath(srv.get("path", ""))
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
            notified_versions.pop(sid, None)
            continue

        log(f"New Bedrock version available for '{sname}': {installed} -> {latest}")

        was_running = client.is_running(sid)
        players = client.get_online_players(sid, srv.get("server_port", 19132)) if was_running else 0

        if was_running and defer_when_online and (players is None or players > 0):
            any_deferred = True
            if players is None:
                log(f"Could not verify player count for '{sname}'; deferring update safely and rechecking in 5m.")
            else:
                log(f"'{sname}' has {players} player(s) online; deferring update {latest} until server is empty.")
                if notified_versions.get(sid) != latest:
                    client.send_command(
                        sid,
                        f"say [Servidor] Atualizacao {latest} disponivel. Sera aplicada automaticamente quando todos sairem.",
                    )
                    notified_versions[sid] = latest
            continue

        if was_running and not defer_when_online and players and players > 0:
            log(f"'{sname}' has {players} player(s) online and deferral is disabled; warning players (60s)...")
            client.send_command(
                sid,
                f"say [Servidor] Atualizando para Bedrock {latest} em 60 segundos! Salve suas coisas.",
            )
            time.sleep(60)

        # 1. Backup server and wait until Crafty finishes backing_up
        log(f"Starting backup for '{sname}' before updating to {latest}...")
        if client.action(sid, "backup_server"):
            ok_backup = wait_until(
                lambda: not client.is_backing_up(sid),
                timeout_seconds=900,
                poll_interval=5,
                initial_wait=5,
            )
            log(f"Backup finished for '{sname}' (completed={ok_backup})")

        # 2. Stop server cleanly and wait until running == False
        if client.is_running(sid):
            log(f"Stopping '{sname}' cleanly...")
            client.action(sid, "stop_server")
            ok_stop = wait_until(
                lambda: not client.is_running(sid),
                timeout_seconds=180,
                poll_interval=3,
                initial_wait=3,
            )
            if not ok_stop:
                log(f"'{sname}' did not stop cleanly within timeout; aborting update for safety.")
                any_deferred = True
                continue
            log(f"'{sname}' stopped cleanly.")

        # 3. Trigger Crafty update_executable and wait until updating == False
        log(f"Running Crafty update_executable for '{sname}' -> {latest}...")
        if client.action(sid, "update_executable"):
            ok_update = wait_until(
                lambda: not client.is_updating(sid),
                timeout_seconds=600,
                poll_interval=5,
                initial_wait=8,
            )
            log(f"update_executable finished for '{sname}' (completed={ok_update})")
            if ok_update:
                with open(ver_file, "w", encoding="utf-8") as f:
                    f.write(latest)
                notified_versions.pop(sid, None)
        else:
            log(f"update_executable failed to trigger for '{sname}'; leaving version at {installed}.")

        # 4. Ensure server-public-ip is still intact and restart server if it was running
        public_ip = get_public_ip()
        if public_ip:
            update_server_properties_ip(spath, public_ip)

        if was_running:
            log(f"Starting '{sname}' after update...")
            client.action(sid, "start_server")
            ok_start = wait_until(
                lambda: client.is_running(sid),
                timeout_seconds=120,
                poll_interval=3,
                initial_wait=5,
            )
            log(f"'{sname}' post-update start result: running={ok_start}")

    return any_deferred


def main() -> None:
    opts = load_options()
    auto_ip = bool(opts.get("bedrock_auto_sync_public_ip", True))
    ip_interval = max(1, int(opts.get("bedrock_ip_check_interval_minutes", 10))) * 60
    auto_update = bool(opts.get("bedrock_auto_update", True))
    update_hour = int(opts.get("bedrock_update_hour", 4))
    defer_when_online = bool(opts.get("bedrock_defer_update_when_players_online", True))

    if not auto_ip and not auto_update:
        log("Both bedrock_auto_sync_public_ip and bedrock_auto_update are disabled; exiting.")
        return

    log(
        f"Started v1.2.1 (auto_ip={auto_ip} every {ip_interval // 60}m, "
        f"auto_update={auto_update} at {update_hour:02d}:00, defer_when_online={defer_when_online})"
    )

    client = CraftyClient(opts.get("username", "admin"), opts.get("password") or "")

    while not client.connect():
        time.sleep(15)
    log(f"Connected to Crafty API at {client.base_url}")

    last_ip_check = 0.0
    last_update_date = ""
    update_deferred = False
    last_deferred_check = 0.0
    notified_versions = {}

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
        should_check_daily = auto_update and dt.hour == update_hour and last_update_date != today
        should_recheck_deferred = auto_update and update_deferred and (now - last_deferred_check >= DEFERRED_RECHECK_SECONDS)

        if should_check_daily or should_recheck_deferred:
            try:
                update_deferred = check_bedrock_updates(client, defer_when_online, notified_versions)
            except Exception as exc:
                log(f"Update check error: {exc}")
            if should_check_daily:
                last_update_date = today
            last_deferred_check = now

        time.sleep(30)


if __name__ == "__main__":
    main()
