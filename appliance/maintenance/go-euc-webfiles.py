#!/usr/bin/env python3

import base64
import fcntl
import hashlib
import hmac
import http.cookies
import http.server
import ipaddress
import json
import os
import pathlib
import re
import secrets
import shlex
import socket
import socketserver
import subprocess
import threading
import time
import urllib.parse

PUBLIC_DIR = "/opt/influx-grafana/public"
CREDENTIALS_FILE = "/opt/influx-grafana/credentials.env"
PROXMOX_PUSH_BUCKET = "Proxmox"
CONFIG_ENV_FILE = "/etc/go-euc/config.env"
REFRESH_CMD = ["/usr/local/bin/go-euc-refresh-telegraf.sh"]
FULL_UPDATE_CMD = ["/usr/local/bin/go-euc-appliance-update.sh"]
LE_RENEW_CMD = ["/usr/local/bin/go-euc-renew-letsencrypt.sh"]
PORT = 18080
BIND_HOST = "127.0.0.1"
# nginx (in its container) reaches the API only through this Unix socket; the directory is
# bind-mounted into the nginx container at /run/go-euc. Group 101 = nginx workers in the image.
SOCKET_PATH = "/opt/influx-grafana/run/api.sock"
NGINX_GID = 101


def _load_text(path):
    if not os.path.exists(path):
        return ""
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def _upsert_env_value(content, key, value):
    # config.env is sourced by root shell scripts: always shell-quote the value.
    escaped = re.escape(key)
    line = f"{key}={shlex.quote(value)}"
    pattern = re.compile(rf"(?m)^(?:export\s+)?{escaped}=.*$")
    if pattern.search(content):
        return pattern.sub(lambda _match: line, content)
    suffix = "" if content.endswith("\n") or content == "" else "\n"
    return f"{content}{suffix}{line}\n"


def _persist_letsencrypt_config(domain, email):
    content = _load_text(CONFIG_ENV_FILE)
    content = _upsert_env_value(content, "APPLIANCE_LETSENCRYPT_DOMAIN", domain)
    content = _upsert_env_value(content, "APPLIANCE_LETSENCRYPT_EMAIL", email)
    os.makedirs(os.path.dirname(CONFIG_ENV_FILE), exist_ok=True)
    fd = os.open(CONFIG_ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)


def _is_valid_domain(value):
    if not value or len(value) > 253:
        return False
    if value.endswith("."):
        value = value[:-1]
    labels = value.split(".")
    if len(labels) < 2:
        return False
    label_pattern = re.compile(r"^[A-Za-z0-9-]{1,63}$")
    for label in labels:
        if not label_pattern.match(label):
            return False
        if label.startswith("-") or label.endswith("-"):
            return False
    return True


EMAIL_PATTERN = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,63}$")


def _is_valid_email(value):
    if not value or len(value) > 254:
        return False
    return EMAIL_PATTERN.fullmatch(value) is not None


HOSTNAME_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
COLLECTOR_CMD = "/usr/local/bin/go-euc-collector.sh"


def _parse_https_address(value, allowed_paths):
    """Parse 'host', 'host:port' or 'https://host[:port][/path]'. Returns (host, port) or None."""
    value = (value or "").strip()
    if not value or len(value) > 300:
        return None
    if "://" not in value:
        value = f"https://{value}"
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname or ""
    if parsed.scheme.lower() != "https" or not host:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        if not HOSTNAME_PATTERN.fullmatch(host):
            return None
    if parsed.path.rstrip("/") not in allowed_paths:
        return None
    return host, port


def _normalize_vcenter_url(value):
    """vCenter: 'vcenter.lab.local' or 'https://vcenter.lab.local[:port][/sdk]' -> https://host[:port]/sdk."""
    parsed = _parse_https_address(value, ("", "/sdk"))
    if not parsed:
        return None
    host, port = parsed
    netloc = host if port is None else f"{host}:{port}"
    return f"https://{netloc}/sdk"


def _normalize_prism_url(value):
    """Nutanix Prism Element (cluster address, not Prism Central): 'cluster.lab.local' or
    'https://cluster.lab.local[:9440][/api/nutanix/v2.0/hosts]'
    -> https://host:port (port defaults to 9440; the collector appends the API path)."""
    parsed = _parse_https_address(value, ("", "/api/nutanix/v2.0/hosts"))
    if not parsed:
        return None
    host, port = parsed
    return f"https://{host}:{port or 9440}"


def _normalize_proxmox_url(value):
    """Proxmox VE: 'pve.lab.local' or 'https://pve.lab.local[:8006][/api2/json]'
    -> https://host:port (port defaults to 8006; the collector appends /api2/json)."""
    parsed = _parse_https_address(value, ("", "/api2/json"))
    if not parsed:
        return None
    host, port = parsed
    return f"https://{host}:{port or 8006}"


# Proxmox API token ID (user@realm!tokenname) and secret (a UUID).
PROXMOX_TOKEN_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+![A-Za-z0-9._-]+$")
PROXMOX_TOKEN_SECRET_PATTERN = re.compile(r"^[A-Za-z0-9-]{8,128}$")

# Infrastructure collectors managed by go-euc-collector.sh (Telegraf containers telegraf-<type>).
COLLECTORS = {
    "vsphere": {
        "label": "vSphere",
        "normalize": _normalize_vcenter_url,
        "address_error": "Invalid vCenter address. Use a hostname, IP or https:// URL, e.g. vcenter.lab.local.",
    },
    "nutanix": {
        "label": "Nutanix Prism Element",
        "normalize": _normalize_prism_url,
        "address_error": "Invalid Prism Element address. Use the cluster's virtual IP or name (not Prism Central), e.g. ntnx-cluster.lab.local or 10.0.0.5:9440.",
    },
    "proxmox": {
        "label": "Proxmox VE",
        "normalize": _normalize_proxmox_url,
        "address_error": "Invalid Proxmox address. Use a hostname, IP or https:// URL, e.g. pve.lab.local or 10.0.0.6:8006.",
        "username_pattern": PROXMOX_TOKEN_ID_PATTERN,
        "username_error": "Use the API token ID in the form user@realm!tokenname, e.g. telegraf@pve!monitoring.",
        "password_pattern": PROXMOX_TOKEN_SECRET_PATTERN,
        "password_error": "The API token secret should look like a UUID, e.g. 8f2c1e2a-....",
    },
}


def _collector_settings_file(collector_type):
    return f"/etc/go-euc/collector-{collector_type}.env"


def _is_safe_text(value, max_length):
    if not value or len(value) > max_length:
        return False
    return all(32 <= ord(ch) != 127 for ch in value)


def _load_collector_settings(collector_type):
    settings = {}
    for line in _load_text(_collector_settings_file(collector_type)).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            parts = shlex.split(line)
        except ValueError:
            continue
        if len(parts) == 1 and "=" in parts[0]:
            key, value = parts[0].split("=", 1)
            settings[key] = value
    return settings


def _save_collector_settings(collector_type, settings):
    # Sourced by go-euc-collector.sh (root): shell-quote every value.
    path = _collector_settings_file(collector_type)
    content = "".join(f"{key}={shlex.quote(value)}\n" for key, value in settings.items())
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, 0o600)


