#!/usr/bin/env python3
"""GO-EUC appliance: a GO-EUC tunnel (Cloudflare Tunnel), so the appliance is reachable at <first name>.go-euc.com
without a public IP, port forwarding or certificate of its own.

    go-euc-tunnel.py status    JSON: on, its address, who set it up, whether cloudflared is running and connected
    go-euc-tunnel.py claim     stdin JSON {note, secret}: asks GO-EUC's relay for the tunnel the note is for (a GO-EUC
                               member's Google sign-in, checked by go-euc-webfiles.py), saves it and starts it
    go-euc-tunnel.py remove    deletes the tunnel at the relay, stops cloudflared and forgets it
    go-euc-tunnel.py apply     starts cloudflared again when a tunnel is set up (releases: a new cloudflared image)

GO-EUC's sign-in relay (cloudflare/auth-relay) creates the tunnel in GO-EUC's Cloudflare account and returns its
connector token; the appliance runs cloudflared (container goeuc-cloudflared on the stack network) with it. Cloudflare
sends the tunnel's traffic to nginx's tunnel-only port 8443 (go-euc-sso.py renders it): every request there counts as
from outside, so only a session started with Continue with Google gets in (the password works on the local network
only), /config.txt is refused, and machines keep their own access (InfluxDB tokens, /telegraf/ basic auth).
The tunnel's address becomes the appliance's public host name (go-euc-set-hostname, Setup > 1), so the Telegraf
configs and Grafana's links use it; Remove puts the previous one back (when it is still the tunnel's).
Settings: /etc/go-euc/tunnel.env (address, member) and /etc/go-euc/tunnel-token.env (the token), both root-only.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

RELAY = "https://auth.go-euc.com"
CONTAINER = "goeuc-cloudflared"
IMAGE = "cloudflare/cloudflared:2026.12.1"
NETWORK = "monitoring_net"
SETTINGS = "/etc/go-euc/tunnel.env"
TOKEN_FILE = "/etc/go-euc/tunnel-token.env"  # cloudflared's --env-file: TUNNEL_TOKEN only
SSO_CMD = "/usr/local/bin/go-euc-sso.py"     # renders nginx's tunnel port, checks and reloads nginx
SET_HOSTNAME_CMD = "/usr/local/bin/go-euc-set-hostname.sh"  # the public host name: Telegraf configs, Grafana
CONFIG_FILE = "/etc/go-euc/config.env"
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.go-euc\.com$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9+/=]{40,2048}$")


def out(status, **data):
    print(json.dumps({"ok": status, **data}))
    sys.exit(0 if status else 1)


def run(*args, timeout=120):
    return subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)


def read_env(path):
    values = {}
    try:
        for line in open(path, encoding="utf-8"):
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                values[key] = value
    except OSError:
        pass
    return values


def write_private(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def relay(path, payload):
    """POST JSON to the relay; (http status, json)."""
    req = urllib.request.Request(RELAY + path, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "go-euc-appliance"})
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return res.status, json.loads(res.read().decode() or "{}")
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read().decode() or "{}")
        except ValueError:
            return err.code, {"message": f"The relay answered {err.code}."}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as err:
        return 0, {"message": f"Can't reach {RELAY}: {getattr(err, 'reason', err)}."}


def container_state():
    """(running, connections): connections registered with Cloudflare since cloudflared last started."""
    r = run("docker", "inspect", "-f", "{{.State.Running}} {{.State.StartedAt}}", CONTAINER, timeout=30)
    if r.returncode != 0:
        return False, 0
    running, _, started = r.stdout.strip().partition(" ")
    if running != "true":
        return False, 0
    logs = run("docker", "logs", "--since", started, CONTAINER, timeout=30)
    text = logs.stdout + logs.stderr
    up = set(re.findall(r"Registered tunnel connection connIndex=(\d+)", text))
    down = set(re.findall(r"Unregistered tunnel connection connIndex=(\d+)", text))
    return True, len(up - down)


def public_hostname():
    """APPLIANCE_PUBLIC_HOSTNAME from config.env (go-euc-set-hostname writes it shell-quoted)."""
    return read_env(CONFIG_FILE).get("APPLIANCE_PUBLIC_HOSTNAME", "").strip().strip("'\"")


def set_public_hostname(value):
    """go-euc-set-hostname: also re-publishes the Telegraf configs and Grafana's URL. Returns an error, or ""."""
    r = run(SET_HOSTNAME_CMD, value or "--clear", timeout=300)
    return "" if r.returncode == 0 else (r.stderr or r.stdout).strip()[-200:] or "go-euc-set-hostname failed."


def nginx_apply():
    r = run(SSO_CMD, "apply", timeout=360)
    if r.returncode != 0:
        try:
            message = json.loads(r.stdout or "{}").get("message", "")
        except ValueError:
            message = ""
        raise RuntimeError(message or "nginx didn't take the tunnel port.")


def start_container():
    run("docker", "pull", IMAGE, timeout=600)  # a local copy is used when the pull fails
    run("docker", "rm", "-f", CONTAINER, timeout=60)
    r = run("docker", "run", "-d", "--name", CONTAINER, "--restart", "unless-stopped", "--network", NETWORK,
            "--label", "go-euc.tunnel=1", "--env-file", TOKEN_FILE, IMAGE, "tunnel", "--no-autoupdate", "run",
            timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"cloudflared didn't start: {(r.stderr or r.stdout).strip()[-300:]}")


