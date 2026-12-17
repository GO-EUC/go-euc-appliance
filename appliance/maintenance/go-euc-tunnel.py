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
With Cloudflare Access in front (the relay creates it with the tunnel), GO-EUC members sign in at Cloudflare and
go-euc-webfiles.py accepts Access's signed token (its team and the application's AUD are saved here) instead.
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
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.go-euc\.com$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9+/=]{40,2048}$")
TEAM_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}\.cloudflareaccess\.com$")
AUD_RE = re.compile(r"^[A-Za-z0-9]{32,128}$")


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
        access=s.get("TUNNEL_ACCESS_TEAM", "") if configured else "", image=IMAGE)


def claim():
    try:
        data = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict) or not data.get("note") or not data.get("secret"):
        out(False, message="Nothing to claim.")
    code, res = relay("/tunnel", {"note": data["note"], "secret": data["secret"]})
    host, token = str(res.get("hostname", "")), str(res.get("token", ""))
    if code != 200 or not res.get("ok"):
        out(False, message=res.get("message") or f"The relay answered {code}.")
    if not HOST_RE.match(host) or not TOKEN_RE.match(token):
        out(False, message="The relay's answer wasn't a tunnel.")
    email = str(res.get("email") or data.get("email") or "")
    access = res.get("access") if isinstance(res.get("access"), dict) else {}
    team, aud = str(access.get("team", "")), str(access.get("aud", ""))
    if access and not (TEAM_RE.match(team) and AUD_RE.match(aud)):
        out(False, message="The relay's Cloudflare Access details weren't valid.")
    write_private(TOKEN_FILE, f"TUNNEL_TOKEN={token}\n")
    write_private(SETTINGS, "# GO-EUC tunnel (go-euc-tunnel.py): the address, the GO-EUC member who set it up, and Cloudflare\n"
                            "# Access in front of it (team, application AUD; empty: none).\n"
                            f"TUNNEL_HOSTNAME={host}\nTUNNEL_EMAIL={email}\n"
                            f"TUNNEL_SINCE={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n"
                            f"TUNNEL_ACCESS_TEAM={team if access else ''}\nTUNNEL_ACCESS_AUD={aud if access else ''}\n")
    try:
        nginx_apply()
        start_container()
    except (RuntimeError, OSError, subprocess.SubprocessError) as err:
        out(False, hostname=host, message=f"The tunnel {host} exists, but: {err} Try Start again on the card.")
    out(True, hostname=host, url=f"https://{host}/", replaced=bool(res.get("replaced")),
        message=f"https://{host}/ is on its way: Cloudflare connects within a minute.")


def remove():
    token = read_env(TOKEN_FILE).get("TUNNEL_TOKEN", "")
    host = read_env(SETTINGS).get("TUNNEL_HOSTNAME", "")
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
    try:
        nginx_apply()
    except (RuntimeError, OSError, subprocess.SubprocessError) as err:
        out(False, message=f"The tunnel is off, but nginx: {err}")
    out(True, message="The tunnel is off." + note)


def apply():
    if not (read_env(SETTINGS).get("TUNNEL_HOSTNAME") and os.path.exists(TOKEN_FILE)):
        out(True, message="No tunnel set up.")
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