def _docker_output(args, timeout=20):
    try:
        result = subprocess.run(["docker", *args], check=False, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None, ""
    return result.returncode, (result.stdout or "") + (result.stderr or "")


def _collector_status(collector_type):
    settings = _load_collector_settings(collector_type)
    container = f"telegraf-{collector_type}"
    code, state = _docker_output(["inspect", "-f", "{{.State.Status}}", container])
    container_status = state.strip() if code == 0 else "not-created"
    logs = ""
    if code == 0:
        _code, logs = _docker_output(["logs", "--tail", "25", container])
    return {
        "type": collector_type,
        "label": COLLECTORS[collector_type]["label"],
        "configured": bool(settings.get("COLLECTOR_URL")),
        "enabled": settings.get("COLLECTOR_ENABLED") == "true",
        "address": settings.get("COLLECTOR_URL", ""),
        "username": settings.get("COLLECTOR_USERNAME", ""),
        "password_set": bool(settings.get("COLLECTOR_PASSWORD")),
        "verify_tls": settings.get("COLLECTOR_INSECURE_SKIP_VERIFY", "true") != "true",
        "container": container,
        "container_status": container_status,
        "logs": logs,
    }


def _read_env_file(path):
    values = {}
    for line in _load_text(path).splitlines():
        try:
            parts = shlex.split(line, comments=True)
        except ValueError:
            continue
        if len(parts) == 1 and "=" in parts[0]:
            key, value = parts[0].split("=", 1)
            values[key] = value
    return values


PUBLIC_URL_CMD = "/usr/local/bin/go-euc-public-url.sh"
SET_HOSTNAME_CMD = "/usr/local/bin/go-euc-set-hostname.sh"
BENCHMARKLE_CMD = "/usr/local/bin/go-euc-benchmarkle.py"
# Testing section (GO-EUC/benchmarkle): GET and POST routes -> go-euc-benchmarkle.py commands.
BENCHMARKLE_GET = {"status": "status", "research": "research-list", "runs": "runs",
                   "azure-subscriptions": "azure-subscriptions", "aws-regions": "aws-regions", "gcp-regions": "gcp-regions",
                   "gcp-billing": "gcp-billing",
                   "builder-context": "builder-context", "research-prs": "research-prs",
                   "claude-progress": "claude-progress"}
BENCHMARKLE_POST = {"github-token": "set-github-token", "github-token/clear": "clear-github-token",
                    "environment": "setup-environment", "azure-login": "azure-login", "azure-cancel": "azure-cancel",
                    "azure-setup": "azure-setup", "aws-login": "aws-login", "aws-login-code": "aws-login-code",
                    "aws-cancel": "aws-cancel", "aws-setup": "aws-setup", "gcp-login": "gcp-login",
                    "gcp-login-code": "gcp-login-code", "gcp-cancel": "gcp-cancel", "gcp-setup": "gcp-setup",
                    "cloud-signout": "cloud-signout", "run": "run-research", "run-progress": "run-progress",
                    "research-file": "research-file", "check-research": "check-research", "cloud-check": "cloud-check", "azure-check": "cloud-check",
                    "submit-research": "submit-research", "pr-status": "pr-status", "claude-research": "claude-research",
                    "nutanix-discover": "nutanix-discover", "nutanix-setup": "nutanix-setup", "nutanix-remove": "nutanix-remove",
                    "vsphere-discover": "vsphere-discover", "vsphere-setup": "vsphere-setup", "vsphere-remove": "vsphere-remove",
                    "proxmox-discover": "proxmox-discover", "proxmox-setup": "proxmox-setup", "proxmox-remove": "proxmox-remove",
                    "runner-setup": "runner-setup", "runner-remove": "runner-remove"}


def _benchmarkle(command, payload=b""):
    """Runs go-euc-benchmarkle.py; secrets only travel on stdin. Returns (http status, json)."""
    try:
        # Claude designing (and possibly repairing) a research can take several minutes.
        limit = 1300 if command == "claude-research" else 300
        result = subprocess.run([BENCHMARKLE_CMD, command], input=payload, capture_output=True, timeout=limit)
    except subprocess.TimeoutExpired:
        return 504, {"ok": False, "message": "The step took too long."}
    except OSError as err:
        return 500, {"ok": False, "message": f"Testing backend unavailable: {err}"}
    try:
        body = json.loads(result.stdout.decode("utf-8", "replace") or "{}")
    except ValueError:
        return 500, {"ok": False, "message": "Unexpected answer from the Testing backend."}
    return (200 if body.get("ok") else 400), body


ISO_CMD = "/usr/local/bin/go-euc-iso.py"
ISO_WORK_DIR = "/var/lib/go-euc/iso-work"  # go-euc-iso.py: <slot>.job (the upload) and <slot>.part (its data)
ISO_SLOTS = ("windows_server_2022", "windows_server_2025", "windows_11", "nutanix_virtio")
ISO_POST = ("download", "upload-start", "upload-finish", "cancel", "delete", "check-updates")
ISO_CHUNK_MAX = 20 * 1024 * 1024  # nginx allows 20 MB on /api/iso/upload; the page sends 16 MB chunks


LOCAL_ACCESS_CMD = "/usr/local/bin/go-euc-local-access.sh"
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")  # shared address space (Tailscale, carrier NAT): allowed as internal


def _own_subnets():
    """The IPv4 subnets the appliance itself is on (Docker's networks left out, as go-euc-local-access.sh does)."""
    try:
        out = subprocess.run(["ip", "-o", "-4", "addr", "show", "scope", "global"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    nets = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) > 3 and parts[1] != "docker0" and not parts[1].startswith(("br-", "veth")):
            net = str(ipaddress.ip_interface(parts[3]).network)
            if net not in nets:
                nets.append(net)
    return nets


def _local_subnets_status():
    extra = _read_env_file(CONFIG_ENV_FILE).get("APPLIANCE_EXTRA_LOCAL_SUBNETS", "")
    return {"ok": True, "own": _own_subnets(), "extra": [x for x in re.split(r"[\s,]+", extra) if x]}


def _set_local_subnets(raw_body):
    """Extra internal networks (APPLIANCE_EXTRA_LOCAL_SUBNETS): private ranges and 100.64.0.0/10 only, because they can
    read /config.txt without a login and keep the appliance login when Google sign-in is on."""
    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except (ValueError, UnicodeDecodeError):
        return 400, {"ok": False, "message": "Invalid JSON payload."}
    wanted = [x for x in re.split(r"[\s,;]+", str(payload.get("extra", ""))) if x]
    if len(wanted) > 20:
        return 400, {"ok": False, "message": "At most 20 networks."}
    nets = []
    for item in wanted:
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError:
            return 400, {"ok": False, "message": f"{item} isn't a network: write it like 10.20.0.0/24."}
        if net.version != 4:
            return 400, {"ok": False, "message": f"{item}: IPv4 networks only."}
        if net.prefixlen < 8:
            return 400, {"ok": False, "message": f"{item} is too wide: use a network of /8 or smaller."}
        if not (net.is_private or net.subnet_of(TAILSCALE_NET)) or net.is_loopback or net.is_link_local:
            return 400, {"ok": False, "message": f"{item} isn't a private network: only private ranges (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16) and 100.64.0.0/10 can be internal."}
        if str(net) not in nets:
            nets.append(str(net))
    lines = [l for l in _load_text(CONFIG_ENV_FILE).splitlines() if not re.match(r"^\s*(export\s+)?APPLIANCE_EXTRA_LOCAL_SUBNETS=", l)]
    if nets:
        lines.append(f"APPLIANCE_EXTRA_LOCAL_SUBNETS={shlex.quote(' '.join(nets))}")
    os.makedirs(os.path.dirname(CONFIG_ENV_FILE), exist_ok=True)
    with open(CONFIG_ENV_FILE + ".tmp", "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(CONFIG_ENV_FILE + ".tmp", CONFIG_ENV_FILE)
    try:
        result = subprocess.run([LOCAL_ACCESS_CMD], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as err:
        return 500, {"ok": False, "message": f"Saved, but applying failed: {err}"}
    status = _local_subnets_status()
    status["output"] = (result.stdout + result.stderr)[-2000:]
    status["message"] = (f"Internal networks: {', '.join(status['own'] + status['extra'])}." if result.returncode == 0
                         else "Saved, but go-euc-local-access.sh reported an error (see the output).")
    return (200 if result.returncode == 0 else 500), status


RELEASE_CMD = "/usr/local/bin/go-euc-release.py"
SCHEDULE_CMD = "/usr/local/bin/go-euc-update-schedule.py"
SECURITY_SCAN_CMD = "/usr/local/bin/go-euc-security-scan.py"
CONTAINERS_CMD = "/usr/local/bin/go-euc-containers.py"
MCP_CMD = "/usr/local/bin/go-euc-mcp.py"
MCP_BODY_MAX = 1024 * 1024
BACKUP_CMD = "/usr/local/bin/go-euc-backup.py"
BACKUP_UPLOAD_DIR = "/var/backups/go-euc/uploads"  # go-euc-backup.py upload-start: upload.json and upload.part
BACKUP_CHUNK_MAX = 20 * 1024 * 1024  # nginx allows 20 MB on /api/backups/upload; the page sends 16 MB chunks


def _json_cmd(cmd, payload=b"", timeout=120):
    """Runs one of the appliance's JSON commands (stdin in, JSON out). Returns (http status, json)."""
    try:
        result = subprocess.run(cmd, input=payload, capture_output=True, timeout=timeout)
        body = json.loads(result.stdout.decode("utf-8", "replace") or "{}")
    except subprocess.TimeoutExpired:
        return 504, {"ok": False, "message": "The step took too long."}
    except (OSError, ValueError) as err:
        return 500, {"ok": False, "message": f"Backend unavailable: {err}"}
    return (200 if body.get("ok") else 400), body


# GO-EUC tunnel (go-euc-tunnel.py, Setup > Access > GO-EUC tunnel): a GO-EUC member signs in with Google through the
# relay (purpose=tunnel). The browser carries only a one-time code (cookie) and the relay's signed note; the secret
# behind the note's "claim" stays here, and go-euc-tunnel.py sends it straight to the relay, which returns the tunnel.
TUNNEL_CMD = "/usr/local/bin/go-euc-tunnel.py"
TUNNEL_COOKIE = "__Host-goeuc_tunnel"
TUNNEL_SETTINGS = "/etc/go-euc/tunnel.env"         # go-euc-tunnel.py: TUNNEL_HOSTNAME, TUNNEL_EMAIL (who set it up)
TUNNEL_TOKEN_FILE = "/etc/go-euc/tunnel-token.env"  # go-euc-tunnel.py: TUNNEL_TOKEN (connector token, base64 JSON)
# Who may open the appliance through the tunnel (Continue with Google): TUNNEL_ACCESS = owner (only who set it up, the
# default), list (the owner and TUNNEL_ALLOW, comma-separated go-euc.com addresses) or members (every GO-EUC member).
# Its own file, so setting the tunnel up again keeps it. The local network is not affected.
TUNNEL_ACCESS_FILE = "/etc/go-euc/tunnel-access.env"
TUNNEL_ACCESS_MODES = ("owner", "list", "members")
TUNNEL_ALLOW_MAX = 50
_tunnel_pending = {}   # one-time code -> {"origin", "secret", "exp"}
_tunnel_last = {}      # the last setup's outcome, for the card: {"ok", "message", "at"}


def _tunnel(command, payload=b"", timeout=120):
    """Runs go-euc-tunnel.py. Returns (http status, json)."""
    try:
        result = subprocess.run([TUNNEL_CMD, command], input=payload, capture_output=True, timeout=timeout)
        body = json.loads(result.stdout.decode("utf-8", "replace") or "{}")
    except subprocess.TimeoutExpired:
        return 504, {"ok": False, "message": "The tunnel step took too long."}
    except (OSError, ValueError) as err:
        return 500, {"ok": False, "message": f"GO-EUC tunnel backend unavailable: {err}"}
    return (200 if body.get("ok") else 400), body


def _tunnel_access():
    """{"mode", "allow", "owner"}: who may open the appliance through the tunnel."""
    s = _read_env_file(TUNNEL_ACCESS_FILE)
    mode = s.get("TUNNEL_ACCESS", "owner")
    allow = [a for a in (x.strip().lower() for x in s.get("TUNNEL_ALLOW", "").split(",")) if a]
    owner = _read_env_file(TUNNEL_SETTINGS).get("TUNNEL_EMAIL", "").strip().lower()
    return {"mode": mode if mode in TUNNEL_ACCESS_MODES else "owner", "allow": allow, "owner": owner}


def _tunnel_current_id():
    """The id of the tunnel this appliance runs (inside its connector token), or "". Not secret: the relay's
    confirmation page uses it to say "set up again on the same appliance"; moving a tunnel needs the token itself."""
    token = _read_env_file(TUNNEL_TOKEN_FILE).get("TUNNEL_TOKEN", "")
    try:
        tid = str(json.loads(base64.b64decode(token, validate=True)).get("t", ""))
    except (ValueError, AttributeError, TypeError):
        return ""
    return tid if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", tid) else ""


def _tunnel_allows(email):
    """May this (already checked) GO-EUC member open the appliance through the tunnel? Without a recorded owner
    only "members" lets anyone in."""
    email = (email or "").strip().lower()
    access = _tunnel_access()
    if access["mode"] == "members":
        return True
    if email and email == access["owner"]:
        return True
    return access["mode"] == "list" and email in access["allow"]


def _save_tunnel_access(raw_body):
    try:
        data = json.loads(raw_body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict) or data.get("mode") not in TUNNEL_ACCESS_MODES:
        return 400, {"ok": False, "message": "Send JSON: {\"mode\": \"owner\" | \"list\" | \"members\", \"allow\": [...]}."}
    raw = data.get("allow", [])
    if isinstance(raw, str):
        raw = re.split(r"[\s,;]+", raw)
    if not isinstance(raw, list):
        return 400, {"ok": False, "message": "allow: a list of go-euc.com addresses."}
    allow = []
    for item in raw:
        email = str(item).strip().lower()
        if not email:
            continue
        if not re.fullmatch(r"[a-z0-9._%+\-]{1,64}@" + re.escape(GOEUC_DOMAIN), email):
            return 400, {"ok": False, "message": f"{email[:80]} isn't a GO-EUC (@{GOEUC_DOMAIN}) address."}
        if email not in allow:
            allow.append(email)
    if len(allow) > TUNNEL_ALLOW_MAX:
        return 400, {"ok": False, "message": f"At most {TUNNEL_ALLOW_MAX} addresses."}
    mode = data["mode"]  # the addresses are kept with every mode, so switching back to "list" brings them back
    os.makedirs(os.path.dirname(TUNNEL_ACCESS_FILE), exist_ok=True)
    tmp = TUNNEL_ACCESS_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("# Who may open this appliance through the GO-EUC tunnel (go-euc-webfiles.py, Setup > Access).\n")
        fh.write(f"TUNNEL_ACCESS={mode}\nTUNNEL_ALLOW={','.join(allow)}\n")
    os.replace(tmp, TUNNEL_ACCESS_FILE)
    message = {"owner": "Saved: only you can open it through the tunnel.",
               "list": f"Saved: you and {len(allow)} other{'' if len(allow) == 1 else 's'} can open it through the tunnel.",
               "members": "Saved: every GO-EUC member can open it through the tunnel."}[mode]
    return 200, {"ok": True, "message": message, "access": _tunnel_access()}


def _tunnel_status():
    status, body = _tunnel("status", timeout=60)
    body["access"] = _tunnel_access()
    body["google"] = True
    body["relay"] = GOOGLE_RELAY
    if _tunnel_last:
        body["last"] = dict(_tunnel_last)
    return status, body


def _iso(command, payload=b""):
    """Runs go-euc-iso.py (Windows ISOs for on-prem image builds). Returns (http status, json)."""
    try:
        result = subprocess.run([ISO_CMD, command], input=payload, capture_output=True, timeout=120)
        body = json.loads(result.stdout.decode("utf-8", "replace") or "{}")
    except subprocess.TimeoutExpired:
        return 504, {"ok": False, "message": "The step took too long."}
    except (OSError, ValueError) as err:
        return 500, {"ok": False, "message": f"ISO backend unavailable: {err}"}
    return (200 if body.get("ok") else 400), body


def _iso_upload_chunk(query, body):
    """Appends one chunk of a browser upload to the slot's partial file. The chunk must start where the file ends
    (?offset=), so a retried or resumed upload never writes twice; on a mismatch the answer says where to go on."""
    q = urllib.parse.parse_qs(query)
    slot = (q.get("slot") or [""])[0]
    if slot not in ISO_SLOTS:
        return 400, {"ok": False, "message": "Unknown ISO."}
    try:
        offset = int((q.get("offset") or [""])[0])
    except ValueError:
        return 400, {"ok": False, "message": "Missing offset."}
    try:
        with open(os.path.join(ISO_WORK_DIR, f"{slot}.job"), encoding="utf-8") as fh:
            job = json.load(fh)
    except (OSError, ValueError):
        job = {}
    part = os.path.join(ISO_WORK_DIR, f"{slot}.part")
    if job.get("kind") != "upload" or not os.path.exists(part):
        return 409, {"ok": False, "message": "This upload was cancelled or finished: start it again."}
    with open(part, "ab") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        current = os.fstat(fh.fileno()).st_size
        if offset != current:
            return 409, {"ok": False, "offset": current, "message": f"Expected the chunk at {current}."}
        if offset + len(body) > int(job.get("size", 0)):
            return 400, {"ok": False, "message": "More data than the file size given at the start."}
        fh.write(body)
        return 200, {"ok": True, "offset": offset + len(body)}


def _backup_upload_chunk(query, body):
    """One chunk of a backup upload (Maintenance > Backups), like an ISO upload: it must start where the file ends."""
    try:
        offset = int((urllib.parse.parse_qs(query).get("offset") or [""])[0])
    except ValueError:
        return 400, {"ok": False, "message": "Missing offset."}
    try:
        with open(os.path.join(BACKUP_UPLOAD_DIR, "upload.json"), encoding="utf-8") as fh:
            job = json.load(fh)
    except (OSError, ValueError):
        job = {}
    part = os.path.join(BACKUP_UPLOAD_DIR, "upload.part")
    if not job or not os.path.exists(part):
        return 409, {"ok": False, "message": "This upload was cancelled or finished: start it again."}
    with open(part, "ab") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        current = os.fstat(fh.fileno()).st_size
        if offset != current:
            return 409, {"ok": False, "offset": current, "message": f"Expected the chunk at {current}."}
        if offset + len(body) > int(job.get("size", 0)):
            return 400, {"ok": False, "message": "More data than the file size given at the start."}
        fh.write(body)
        return 200, {"ok": True, "offset": offset + len(body)}


def _public_address():
    """KEY=value pairs from go-euc-public-url.sh (empty dict if it is unavailable)."""
    try:
        out = subprocess.run([PUBLIC_URL_CMD], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def _public_hostname_status():
    config = _read_env_file(CONFIG_ENV_FILE)
    public = _public_address()
    return {
        "hostname": config.get("APPLIANCE_PUBLIC_HOSTNAME", ""),
        "letsencrypt_domain": config.get("APPLIANCE_LETSENCRYPT_DOMAIN", ""),
        "source": public.get("PUBLIC_SOURCE", ""),
        "base_url": public.get("PUBLIC_BASE", ""),
        "tls_verify": public.get("PUBLIC_TLS_VERIFY") == "true",
    }


def _proxmox_metric_server(request_host):
    """Settings for Proxmox VE's built-in Metric Server (InfluxDB, HTTPS) pushing to this appliance."""
    credentials = _read_env_file(CREDENTIALS_FILE)
    config = _read_env_file(CONFIG_ENV_FILE)
    public = _public_address()
    if public.get("PUBLIC_SOURCE", "ip") == "ip":
        # Use the address the browser used to reach this page (same network as Proxmox).
        server = (request_host or "").split(":")[0]
    else:
        server = public.get("PUBLIC_HOST", "")
    return {
        "server": server,
        "port": int(public.get("PUBLIC_PORT") or config.get("APPLIANCE_HTTPS_PORT") or 443),
        "protocol": "https",
        "api_path_prefix": "/influx",
        "organization": credentials.get("SAVED_INFLUX_ADMIN_ORG", ""),
        "bucket": PROXMOX_PUSH_BUCKET,
        "token": credentials.get("SAVED_PROXMOX_WRITE_TOKEN", ""),
        "verify_certificate": public.get("PUBLIC_TLS_VERIFY") == "true",
    }


PORT_PROFILES = {"standard": (80, 443), "alternative": (8080, 4443)}
SET_PORTS_CMD = "/usr/local/bin/go-euc-set-ports.sh"


def _web_ports():
    config = _read_env_file(CONFIG_ENV_FILE)
    http_port = int(config.get("APPLIANCE_HTTP_PORT") or 80)
    https_port = int(config.get("APPLIANCE_HTTPS_PORT") or 443)
    profile = next((name for name, ports in PORT_PROFILES.items() if ports == (http_port, https_port)), "custom")
    return {"http": http_port, "https": https_port, "profile": profile,
            "profiles": {name: {"http": p[0], "https": p[1]} for name, p in PORT_PROFILES.items()}}


# ----------------------------------------------------------------------------- network (Setup > Network)
# DHCP (the default) or a static address, through go-euc-change-ip --try: the change is put back unless the browser
# confirms it from the appliance's new address within NETWORK_TRY_SECONDS (POST /api/network/confirm).
CHANGE_IP_CMD = "/usr/local/bin/go-euc-change-ip.sh"
NETWORK_TRY_SECONDS = 300
NETWORK_PENDING_FILE = "/run/go-euc/network-pending.json"
NETWORK_CONFIRM_FILE = "/run/go-euc/network-confirmed"


def _run_text(args):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _network_pending():
    try:
        data = json.load(open(NETWORK_PENDING_FILE, encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("until", 0) < time.time():
        return None
    data["seconds_left"] = max(0, int(data["until"] - time.time()))
    return data


def _network_status():
    config = _read_env_file(CONFIG_ENV_FILE)
    route = _run_text(["ip", "route", "show", "default"]).split()
    iface = route[route.index("dev") + 1] if "dev" in route else ""
    gateway = route[route.index("via") + 1] if "via" in route else ""
    address, dynamic = "", False
    for line in _run_text(["ip", "-4", "-o", "addr", "show", "dev", iface, "scope", "global"]).splitlines() if iface else []:
        parts = line.split()
        if len(parts) > 3:
            address, dynamic = parts[3], "dynamic" in parts  # a DHCP lease is "dynamic"
            break
    dns = []
    for line in _run_text(["resolvectl", "dns", iface] if iface else ["true"]).splitlines():
        if ":" in line:
            dns += [d for d in line.split(":", 1)[1].split() if d not in dns]
    try:
        mac = open(f"/sys/class/net/{iface}/address", encoding="utf-8").read().strip() if iface else ""
    except OSError:
        mac = ""
    # What is in effect (the address itself) and what is saved (config.env): they differ when a netplan file was
    # changed by hand, for example.
    configured = config.get("APPLIANCE_NET_MODE") or ("static" if config.get("APPLIANCE_STATIC_IP_CIDR") else "dhcp")
    mode = "dhcp" if dynamic else ("static" if address else configured)
    return {"ok": True, "mode": mode, "configured": configured, "iface": iface, "address": address, "gateway": gateway, "dns": dns, "mac": mac,
            "https_port": _web_ports()["https"], "pending": _network_pending(), "try_seconds": NETWORK_TRY_SECONDS}


def _set_network(raw_body):
    try:
        data = json.loads(raw_body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return 400, {"ok": False, "message": "Invalid JSON payload."}
    if not isinstance(data, dict):
        return 400, {"ok": False, "message": "Invalid JSON payload."}
    if _network_pending():
        return 409, {"ok": False, "message": "A network change is still waiting for its confirmation."}
    now = _network_status()
    mode = str(data.get("mode", ""))
    if mode == "dhcp":
        args, target = ["dhcp"], "dhcp"
    elif mode == "static":
        try:
            iface = ipaddress.ip_interface(str(data.get("address", "")).strip())
            gateway = ipaddress.ip_address(str(data.get("gateway", "")).strip())
        except ValueError:
            return 400, {"ok": False, "message": "Enter the address with its prefix (192.168.1.50/24) and the gateway "
                                                 "(192.168.1.1)."}
        if iface.version != 4 or gateway.version != 4 or not 8 <= iface.network.prefixlen <= 30:
            return 400, {"ok": False, "message": "IPv4 only, with a prefix from /8 to /30."}
        if iface.ip in (iface.network.network_address, iface.network.broadcast_address) or iface.ip.is_loopback \
                or iface.ip.is_multicast or iface.ip.is_link_local:
            return 400, {"ok": False, "message": f"{iface.ip} can't be the appliance's address in {iface.network}."}
        if gateway not in iface.network or gateway == iface.ip:
            return 400, {"ok": False, "message": f"The gateway must be another address in {iface.network}."}
        dns = [d for d in re.split(r"[\s,;]+", str(data.get("dns", "")).strip()) if d]
        try:
            dns = [str(ipaddress.IPv4Address(d)) for d in dns][:3]
        except ValueError:
            return 400, {"ok": False, "message": "DNS servers: IPv4 addresses, separated by commas."}
        if not dns:
            return 400, {"ok": False, "message": "Enter at least one DNS server."}
        if str(iface) == now["address"] and str(gateway) == now["gateway"] and now["mode"] == now["configured"] == "static" \
                and dns == now["dns"][:len(dns)]:
            return 200, {"ok": True, "changed": False, "message": "These are the current settings already."}
        if str(iface.ip) != now["address"].split("/")[0] and subprocess.run(
                ["ping", "-c1", "-W2", str(iface.ip)], capture_output=True).returncode == 0:
            return 409, {"ok": False, "message": f"{iface.ip} already answers on the network: pick a free address."}
        args, target = [str(iface), str(gateway), ",".join(dns)], str(iface.ip)
    else:
        return 400, {"ok": False, "message": "mode: dhcp or static."}
    if mode == "dhcp" and now["mode"] == "dhcp" and now["configured"] == "dhcp":
        return 200, {"ok": True, "changed": False, "message": "The appliance uses DHCP already."}
    # Applying the change can cut this very connection: run it a few seconds later as its own systemd unit, so this
    # response reaches the browser first.
    unit = f"goeuc-network-{int(time.time())}"
    result = subprocess.run(["systemd-run", "--unit", unit, "--collect", "--on-active=3", CHANGE_IP_CMD,
                             "--try", str(NETWORK_TRY_SECONDS), *args], capture_output=True, text=True)
    if result.returncode != 0:
        return 500, {"ok": False, "message": f"Could not schedule the change: {result.stderr.strip()[:200]}"}
    port = now["https_port"]
    url = None if target == "dhcp" else f"https://{target}{'' if port == 443 else f':{port}'}/#setup"
    return 200, {"ok": True, "changed": True, "url": url, "same_address": target == now["address"].split("/")[0],
                 "try_seconds": NETWORK_TRY_SECONDS}


def _confirm_network():
    """Keeps a change made with --try. Only once it is live ("applied"): a page that still reaches the appliance then
    proves the new settings work."""
    pending = _network_pending()
    if not pending:
        return 200, {"ok": True, "confirmed": False, "message": "No network change is waiting."}
    if not pending.get("applied"):
        return 409, {"ok": False, "confirmed": False, "message": "The change isn't live yet: confirm it in a moment."}
    os.makedirs(os.path.dirname(NETWORK_CONFIRM_FILE), exist_ok=True)
    with open(NETWORK_CONFIRM_FILE, "w", encoding="utf-8") as fh:
        fh.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + "\n")
    return 200, {"ok": True, "confirmed": True, "message": "Network change kept."}


COLLECTOR_ROUTE = re.compile(r"^/api/collectors/([a-z]+)/(status|configure|disable)$")


def _telegraf_listing():
    text = "\nCurrent /telegraf files:\n"
    try:
        files = sorted(p.name for p in pathlib.Path(os.path.join(PUBLIC_DIR, "telegraf")).glob("*") if p.is_file())
        text += "\n".join(files) + ("\n" if files else "")
    except Exception as exc:
        text += f"<failed to list files: {exc}>\n"
    return text


def _match_collector_route(path):
    match = COLLECTOR_ROUTE.fullmatch(urllib.parse.urlsplit(path).path)
    if not match or match.group(1) not in COLLECTORS:
        return None
    return match.group(1), match.group(2)


# ----------------------------------------------------------------------------- web sign-in (the /login page)
# The landing page, /api/ and the ISO uploads need the appliance login (goeucadmin). nginx asks
# /api/session/check (auth_request, rendered by go-euc-sso.py) before each such request: a valid session cookie
# from the /login page lets it through, and so does an HTTP basic auth header with the same login (scripts, curl -u).
# Sessions live in SESSION_FILE (root-only) and end when the password changes (the htpasswd line is part of them).
# /telegraf/ keeps nginx's own basic auth: Windows clients download from it with a username and password.
# Continue with Google: GO-EUC's sign-in relay (GOOGLE_RELAY, a Cloudflare Worker, cloudflare/auth-relay) is the one fixed
# Google OAuth callback for every appliance, so it works on a private IP too. /api/session/google/start gives the browser
# a one-time code (cookie, 10 minutes) and sends it to the relay; the relay returns it to /login/google/callback with a
# note signed by its Ed25519 key (GOOGLE_RELAY_KEY): the Google address, this appliance's origin and that code, valid
# for two minutes. Only GO-EUC members (go-euc.com Workspace accounts) get a session; always on, not a setting.
HTPASSWD_FILE = "/opt/influx-grafana/nginx/auth/htpasswd"
SESSION_FILE = "/var/lib/go-euc/web-sessions.json"
# __Host- cookies: only this exact host can set them (Secure, Path=/, no Domain), so another *.go-euc.com site (another
# member's tunnel, the website) can't plant one. Renamed from goeuc_session: signing in once after the update.
SESSION_COOKIE = "__Host-goeuc_session"
SESSION_SHORT = 12 * 3600     # until the browser closes, at most 12 hours
SESSION_LONG = 7 * 86400      # "Keep me signed in on this device"
LOGIN_MAX_FAILS = 5           # wrong passwords from one address before sign-in pauses
LOGIN_PAUSE = 60              # seconds
BASIC_CACHE_SECONDS = 300
RELEASE_FILE = "/etc/go-euc/release"
GOOGLE_RELAY = "https://auth.go-euc.com"
GOOGLE_RELAY_KEY = "rzREBZHCbp3MJZ2SBZhKJuReSRff3t1eLj3LGTTDbSs"  # the relay's Ed25519 public key (raw, base64url)
GOEUC_DOMAIN = "go-euc.com"   # GO-EUC members (the relay's Google client is internal to this Workspace)
GOOGLE_COOKIE = "__Host-goeuc_google"
GOOGLE_PENDING_SECONDS = 600
GOOGLE_LAST_OK = "/var/lib/go-euc/google-last-ok.json"  # the last Google sign-in here (go-euc-sso.py status)
_google_pending = {}         # one-time code -> {"origin", "next", "remember", "exp"}
_session_lock = threading.Lock()
_login_fails = {}             # client address -> [failures, paused until]
_basic_ok = {}                # sha256 of an Authorization header -> (valid until, htpasswd fingerprint)


def _htpasswd_entry():
    """(user, hash, fingerprint) of the appliance login, or ("", "", "")."""
    try:
        line = open(HTPASSWD_FILE, encoding="utf-8").readline().strip()
    except OSError:
        return "", "", ""
    user, _, hashed = line.partition(":")
    if not user or not hashed:
        return "", "", ""
    return user, hashed, hashlib.sha256(line.encode()).hexdigest()[:16]


def _verify_login(username, password):
    """True when username/password match the htpasswd entry (SHA-512 crypt, as first boot writes it)."""
    user, hashed, _ = _htpasswd_entry()
    match = re.match(r"^\$6\$([./0-9A-Za-z]{1,16})\$", hashed)
    if not match or not isinstance(password, str) or not password or "\n" in password or len(password) > 1024:
        return False
    try:
        out = subprocess.run(["openssl", "passwd", "-6", "-salt", match.group(1), "-stdin"], input=password + "\n",
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return False
    return hmac.compare_digest(out, hashed) and hmac.compare_digest(str(username), user)


def _login_paused(addr):
    """Seconds this address still has to wait, or 0."""
    entry = _login_fails.get(addr)
    if entry and entry[1] > time.time():
        return int(entry[1] - time.time()) + 1
    return 0


def _login_failed(addr):
    """Counts a wrong password; returns (tries left before the pause, pause seconds)."""
    with _session_lock:
        entry = _login_fails.setdefault(addr, [0, 0.0])
        if entry[1] and entry[1] <= time.time():
            entry[:] = [0, 0.0]
        entry[0] += 1
        if entry[0] >= LOGIN_MAX_FAILS:
            entry[:] = [0, time.time() + LOGIN_PAUSE]
            return 0, LOGIN_PAUSE
        return LOGIN_MAX_FAILS - entry[0], 0


def _load_sessions():
    try:
        data = json.load(open(SESSION_FILE, encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_sessions(sessions):
    os.makedirs(os.path.dirname(SESSION_FILE), exist_ok=True)
    tmp = SESSION_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(sessions, fh)
    os.replace(tmp, SESSION_FILE)


def _token_key(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _new_session(user, remember, addr, method="password"):
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _session_lock:
        sessions = {k: v for k, v in _load_sessions().items() if v.get("exp", 0) > now}
        sessions[_token_key(token)] = {"user": user, "exp": now + (SESSION_LONG if remember else SESSION_SHORT),
                                       "fp": _htpasswd_entry()[2], "created": int(now), "addr": addr, "method": method}
        _save_sessions(sessions)
    return token


def _end_session(token):
    if not token:
        return
    with _session_lock:
        sessions = _load_sessions()
        if sessions.pop(_token_key(token), None) is not None:
            _save_sessions(sessions)


def _session_entry(token):
    """The session for a cookie token, or None (expired, signed out, or the password changed since)."""
    if not token or len(token) > 100:
        return None
    entry = _load_sessions().get(_token_key(token))
    if entry and entry.get("exp", 0) > time.time() and entry.get("fp") == _htpasswd_entry()[2]:
        return entry
    return None


def _session_valid(token):
    return _session_entry(token) is not None


def _cookie_token(headers):
    raw = headers.get("Cookie") or ""
    try:
        jar = http.cookies.SimpleCookie(raw)
    except http.cookies.CookieError:
        return ""
    return jar[SESSION_COOKIE].value if SESSION_COOKIE in jar else ""


def _basic_valid(headers, addr):
    """An HTTP basic auth header with the appliance login (scripts); failures count like the sign-in page's."""
    header = headers.get("Authorization") or ""
    if not header.lower().startswith("basic "):
        return False
    key, fp = hashlib.sha256(header.encode()).hexdigest(), _htpasswd_entry()[2]
    cached = _basic_ok.get(key)
    if cached and cached[0] > time.time() and cached[1] == fp:
        return True
    if _login_paused(addr):
        return False
    try:
        user, _, password = base64.b64decode(header[6:].strip(), validate=True).decode("utf-8").partition(":")
    except (ValueError, UnicodeDecodeError):
        return False
    if _verify_login(user, password):
        _basic_ok[key] = (time.time() + BASIC_CACHE_SECONDS, fp)
        return True
    _login_failed(addr)
    return False


def _google_allowed(email, hd):
    """A GO-EUC member: a Google Workspace account of GOEUC_DOMAIN (Google's own hd claim, not just the address).
    The relay's Google client is internal to that Workspace, so nobody else gets through it anyway."""
    email, hd = (email or "").lower(), (hd or "").lower()
    return hd == GOEUC_DOMAIN and email.endswith("@" + hd)


def _record_google_ok(email):
    try:
        os.makedirs(os.path.dirname(GOOGLE_LAST_OK), exist_ok=True)
        tmp = GOOGLE_LAST_OK + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"email": email, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}, fh)
        os.replace(tmp, GOOGLE_LAST_OK)
    except OSError:
        pass


def _verify_relay_note(note):
    """The relay's note as a dict when its Ed25519 signature is valid, else None."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    def unb64(value):
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))

    try:
        body, sig = str(note).split(".")
        Ed25519PublicKey.from_public_bytes(unb64(GOOGLE_RELAY_KEY)).verify(unb64(sig), body.encode())
        data = json.loads(unb64(body))
    except (ValueError, InvalidSignature, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _session_status(external):
    out = {"ok": True, "local": not external, "google": True, "password": not external, "goeuc_members": True}
    out["login_page"] = os.path.exists(os.path.join(PUBLIC_DIR, "login", "index.html"))
    if not external:  # the appliance's name and release only for its own network
        out["hostname"] = socket.gethostname()
        out["release"] = _read_env_file(RELEASE_FILE).get("APPLIANCE_RELEASE", "")
    return out


def _safe_next(value):
    """Where to go after signing in: a path on this appliance only (no //host or scheme)."""
    value = value if isinstance(value, str) else ""
    if not value.startswith("/") or value.startswith("//") or "\\" in value or len(value) > 500 or value.startswith("/login"):
        return "/"
    return value


class GoEucHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=PUBLIC_DIR, **kwargs)

    def _send_json(self, status, payload):
        body = json.dumps(payload, indent=2).encode("utf-8", "replace")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _run_json_command(self, cmd, timeout, ok_message, fail_message, extra=None):
        try:
            result = subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            self._send_json(504, {"ok": False, "message": f"Timed out after {timeout} seconds."})
            return
        payload = {
            "ok": result.returncode == 0,
            "message": ok_message if result.returncode == 0 else fail_message,
            "output": (result.stdout or "") + (result.stderr or ""),
        }
        payload.update(extra or {})
        self._send_json(200 if result.returncode == 0 else 500, payload)

    def _stream_command(self, cmd, timeout, epilogue=None):
        """Send a command's output while it runs (landing page Activity panel, ?stream=1).

        The status is always 200: the last line is "[go-euc] exit code N". If the browser goes away the
        command keeps running to the end (a full update must not be cut short).
        """
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")  # nginx: pass each chunk on at once
        self.end_headers()
        client = {"gone": False}

        def send(data):
            if client["gone"]:
                return
            try:
                self.wfile.write(data)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                client["gone"] = True

        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        except OSError as exc:
            send(f"could not start: {exc}\n[go-euc] exit code 127\n".encode())
            return
        timed_out = threading.Event()

        def stop():
            timed_out.set()
            proc.kill()

        timer = threading.Timer(timeout, stop)
        timer.start()
        try:
            for line in iter(proc.stdout.readline, b""):
                send(line)
            rc = proc.wait()
        finally:
            timer.cancel()
        if timed_out.is_set():
            send(f"\nTimed out after {timeout} seconds.\n".encode())
        if epilogue:
            send(epilogue().encode("utf-8", "replace"))
        send(f"\n[go-euc] exit code {rc}\n".encode())

    def _client_addr(self):
        return self.headers.get("X-Real-IP") or "local"

    def _session_check(self):
        """nginx auth_request: 204 lets the request through, 401 sends the browser to /login. From outside (only when
        "from outside, only Google" is on) only a session started with Google counts. A Google session answers its
        address in X-Auth-Request-Email, for Grafana's single sign-on."""
        addr = self._client_addr()
        entry = _session_entry(_cookie_token(self.headers))
        if self.headers.get("X-GOEUC-External") == "1":
            ok = bool(entry) and entry.get("method") == "google"
            if ok and self.headers.get("X-GOEUC-Tunnel") == "1" and not _tunnel_allows(entry.get("user")):
                _end_session(_cookie_token(self.headers))  # the tunnel's access changed since it signed in
                ok = False
        else:
            ok = bool(entry) or _basic_valid(self.headers, addr)
        self.send_response(204 if ok else 401)
        if ok and entry and entry.get("method") == "google":
            self.send_header("X-Auth-Request-Email", entry.get("user", ""))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _session_login(self, raw_body):
        addr = self._client_addr()
        if self.headers.get("X-GOEUC-External") == "1":
            self._send_json(403, {"ok": False, "message": "From outside the appliance's network, only Continue with Google works."})
            return
        wait = _login_paused(addr)
        if wait:
            self._send_json(429, {"ok": False, "paused": wait,
                                  "message": f"Too many wrong passwords: try again in {wait} seconds."})
            return
        try:
            data = json.loads(raw_body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        user, password = str(data.get("username", "")).strip(), data.get("password", "")
        if not _verify_login(user, password):
            left, paused = _login_failed(addr)
            if paused:
                message = f"That username and password don't match. Sign-in pauses for {paused} seconds."
            else:
                message = (f"That username and password don't match. {left} more "
                           f"{'try' if left == 1 else 'tries'}, then sign-in pauses for a minute.")
            self._send_json(401, {"ok": False, "left": left, "paused": paused, "message": message})
            return
        with _session_lock:
            _login_fails.pop(addr, None)
        remember = bool(data.get("remember"))
        token = _new_session(user, remember, addr)
        cookie = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; Secure; SameSite=Lax"
        if remember:
            cookie += f"; Max-Age={SESSION_LONG}"
        body = json.dumps({"ok": True, "next": _safe_next(data.get("next"))}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location, cookies=()):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _session_google_start(self, raw_body):
        """Continue with Google: a one-time code for this browser, and the relay link."""
        try:
            data = json.loads(raw_body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            data = {}
        data = data if isinstance(data, dict) else {}
        origin = str(data.get("origin", ""))
        if not re.fullmatch(r"https://[A-Za-z0-9.\-]+(:[0-9]{1,5})?|https://\[[0-9a-fA-F:]+\](:[0-9]{1,5})?", origin):
            self._send_json(400, {"ok": False, "message": "Open the sign-in page over https."})
            return
        nonce = secrets.token_urlsafe(32)
        now = time.time()
        with _session_lock:
            for key in [k for k, v in _google_pending.items() if v["exp"] < now]:
                _google_pending.pop(key, None)
            if len(_google_pending) >= 500:
                self._send_json(429, {"ok": False, "message": "Too many sign-ins in progress: try again in a few minutes."})
                return
            _google_pending[nonce] = {"origin": origin, "next": _safe_next(data.get("next")),
                                      "remember": bool(data.get("remember")), "exp": now + GOOGLE_PENDING_SECONDS}
        query = urllib.parse.urlencode({"return": origin, "nonce": nonce})
        body = json.dumps({"ok": True, "url": f"{GOOGLE_RELAY}/start?{query}"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", f"{GOOGLE_COOKIE}={nonce}; Path=/; HttpOnly; Secure; SameSite=Lax; "
                                       f"Max-Age={GOOGLE_PENDING_SECONDS}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _session_google_callback(self):
        """Back from the relay: check the note, this browser's one-time code and the allow-list, then sign in."""
        clear = f"{GOOGLE_COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0"
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        note = _verify_relay_note((query.get("note") or [""])[0])
        try:
            jar = http.cookies.SimpleCookie(self.headers.get("Cookie") or "")
            nonce = jar[GOOGLE_COOKIE].value if GOOGLE_COOKIE in jar else ""
        except http.cookies.CookieError:
            nonce = ""
        with _session_lock:
            pending = _google_pending.pop(nonce, None) if nonce else None
        now = time.time()
        why = ""
        if not note:
            why = "note"
        elif not pending or pending["exp"] < now or not hmac.compare_digest(str(note.get("nonce", "")), nonce):
            why = "expired"
        elif note.get("v") != 1 or note.get("aud") != pending["origin"] or not (note.get("iat", 0) - 60 <= now < note.get("exp", 0)):
            why = "note"
        elif not _google_allowed(note.get("email"), note.get("hd")):
            why = "not-allowed"
        elif self.headers.get("X-GOEUC-Tunnel") == "1" and not _tunnel_allows(note.get("email")):
            why = "tunnel-owner"
        if why:
            self._redirect(f"/login?google=failed&why={why}", [clear])
            return
        token = _new_session(note["email"], pending["remember"], self._client_addr(), method="google")
        _record_google_ok(note["email"])
        cookie = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; Secure; SameSite=Lax"
        if pending["remember"]:
            cookie += f"; Max-Age={SESSION_LONG}"
        self._redirect(pending["next"], [cookie, clear])

    def _tunnel_start(self, raw_body):
        """GO-EUC tunnel: a one-time code for this browser, and the relay link (Google sign-in, purpose=tunnel)."""
        try:
            data = json.loads(raw_body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            data = {}
        origin = str(data.get("origin", "")) if isinstance(data, dict) else ""
        if not re.fullmatch(r"https://[A-Za-z0-9.\-]+(:[0-9]{1,5})?|https://\[[0-9a-fA-F:]+\](:[0-9]{1,5})?", origin):
            self._send_json(400, {"ok": False, "message": "Open this page over https."})
            return
        nonce, secret = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        claim = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()).decode().rstrip("=")
        now = time.time()
        with _session_lock:
            for key in [k for k, v in _tunnel_pending.items() if v["exp"] < now]:
                _tunnel_pending.pop(key, None)
            if len(_tunnel_pending) >= 20:
                self._send_json(429, {"ok": False, "message": "Too many tunnel setups in progress: try again in a few minutes."})
                return
            _tunnel_pending[nonce] = {"origin": origin, "secret": secret, "exp": now + GOOGLE_PENDING_SECONDS}
        params = {"return": origin, "nonce": nonce, "purpose": "tunnel", "claim": claim}
        if _tunnel_current_id():
            params["have"] = _tunnel_current_id()
        query = urllib.parse.urlencode(params)
        body = json.dumps({"ok": True, "url": f"{GOOGLE_RELAY}/start?{query}"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", f"{TUNNEL_COOKIE}={nonce}; Path=/; HttpOnly; Secure; SameSite=Lax; "
                                       f"Max-Age={GOOGLE_PENDING_SECONDS}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _tunnel_callback(self):
        """Back from the relay: check the note against this browser's code, then claim the tunnel (go-euc-tunnel.py)."""
        clear = f"{TUNNEL_COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0"
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        raw_note = (query.get("note") or [""])[0]
        note = _verify_relay_note(raw_note)
        try:
            jar = http.cookies.SimpleCookie(self.headers.get("Cookie") or "")
            nonce = jar[TUNNEL_COOKIE].value if TUNNEL_COOKIE in jar else ""
        except http.cookies.CookieError:
            nonce = ""
        with _session_lock:
            pending = _tunnel_pending.pop(nonce, None) if nonce else None
        now = time.time()
        why = ""
        if not note:
            why = "note"
        elif not pending or pending["exp"] < now or not hmac.compare_digest(str(note.get("nonce", "")), nonce):
            why = "expired"
        elif (note.get("v") != 1 or note.get("purpose") != "tunnel" or note.get("aud") != pending["origin"]
              or not (note.get("iat", 0) - 60 <= now < note.get("exp", 0))):
            why = "note"
        elif str(note.get("hd", "")).lower() != GOEUC_DOMAIN or not str(note.get("email", "")).lower().endswith("@" + GOEUC_DOMAIN):
            why = "not-member"
        if why:
            _tunnel_last.update(ok=False, at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), message={
                "note": "The relay's answer wasn't valid for this appliance.",
                "expired": "That took too long, or started in another browser: try again.",
                "not-member": "Only GO-EUC members (go-euc.com Google accounts) can set up a GO-EUC tunnel.",
            }[why])
            self._redirect(f"/?tunnel=failed&why={why}#tunnelCard", [clear])
            return
        payload = json.dumps({"note": raw_note, "secret": pending["secret"], "email": note["email"]}).encode()
        _, result = _tunnel("claim", payload, timeout=900)
        _tunnel_last.update(ok=bool(result.get("ok")), message=result.get("message", ""),
                            at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        self._redirect(f"/?tunnel={'ok' if result.get('ok') else 'failed'}#tunnelCard", [clear])

    def _session_logout(self):
        _end_session(_cookie_token(self.headers))
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _backup_download(self):
        """A backup as a file download (Maintenance > Backups). A folder (a restore point) is sent as a tar made on the
        fly. Every download is logged with who asked for it: a backup holds the appliance's data and secrets."""
        item = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("id") or [""])[0]
        status, info = _json_cmd([BACKUP_CMD, "path", item])
        if status != 200:
            self._send_json(status, info)
            return
        entry = _session_entry(_cookie_token(self.headers)) or {}
        subprocess.run(["logger", "-t", "go-euc-backup",
                        f"download of {item} by {entry.get('user', 'basic auth')} from {self._client_addr()}"])
        name = re.sub(r'[^A-Za-z0-9._-]', '_', info["name"])
        self.send_response(200)
        self.send_header("Content-Type", "application/gzip" if name.endswith(".gz") else "application/x-tar")
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        if not info["dir"]:
            self.send_header("Content-Length", str(os.path.getsize(info["path"])))
        self.end_headers()
        try:
            if info["dir"]:
                proc = subprocess.Popen(["tar", "-C", os.path.dirname(info["path"]), "-cf", "-", os.path.basename(info["path"])],
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                try:
                    for chunk in iter(lambda: proc.stdout.read(1024 * 1024), b""):
                        self.wfile.write(chunk)
                finally:
                    proc.kill()
                    proc.wait()
            else:
                with open(info["path"], "rb") as fh:
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _mcp(self, method):
        """/mcp (go-euc-mcp.py): nginx passes it without the session gate; the bearer token is checked there."""
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length > MCP_BODY_MAX:
            self.send_error(413, "Request too large")
            return
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except (ValueError, UnicodeDecodeError):
            body = None
        request = {"method": method, "authorization": self.headers.get("Authorization", ""),
                   "external": self.headers.get("X-GOEUC-External") == "1", "body": body}
        try:
            r = subprocess.run([MCP_CMD, "http"], input=json.dumps(request).encode(), capture_output=True, timeout=1500)
            out = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
        except (OSError, ValueError, subprocess.TimeoutExpired) as err:
            out = {"status": 500, "body": {"error": f"MCP backend unavailable: {err}"}}
        status, payload = int(out.get("status") or 500), out.get("body")
        data = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.send_response(status)
        for k, v in (out.get("headers") or {}).items():
            self.send_header(k, v)
        if data:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _session_user(self):
        """The signed-in session's entry ({"user", "method", ...}) or None."""
        return _session_entry(_cookie_token(self.headers))

    def do_DELETE(self):
        if urllib.parse.urlsplit(self.path).path == "/mcp":
            self._mcp("DELETE")
            return
        self.send_error(405)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/mcp":
            self._mcp("GET")
            return
        if path == "/api/mcp-tokens":
            self._send_json(*_json_cmd([MCP_CMD, "token-list"]))
            return
        if path == "/api/session/check":
            self._session_check()
            return
        if path == "/api/session/google/callback":
            self._session_google_callback()
            return
        if path == "/api/session/status":
            status = _session_status(self.headers.get("X-GOEUC-External") == "1")
            entry = _session_entry(_cookie_token(self.headers))
            if entry and self.headers.get("X-GOEUC-External") == "1":  # the same rules as the session check
                entry = entry if entry.get("method") == "google" else None
                if entry and self.headers.get("X-GOEUC-Tunnel") == "1" and not _tunnel_allows(entry.get("user")):
                    entry = None
            status["signed_in"] = entry is not None
            if entry and entry.get("method") == "google":  # your own address, for forms that need one (the OBUX email)
                status["email"] = entry.get("user", "")
            self._send_json(200, status)
            return
        route = _match_collector_route(self.path)
        if route and route[1] == "status":
            self._send_json(200, _collector_status(route[0]))
            return
        if urllib.parse.urlsplit(self.path).path == "/api/ports":
            self._send_json(200, _web_ports())
            return
        if urllib.parse.urlsplit(self.path).path == "/api/public-hostname":
            self._send_json(200, _public_hostname_status())
            return
        if urllib.parse.urlsplit(self.path).path == "/api/appliance-release":
            self._send_json(*_json_cmd([RELEASE_CMD, "status"], timeout=60))
            return
        if urllib.parse.urlsplit(self.path).path == "/api/update-schedule":
            self._send_json(*_json_cmd([SCHEDULE_CMD, "status"]))
            return
        if urllib.parse.urlsplit(self.path).path == "/api/security-scan":
            self._send_json(*_json_cmd([SECURITY_SCAN_CMD, "status"]))
            return
        if urllib.parse.urlsplit(self.path).path == "/api/containers":
            self._send_json(*_json_cmd([CONTAINERS_CMD, "status"]))
            return
        if urllib.parse.urlsplit(self.path).path == "/api/backups":
            self._send_json(*_json_cmd([BACKUP_CMD, "list"]))
            return
        if urllib.parse.urlsplit(self.path).path == "/api/backups/download":
            self._backup_download()
            return
        if urllib.parse.urlsplit(self.path).path == "/api/local-subnets":
            self._send_json(200, _local_subnets_status())
            return
        if urllib.parse.urlsplit(self.path).path == "/api/network":
            self._send_json(200, _network_status())
            return
        if urllib.parse.urlsplit(self.path).path == "/api/tunnel":
            self._send_json(*_tunnel_status())
            return
        if urllib.parse.urlsplit(self.path).path == "/api/tunnel/callback":
            self._tunnel_callback()
            return
        bm_path = urllib.parse.urlsplit(self.path).path
        if bm_path.startswith("/api/benchmarkle/") and bm_path[len("/api/benchmarkle/"):] in BENCHMARKLE_GET:
            self._send_json(*_benchmarkle(BENCHMARKLE_GET[bm_path[len("/api/benchmarkle/"):]]))
            return
        if bm_path == "/api/iso/status":
            self._send_json(*_iso("status"))
            return
        if urllib.parse.urlsplit(self.path).path == "/api/proxmox-metric-server":
            self._send_json(200, _proxmox_metric_server(self.headers.get("Host", "")))
            return
        if urllib.parse.urlsplit(self.path).path.startswith("/api/"):
            self.send_error(404, "Unknown API endpoint")
            return
        super().do_GET()

    def _handle_set_hostname(self, raw_body):
        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception:
            self._send_json(400, {"ok": False, "message": "Invalid JSON payload."})
            return
        value = str(payload.get("hostname", "")).strip().lower()
        if value:
            name, _, port = value.partition(":")
            if not _is_valid_domain(name) or (port and not (port.isdigit() and 1 <= int(port) <= 65535)):
                self._send_json(400, {"ok": False, "message": "Enter a host name such as goeuc.example.com, "
                                                              "optionally with a port (goeuc.example.com:443)."})
                return
        result = subprocess.run([SET_HOSTNAME_CMD, value or "--clear"], capture_output=True, text=True, timeout=300)
        status = _public_hostname_status()
        if result.returncode != 0:
            self._send_json(500, {"ok": False, "message": "Could not set the public host name.",
                                  "output": (result.stdout + result.stderr)[-2000:], **status})
            return
        message = (f"Clients are now given {status['base_url']}/." if value
                   else f"Public host name cleared: clients are given {status['base_url']}/.")
        self._send_json(200, {"ok": True, "message": message, "output": result.stdout[-2000:], **status})

    def _handle_set_ports(self, raw_body):
        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception:
            self._send_json(400, {"ok": False, "message": "Invalid JSON payload."})
            return
        profile = str(payload.get("profile", ""))
        if profile not in PORT_PROFILES:
            self._send_json(400, {"ok": False, "message": "Unknown port profile; use 'standard' or 'alternative'."})
            return
        http_port, https_port = PORT_PROFILES[profile]
        if _web_ports()["profile"] == profile:
            self._send_json(200, {"ok": True, "message": f"Already using {profile} ports ({http_port}/{https_port}).",
                                  "http": http_port, "https": https_port, "changed": False})
            return
        # The change restarts nginx, which carries this very request: run it a few seconds
        # later as its own systemd unit, so this response reaches the browser first.
        unit = f"goeuc-set-ports-{int(time.time())}"
        result = subprocess.run(["systemd-run", "--unit", unit, "--collect", "--on-active=3",
                                 SET_PORTS_CMD, profile], capture_output=True, text=True)
        if result.returncode != 0:
            self._send_json(500, {"ok": False, "message": f"Could not schedule the change: {result.stderr.strip()[:200]}"})
            return
        self._send_json(200, {"ok": True, "changed": True, "http": http_port, "https": https_port,
                              "message": f"Switching to {profile} ports: HTTP {http_port}, HTTPS {https_port}. "
                                         "The web server restarts in a few seconds."})

    def _handle_configure_collector(self, collector_type, raw_body):
        spec = COLLECTORS[collector_type]
        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception:
            self._send_json(400, {"ok": False, "message": "Invalid JSON payload."})
            return

        label = spec["label"]
        current = _load_collector_settings(collector_type)
        address = spec["normalize"](str(payload.get("address", "")))
        username = str(payload.get("username", "")).strip()
        password = str(payload.get("password", ""))
        verify_tls = bool(payload.get("verify_tls", False))

        if not address:
            self._send_json(400, {"ok": False, "message": spec["address_error"]})
            return
        if not _is_safe_text(username, 256):
            self._send_json(400, {"ok": False, "message": f"A {label} username is required (no control characters)."})
            return
        if spec.get("username_pattern") and not spec["username_pattern"].fullmatch(username):
            self._send_json(400, {"ok": False, "message": spec["username_error"]})
            return
        if not password:
            # Blank password keeps the saved one, so settings can be changed without retyping it.
            password = current.get("COLLECTOR_PASSWORD", "")
            if not password:
                self._send_json(400, {"ok": False, "message": f"A {label} password is required."})
                return
        if not _is_safe_text(password, 256):
            self._send_json(400, {"ok": False, "message": f"The {label} password contains unsupported control characters."})
            return
        if spec.get("password_pattern") and not spec["password_pattern"].fullmatch(password):
            self._send_json(400, {"ok": False, "message": spec["password_error"]})
            return

        _save_collector_settings(collector_type, {
            "COLLECTOR_URL": address,
            "COLLECTOR_USERNAME": username,
            "COLLECTOR_PASSWORD": password,
            "COLLECTOR_INSECURE_SKIP_VERIFY": "false" if verify_tls else "true",
            "COLLECTOR_ENABLED": "true",
        })
        self._run_json_command(
            [COLLECTOR_CMD, collector_type, "apply"],
            600,
            f"{label} collector started.",
            f"{label} collector settings saved, but the collector failed to start or reported errors.",
            {"address": address},
        )

    def _same_origin(self):
        """A POST must come from a page of this appliance. Browsers send Origin on every POST; a page on another site
        (another member's *.go-euc.com tunnel counts as the same *site*, so SameSite cookies don't stop it) sends its
        own. Without Origin (curl, scripts with basic auth) Sec-Fetch-Site, when there, must not be another site's.
        Host comes from nginx ($host: the name without the port)."""
        host = (self.headers.get("Host") or "").strip().lower().strip("[]")
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            if origin == "null":
                return False
            try:
                origin_host = (urllib.parse.urlsplit(origin).hostname or "").lower()
            except ValueError:
                return False
            return bool(host) and origin_host == host
        return (self.headers.get("Sec-Fetch-Site") or "").lower() in ("", "same-origin", "none")

    def do_POST(self):
        if urllib.parse.urlsplit(self.path).path == "/mcp":  # a client such as Claude Code: no page, no Origin
            self._mcp("POST")
            return
        if not self._same_origin():
            self._send_json(403, {"ok": False, "message": "Refused: this request didn't come from the appliance's own page."})
            return
        content_length = int(self.headers.get("Content-Length", "0"))
        if urllib.parse.urlsplit(self.path).path == "/api/iso/upload":
            if content_length <= 0 or content_length > ISO_CHUNK_MAX:
                self.send_error(413, "Chunk too large")
                return
            self._send_json(*_iso_upload_chunk(urllib.parse.urlsplit(self.path).query, self.rfile.read(content_length)))
            return
        if urllib.parse.urlsplit(self.path).path == "/api/backups/upload":
            if content_length <= 0 or content_length > BACKUP_CHUNK_MAX:
                self.send_error(413, "Chunk too large")
                return
            self._send_json(*_backup_upload_chunk(urllib.parse.urlsplit(self.path).query, self.rfile.read(content_length)))
            return
        if urllib.parse.urlsplit(self.path).path in ("/api/session/login", "/api/session/logout", "/api/session/google/start"):
            if content_length > 8192:
                self.send_error(413, "Request too large")
                return
            raw = self.rfile.read(content_length) if content_length > 0 else b""
            if self.path == "/api/session/login":
                self._session_login(raw)
            elif self.path == "/api/session/google/start":
                self._session_google_start(raw)
            else:
                self._session_logout()
            return
        raw_body = self.rfile.read(content_length) if content_length > 0 else b""

        if self.path == "/api/appliance-release/check":
            self._send_json(*_json_cmd([RELEASE_CMD, "check"], timeout=60))
            return
        if self.path == "/api/appliance-release/install":
            self._send_json(*_json_cmd([RELEASE_CMD, "install"], timeout=60))
            return
        if self.path == "/api/update-schedule":
            self._send_json(*_json_cmd([SCHEDULE_CMD, "set"], raw_body))
            return
        if self.path == "/api/security-scan/start":
            self._send_json(*_json_cmd([SECURITY_SCAN_CMD, "start"]))
            return
        if self.path == "/api/security-scan":
            self._send_json(*_json_cmd([SECURITY_SCAN_CMD, "set"], raw_body))
            return
        if self.path == "/api/containers/check":
            self._send_json(*_json_cmd([CONTAINERS_CMD, "check"], timeout=180))
            return
        if self.path == "/api/containers/update":
            self._send_json(*_json_cmd([CONTAINERS_CMD, "start"]))
            return
        if self.path in ("/api/backups/create", "/api/backups/restore", "/api/backups/delete"):
            try:
                req = json.loads(raw_body.decode("utf-8") or "{}")
            except ValueError:
                req = {}
            if not isinstance(req, dict):
                req = {}
            item = str(req.get("id", ""))
            if self.path == "/api/backups/create":
                args = ["start", "export" if req.get("kind") == "export" else "create"]
            elif self.path == "/api/backups/restore":
                args = (["start", "restore", item] + (["--with-grafana"] if req.get("with_grafana") else [])
                        + (["--data-only"] if req.get("data_only") else []))
            else:
                args = ["delete", item]
            self._send_json(*_json_cmd([BACKUP_CMD, *args]))
            return
        if self.path == "/api/backups/upload/start":
            self._send_json(*_json_cmd([BACKUP_CMD, "upload-start"], raw_body))
            return
        if self.path == "/api/backups/upload/finish":
            self._send_json(*_json_cmd([BACKUP_CMD, "upload-finish"], timeout=1800))
            return
        if self.path == "/api/local-subnets":
            self._send_json(*_set_local_subnets(raw_body))
            return
        if self.path == "/api/network":
            self._send_json(*_set_network(raw_body))
            return
        if self.path == "/api/network/confirm":
            self._send_json(*_confirm_network())
            return
        if self.path == "/api/tunnel/start":
            self._tunnel_start(raw_body)
            return
        if self.path == "/api/tunnel/access":
            self._send_json(*_save_tunnel_access(raw_body))
            return
        if self.path == "/api/tunnel/remove":
            _tunnel_last.clear()
            self._send_json(*_tunnel("remove", timeout=420))
            return
        if self.path.startswith("/api/iso/") and self.path[len("/api/iso/"):] in ISO_POST:
            self._send_json(*_iso(self.path[len("/api/iso/"):], raw_body))
            return

        if self.path == "/api/ports":
            self._handle_set_ports(raw_body)
            return
        if self.path == "/api/public-hostname":
            self._handle_set_hostname(raw_body)
            return
        if self.path.startswith("/api/benchmarkle/") and self.path[len("/api/benchmarkle/"):] in BENCHMARKLE_POST:
            self._send_json(*_benchmarkle(BENCHMARKLE_POST[self.path[len("/api/benchmarkle/"):]], raw_body))
            return
        if self.path == "/api/claude-token":
            # A Claude Team seat of GO-EUC: saved by a member signed in with their GO-EUC Google account.
            try:
                data = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                token = str(data.get("token", "")).strip()
            except (ValueError, AttributeError, UnicodeDecodeError):
                self._send_json(400, {"ok": False, "message": "Invalid JSON payload."})
                return
            if not token:
                self._send_json(*_benchmarkle("clear-claude-token"))
                return
            entry = self._session_user()
            if not entry or entry.get("method") != "google":
                self._send_json(403, {"ok": False, "message": "A Claude token is a GO-EUC Team seat: sign out and sign in "
                                                              "with Continue with Google (your GO-EUC account) to save one."})
                return
            payload = json.dumps({"token": token, "member": entry.get("user", "")}).encode()
            self._send_json(*_benchmarkle("set-claude-token", payload))
            return
        if self.path == "/api/mcp-tokens":
            try:
                data = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except (ValueError, UnicodeDecodeError):
                data = {}
            entry = self._session_user() or {}
            payload = json.dumps({"name": str((data or {}).get("name", "")), "by": entry.get("user", "")}).encode()
            self._send_json(*_json_cmd([MCP_CMD, "token-create"], payload))
            return
        if self.path == "/api/mcp-tokens/revoke":
            self._send_json(*_json_cmd([MCP_CMD, "token-revoke"], raw_body))
            return

        route = _match_collector_route(self.path)
        if route and route[1] == "configure":
            self._handle_configure_collector(route[0], raw_body)
            return
        if route and route[1] == "disable":
            label = COLLECTORS[route[0]]["label"]
            self._run_json_command(
                [COLLECTOR_CMD, route[0], "disable"],
                120,
                f"{label} collector stopped.",
                f"Failed to stop the {label} collector.",
            )
            return

        query = ""
        if "?" in self.path:
            self.path, query = self.path.split("?", 1)
        if self.path in ("/api/refresh-telegraf", "/api/full-update") and "stream=1" in query.split("&"):
            if self.path == "/api/refresh-telegraf":
                self._stream_command(REFRESH_CMD, 300, _telegraf_listing)
            else:
                self._stream_command(FULL_UPDATE_CMD, 7200, _telegraf_listing)
            return

        if self.path not in (
            "/api/refresh-telegraf",
            "/api/full-update",
            "/api/renew-letsencrypt",
            "/api/configure-letsencrypt",
        ):
            self.send_error(404, "Unknown API endpoint")
            return

        if self.path == "/api/configure-letsencrypt":
            try:
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            except Exception:
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "ok": False,
                            "message": "Invalid JSON payload.",
                        },
                        indent=2,
                    ).encode("utf-8")
                )
                return

            domain = str(payload.get("domain", "")).strip().lower()
            email = str(payload.get("email", "")).strip()
            if not _is_valid_domain(domain):
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "ok": False,
                            "message": "Invalid domain. Use a public FQDN such as appliance.example.com.",
                        },
                        indent=2,
                    ).encode("utf-8")
                )
                return
            if not _is_valid_email(email):
                self.send_response(400)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {
                            "ok": False,
                            "message": "Invalid email address format.",
                        },
                        indent=2,
                    ).encode("utf-8")
                )
                return

            try:
                _persist_letsencrypt_config(domain, email)
                result = subprocess.run(
                    LE_RENEW_CMD,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=600,
                )
                output = (result.stdout or "") + (result.stderr or "")
                response_payload = {
                    "ok": result.returncode == 0,
                    "message": (
                        "Let's Encrypt details saved and certificate applied."
                        if result.returncode == 0
                        else "Let's Encrypt details saved, but certificate request/apply failed."
                    ),
                    "domain": domain,
                    "email": email,
                    "output": output,
                }
                status = 200 if result.returncode == 0 else 500
            except subprocess.TimeoutExpired:
                response_payload = {
                    "ok": False,
                    "message": "Let's Encrypt request timed out after 600 seconds.",
                    "domain": domain,
                    "email": email,
                }
                status = 504
            except Exception as exc:
                response_payload = {
                    "ok": False,
                    "message": f"Failed to save/apply Let's Encrypt config: {exc}",
                }
                status = 500

            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps(response_payload, indent=2).encode("utf-8", "replace"))
            return

        try:
            if self.path == "/api/refresh-telegraf":
                cmd = REFRESH_CMD
                timeout = 300
            elif self.path == "/api/full-update":
                cmd = FULL_UPDATE_CMD
                timeout = 7200
            else:
                cmd = LE_RENEW_CMD
                timeout = 600

            result = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            body = ""
            if self.path == "/api/renew-letsencrypt":
                output = (result.stdout or "") + (result.stderr or "")
                payload = {
                    "ok": result.returncode == 0,
                    "message": "Let's Encrypt certificate renewal completed." if result.returncode == 0 else "Let's Encrypt renewal failed.",
                    "output": output,
                }
                body = json.dumps(payload, indent=2)
                status = 200 if result.returncode == 0 else 500
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(body.encode("utf-8", "replace"))
                return

            body = (result.stdout or "") + (result.stderr or "") + _telegraf_listing()

            status = 200 if result.returncode == 0 else 500
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode("utf-8", "replace"))
        except subprocess.TimeoutExpired:
            self.send_response(504)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(f"Request timed out after {timeout} seconds.\n".encode("utf-8"))


class ReuseTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    # Threaded so a long-running full update does not block other requests.
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128


class UnixHandler(GoEucHandler):
    # Unix-socket peers have no (host, port) address; the client IP comes from nginx instead.
    def address_string(self):
        return self.headers.get("X-Real-IP", "nginx") if hasattr(self, "headers") else "nginx"


class ThreadingUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    # nginx checks the session for every file a page loads, all at once (InfluxDB's interface loads
    # ~15 scripts after sign-in). socketserver's default backlog of 5 refused the rest, so nginx
    # answered 500 and InfluxDB showed "An InfluxDB error has occurred".
    request_queue_size = 128

    def get_request(self):
        request, _ = super().get_request()
        return request, ("unix", 0)


def main():
    import threading

    # Replace a stale socket from a previous run, keeping the directory (and so the
    # nginx container's bind mount of it) in place.
    os.makedirs(os.path.dirname(SOCKET_PATH), exist_ok=True)
    os.chmod(os.path.dirname(SOCKET_PATH), 0o755)
    if os.path.exists(SOCKET_PATH):
        os.unlink(SOCKET_PATH)
    unix_server = ThreadingUnixServer(SOCKET_PATH, UnixHandler)
    os.chown(SOCKET_PATH, 0, NGINX_GID)
    os.chmod(SOCKET_PATH, 0o660)
    threading.Thread(target=unix_server.serve_forever, daemon=True).start()

    # Local access on the appliance itself (e.g. curl http://127.0.0.1:18080/config.txt).
    with ReuseTCPServer((BIND_HOST, PORT), GoEucHandler) as httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