def status():
    s = read_env(SETTINGS)
    configured = bool(s.get("TUNNEL_HOSTNAME")) and os.path.exists(TOKEN_FILE)
    running, connections = container_state() if configured else (False, 0)
    out(True, on=configured, hostname=s.get("TUNNEL_HOSTNAME", ""), url=f"https://{s['TUNNEL_HOSTNAME']}/" if configured else "",
        email=s.get("TUNNEL_EMAIL", ""), since=s.get("TUNNEL_SINCE", ""), running=running, connections=connections,
        image=IMAGE)


def claim():
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict) or not data.get("note") or not data.get("secret"):
        out(False, message="Nothing to claim.")
    # The tunnel this appliance runs now: the relay only moves a connected tunnel for whoever holds its token.
    current_token = read_env(TOKEN_FILE).get("TUNNEL_TOKEN", "")
    code, res = relay("/tunnel", {"note": data["note"], "secret": data["secret"], "current": current_token})
    host, token = str(res.get("hostname", "")), str(res.get("token", ""))
    if code != 200 or not res.get("ok"):
        out(False, message=res.get("message") or f"The relay answered {code}.")
    if not HOST_RE.match(host) or not TOKEN_RE.match(token):
        out(False, message="The relay's answer wasn't a tunnel.")
    email = str(res.get("email") or data.get("email") or "")
    # The public host name before the tunnel, put back by Remove (a tunnel set up again keeps the first one's).
    old = read_env(SETTINGS)
    current = public_hostname()
    previous = old.get("TUNNEL_PREV_PUBLIC_HOSTNAME", "") if old.get("TUNNEL_HOSTNAME") and \
        current == f"{old['TUNNEL_HOSTNAME']}:443" else current
    write_private(TOKEN_FILE, f"TUNNEL_TOKEN={token}\n")
    write_private(SETTINGS, "# GO-EUC tunnel (go-euc-tunnel.py): the address, the GO-EUC member who set it up, and the public\n"
                            "# host name before it (Remove puts that back).\n"
                            f"TUNNEL_HOSTNAME={host}\nTUNNEL_EMAIL={email}\n"
                            f"TUNNEL_SINCE={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
                            f"TUNNEL_PREV_PUBLIC_HOSTNAME={previous}\n")
    try:
        nginx_apply()
        start_container()
    except (RuntimeError, OSError, subprocess.SubprocessError) as err:
        out(False, hostname=host, message=f"The tunnel {host} exists, but: {err} Try Start again on the card.")
    # Port 443 explicitly: the tunnel's address has no port, whatever the appliance's own web ports are.
    error = set_public_hostname(f"{host}:443")
    note = (f" It is the public host name now: the Telegraf configs use https://{host}/." if not error else
            f" Setting it as the public host name didn't work ({error}): set it under Setup > 1.")
    out(True, hostname=host, url=f"https://{host}/", replaced=bool(res.get("replaced")),
        message=f"https://{host}/ is on its way: Cloudflare connects within a minute.{note}")


def remove():
    token = read_env(TOKEN_FILE).get("TUNNEL_TOKEN", "")
    settings = read_env(SETTINGS)
    host = settings.get("TUNNEL_HOSTNAME", "")
    note = ""
    if token:
        code, res = relay("/tunnel/remove", {"token": token})
        if code != 200 or not res.get("ok"):
            note = (f" GO-EUC's relay couldn't delete it ({res.get('message') or code}), so {host or 'the address'} stays "
                    "reserved for you; the next tunnel you set up replaces it.")
    run("docker", "rm", "-f", CONTAINER, timeout=60)
    for path in (TOKEN_FILE, SETTINGS):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    # The public host name goes back to what it was, unless someone changed it since.
    if host and public_hostname() == f"{host}:443":
        previous = settings.get("TUNNEL_PREV_PUBLIC_HOSTNAME", "")
        error = set_public_hostname(previous)
        note += (f" Set the public host name yourself (Setup > 1): {error}" if error else
                 f" The public host name is {previous} again." if previous else " The public host name is cleared.")
    try:
        nginx_apply()
    except (RuntimeError, OSError, subprocess.SubprocessError) as err:
        out(False, message=f"The tunnel is off, but nginx: {err}")
    out(True, message="The tunnel is off." + note)


def apply():
    settings = read_env(SETTINGS)
    if not (settings.get("TUNNEL_HOSTNAME") and os.path.exists(TOKEN_FILE)):
        out(True, message="No tunnel set up.")
    if "TUNNEL_PREV_PUBLIC_HOSTNAME" not in settings:  # set up before the tunnel set the public host name
        host = settings["TUNNEL_HOSTNAME"]
        with open(SETTINGS, "a", encoding="utf-8") as fh:
            fh.write(f"TUNNEL_PREV_PUBLIC_HOSTNAME={public_hostname()}\n")
        set_public_hostname(f"{host}:443")
    r = run("docker", "inspect", "-f", "{{.Config.Image}}", CONTAINER, timeout=30)
    if r.returncode == 0 and r.stdout.strip() == IMAGE:
        run("docker", "start", CONTAINER, timeout=60)
        out(True, message="The tunnel is running.")
    try:
        start_container()
    except (RuntimeError, OSError, subprocess.SubprocessError) as err:
        out(False, message=str(err))
    out(True, message=f"The tunnel runs on {IMAGE}.")


if __name__ == "__main__":
    if os.geteuid() != 0:
        out(False, message="Run as root.")
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    actions = {"status": status, "claim": claim, "remove": remove, "apply": apply}
    if command not in actions:
        print(__doc__)
        sys.exit(2)
    actions[command]()
