#!/usr/bin/env python3

import fcntl
import http.server
import ipaddress
import json
import os
import pathlib
import re
import shlex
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
                   "builder-context": "builder-context", "research-prs": "research-prs"}
BENCHMARKLE_POST = {"github-token": "set-github-token", "github-token/clear": "clear-github-token",
                    "environment": "setup-environment", "azure-login": "azure-login", "azure-cancel": "azure-cancel",
                    "azure-setup": "azure-setup", "aws-login": "aws-login", "aws-login-code": "aws-login-code",
                    "aws-cancel": "aws-cancel", "aws-setup": "aws-setup", "gcp-login": "gcp-login",
                    "gcp-login-code": "gcp-login-code", "gcp-cancel": "gcp-cancel", "gcp-setup": "gcp-setup",
                    "cloud-signout": "cloud-signout", "run": "run-research", "run-progress": "run-progress",
                    "research-file": "research-file", "cloud-check": "cloud-check", "azure-check": "cloud-check",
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


SSO_CMD = "/usr/local/bin/go-euc-sso.py"
SSO_POST = ("save", "enable", "disable", "forget")


def _sso(command, payload=b""):
    """Runs go-euc-sso.py (Google sign-in for external requests). Returns (http status, json)."""
    try:
        result = subprocess.run([SSO_CMD, command], input=payload, capture_output=True, timeout=360)
        body = json.loads(result.stdout.decode("utf-8", "replace") or "{}")
    except subprocess.TimeoutExpired:
        return 504, {"ok": False, "message": "The step took too long."}
    except (OSError, ValueError) as err:
        return 500, {"ok": False, "message": f"Google sign-in backend unavailable: {err}"}
    return (200 if body.get("ok") else 400), body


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

    def do_GET(self):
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
        if urllib.parse.urlsplit(self.path).path == "/api/sso/status":
            self._send_json(*_sso("status"))
            return
        if urllib.parse.urlsplit(self.path).path == "/api/appliance-release":
            self._send_json(*_json_cmd([RELEASE_CMD, "status"], timeout=60))
            return
        if urllib.parse.urlsplit(self.path).path == "/api/update-schedule":
            self._send_json(*_json_cmd([SCHEDULE_CMD, "status"]))
            return
        if urllib.parse.urlsplit(self.path).path == "/api/local-subnets":
            self._send_json(200, _local_subnets_status())
            return
        if urllib.parse.urlsplit(self.path).path == "/api/network":
            self._send_json(200, _network_status())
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

    def do_POST(self):
        content_length = int(self.headers.get("Content-Length", "0"))
        if urllib.parse.urlsplit(self.path).path == "/api/iso/upload":
            if content_length <= 0 or content_length > ISO_CHUNK_MAX:
                self.send_error(413, "Chunk too large")
                return
            self._send_json(*_iso_upload_chunk(urllib.parse.urlsplit(self.path).query, self.rfile.read(content_length)))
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
        if self.path == "/api/local-subnets":
            self._send_json(*_set_local_subnets(raw_body))
            return
        if self.path == "/api/network":
            self._send_json(*_set_network(raw_body))
            return
        if self.path == "/api/network/confirm":
            self._send_json(*_confirm_network())
            return
        if self.path.startswith("/api/sso/") and self.path[len("/api/sso/"):] in SSO_POST:
            self._send_json(*_sso(self.path[len("/api/sso/"):], raw_body))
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
        if self.path == "/api/anthropic-key":
            try:
                key = (json.loads(raw_body.decode("utf-8")) if raw_body else {}).get("key", "")
            except (ValueError, AttributeError):
                self._send_json(400, {"ok": False, "message": "Invalid JSON payload."})
                return
            command = "set-anthropic-key" if str(key).strip() else "clear-anthropic-key"
            self._send_json(*_benchmarkle(command, raw_body))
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


class UnixHandler(GoEucHandler):
    # Unix-socket peers have no (host, port) address; the client IP comes from nginx instead.
    def address_string(self):
        return self.headers.get("X-Real-IP", "nginx") if hasattr(self, "headers") else "nginx"


class ThreadingUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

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
