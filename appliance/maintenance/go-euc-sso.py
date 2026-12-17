#!/usr/bin/env python3
"""GO-EUC appliance: Google sign-in (with Google's 2-step verification) for everything people open from outside.

    go-euc-sso.py status                      JSON: state, public address, client, allowed emails, last test sign-in
    go-euc-sso.py save     {client_id, client_secret, emails}   save the Google OAuth client and start testing
    go-euc-sso.py enable                      require Google for external requests (needs a test sign-in since save)
    go-euc-sso.py disable                     back to the appliance login everywhere (the settings are kept)
    go-euc-sso.py forget                      disable and delete the settings
    go-euc-sso.py render                      write the nginx include files for the saved state (first boot)
    go-euc-sso.py apply                       render, add the includes to an older nginx config, (re)start or stop the
                                              sign-in container, check and reload nginx (go-euc-local-access.sh)

Commands that take input read JSON on stdin and answer JSON on stdout.

What it protects (state "on"): a request is external when it came through a reverse proxy (X-Forwarded-For or
Forwarded header) or from an address outside the appliance's local subnets. External requests for the landing page,
/api/, /builder/, Grafana, Portainer and GO-EUC Web need a Google sign-in by one of the allowed email addresses
(oauth2-proxy, container goeuc-oauth2); the appliance login doesn't let them in. Local requests keep the appliance
login, so a Google problem can't lock you out. Not behind Google, because machines use them: the InfluxDB API
(/api/v2/, /influx/: tokens), /telegraf/ downloads (appliance login), Let's Encrypt and /config.txt (local only).

nginx: default.conf includes /etc/nginx/auth/sso-http.conf (http level: who is external) and sso-server.conf (the
gate, the sign-in redirect and /oauth2/). Both always exist; in state "off" they let everything through to the usual
logins. Settings: /etc/go-euc/sso.env (root-only); the container reads its secrets from /etc/go-euc/sso/oauth2.env.
"""
import base64
import ipaddress
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
from datetime import datetime, timezone

IMAGE = "quay.io/oauth2-proxy/oauth2-proxy:v7.15.6"
CONTAINER = "goeuc-oauth2"
NGINX = "goeuc-nginx"
SETTINGS = "/etc/go-euc/sso.env"
SSO_DIR = "/etc/go-euc/sso"
CONTAINER_ENV = os.path.join(SSO_DIR, "oauth2.env")
EMAILS_FILE = os.path.join(SSO_DIR, "emails")
AUTH_DIR = "/opt/influx-grafana/nginx/auth"  # /etc/nginx/auth in the nginx container
HTTP_CONF = os.path.join(AUTH_DIR, "sso-http.conf")
SERVER_CONF = os.path.join(AUTH_DIR, "sso-server.conf")
LOCAL_SUBNETS = os.path.join(AUTH_DIR, "local-subnets.conf")
NGINX_CONF = "/opt/influx-grafana/nginx/conf.d/default.conf"
# Grafana single sign-on: Grafana's auth proxy trusts the Google address nginx passes in X-WEBAUTH-USER, but only from
# nginx's own address on the stack network. Its settings come from this env file (compose: grafana env_file).
COMPOSE_FILE = "/opt/influx-grafana/stack/docker-compose.yml"
GRAFANA_ENV = "/opt/influx-grafana/stack/grafana/sso.env"
STACK_NETWORK = "monitoring_net"
GRAFANA_HEADERS = ("    auth_request_set $goeuc_user $upstream_http_x_auth_request_email;\n"
                   "    proxy_set_header X-WEBAUTH-USER $goeuc_user;\n"
                   "    proxy_set_header X-WEBAUTH-ROLE Admin;\n")  # used only with a user: allowed Google users are admins
PUBLIC_URL_CMD = "/usr/local/bin/go-euc-public-url.sh"
# The /login page: installed with the release under LOGIN_SOURCE, served from the web root (render copies it).
LOGIN_SOURCE = "/opt/go-euc-installer/web/login"
LOGIN_DIR = "/opt/influx-grafana/public/login"
REALM = "GO-EUC Appliance"
CLIENT_ID_RE = re.compile(r"^[0-9]+-[a-z0-9]+\.apps\.googleusercontent\.com$")
CLIENT_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{20,100}$")
EMAIL_RE = re.compile(r"^[^@\s,;]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
# The includes nginx's default.conf needs (first boot writes them; apply adds them to an older appliance's config)
HTTP_INCLUDE = "include /etc/nginx/auth/sso-http.conf;"
SERVER_INCLUDE = "include /etc/nginx/auth/sso-server.conf;"
GATE = "auth_request /goeuc-gate;\n{i}error_page 401 = @goeuc_signin;"


class Fail(Exception):
    pass


def read_env(path):
    out = {}
    try:
        for line in open(path, encoding="utf-8"):
            m = re.match(r"^(?:export\s+)?([A-Z0-9_]+)=(.*)$", line.strip())
            if m:
                value = m.group(2)
                try:
                    value = shlex.split(value)[0] if value else ""
                except (ValueError, IndexError):
                    pass
                out[m.group(1)] = value
    except OSError:
        pass
    return out


def write_file(path, text, mode):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def save_settings(values):
    write_file(SETTINGS, "".join(f"{k}={shlex.quote(str(v))}\n" for k, v in values.items()), 0o600)


def run(*args, timeout=120, check=False):
    r = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise Fail(f"{args[0]} {args[1] if len(args) > 1 else ''} failed: {(r.stderr or r.stdout).strip()[-300:]}")
    return r


def public_base():
    """The appliance's public address (go-euc-public-url.sh): (https://host[:port], host, problem or "")."""
    try:
        out = run(PUBLIC_URL_CMD, timeout=15).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    pub = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    base, host = pub.get("PUBLIC_BASE", "").rstrip("/"), pub.get("PUBLIC_HOST", "")
    problem = ""
    try:
        ipaddress.ip_address(host)
        problem = ("Google sign-in needs a DNS name for the appliance (Google doesn't accept an IP address): set one "
                   "under Maintenance > Public host name, or get a Let's Encrypt certificate.")
    except ValueError:
        if not host:
            problem = "The appliance has no public address yet: set one under Maintenance > Public host name."
    if base and not base.startswith("https://"):
        problem = problem or "The public address must use https."
    return base, host, problem


def local_networks():
    nets = []
    try:
        for line in open(LOCAL_SUBNETS, encoding="utf-8"):
            m = re.match(r"^\s*allow\s+([0-9a-fA-F.:/]+);", line)
            if m:
                nets.append(str(ipaddress.ip_network(m.group(1), strict=False)))
    except (OSError, ValueError):
        pass
    return nets


def settings():
    s = read_env(SETTINGS)
    s.setdefault("SSO_STATE", "off")
    return s


# ----------------------------------------------------------------------------- nginx

def ensure_login_page():
    """The /login page in the web root, from the installed release's files (an in-place update's installer only
    copies assets and builder). Returns True when the page is there."""
    source = os.path.join(LOGIN_SOURCE, "index.html")
    target = os.path.join(LOGIN_DIR, "index.html")
    try:
        new = open(source, encoding="utf-8").read()
    except OSError:
        return os.path.exists(target)
    try:
        old = open(target, encoding="utf-8").read()
    except OSError:
        old = None
    if new != old:
        os.makedirs(LOGIN_DIR, exist_ok=True)
        os.chmod(LOGIN_DIR, 0o755)
        write_file(target, new, 0o644)
    return True


def render():
    """The two include files for the saved state. They always exist: in "off" (and "testing") every request is
    local to nginx's eyes, so the appliance login applies everywhere.

    The appliance login is the /login page for the landing page, /api/ and the Research Builder: a session cookie,
    checked by go-euc-webfiles.py through /goeuc-session. With Google sign-in testing or on, the page also offers
    Continue with Google (/login/google, past the sign-in container), on the local network too. Grafana, Portainer
    and GO-EUC Web keep their own logins on the local network. Without the login page (an older release's files) it
    is HTTP basic auth, as before. default.conf doesn't change: its locations ask /goeuc-gate, and $goeuc_basic
    switches nginx's basic auth off once the page is there."""
    s = settings()
    state = s["SSO_STATE"]
    base, _host, _problem = public_base()
    login_page = ensure_login_page()
    lines = ["# Generated by go-euc-sso.py: which requests are external (they need a Google sign-in when it is on).",
             "map $uri $goeuc_api { ~^/api/ 1; default 0; }"]
    if state == "on":
        lines.append("geo $goeuc_local_net {\n  default 0;\n" + "".join(f"  {n} 1;\n" for n in local_networks()) + "}")
        lines.append('map "$goeuc_local_net:$http_x_forwarded_for$http_forwarded" $goeuc_external { "1:" 0; default 1; }')
    else:
        lines.append("map $uri $goeuc_external { default 0; }")
    if login_page:
        lines += ["map $uri $goeuc_basic { default off; }",
                  "# Locations whose app has its own login: open on the local network (as before the /login page).",
                  "map $request_uri $goeuc_login_needed { ~^/(grafana|portainer|goeucweb)(/|$) 0; default 1; }",
                  'map "$goeuc_external:$goeuc_login_needed" $goeuc_gate { "0:0" open; "0:1" session; default google; }',
                  'map "$goeuc_external:$goeuc_api" $goeuc_signin { "0:0" login; "0:1" api; "1:1" api; default google; }']
    else:
        lines.append(f'map $goeuc_external $goeuc_basic {{ 0 "{REALM}"; default off; }}')
    http_conf = "\n".join(lines) + "\n"

    oauth2 = ("    resolver 127.0.0.11 valid=30s ipv6=off;\n"
              f"    set $goeuc_oauth2 {CONTAINER}:4180;\n")
    headers = ("    proxy_set_header Host $host;\n"
               "    proxy_set_header X-Real-IP $remote_addr;\n"
               "    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
               "    proxy_set_header X-Forwarded-Proto https;\n"
               "    proxy_set_header X-Forwarded-Host $host;\n")
    oauth2_auth = (oauth2 + "    proxy_pass http://$goeuc_oauth2/oauth2/auth;\n    proxy_pass_request_body off;\n"
                   + '    proxy_set_header Content-Length "";\n    proxy_set_header X-Forwarded-Uri $request_uri;\n' + headers)
    challenge = f'add_header WWW-Authenticate \'Basic realm="{REALM}"\' always; return 401;'
    google_start = f"return 302 {base}/oauth2/start?rd=$uri;"
    server = ["# Generated by go-euc-sso.py (state: %s, appliance login: %s)." % (state, "page" if login_page else "basic")]
    if login_page:
        api = "http://unix:/run/go-euc/api.sock:/api/session"
        session_api = ("    proxy_set_header X-Real-IP $remote_addr;\n"
                       "    proxy_set_header X-GOEUC-External $goeuc_external;\n"
                       '    add_header Cache-Control "no-store" always;\n')
        gate = "location = /goeuc-gate {\n    internal;\n    if ($goeuc_gate = open) { return 204; }\n"
        if state == "on":
            gate += "    if ($goeuc_gate = session) { rewrite ^ /goeuc-session last; }\n" + oauth2_auth + "}"
        else:
            gate += "    rewrite ^ /goeuc-session last;\n}"
        server.append(gate)
        server.append("location = /goeuc-session {\n    internal;\n"
                      f"    proxy_pass {api}/check;\n    proxy_pass_request_body off;\n"
                      '    proxy_set_header Content-Length "";\n    proxy_set_header X-Real-IP $remote_addr;\n'
                      "    proxy_set_header X-Original-URI $request_uri;\n}")
        server.append("location @goeuc_signin {\n"
                      "    if ($goeuc_signin = login) { return 302 /login?next=$uri; }\n"
                      "    if ($goeuc_signin = api) { return 401; }\n"
                      + (f"    {google_start}\n}}" if state == "on" else "    return 401;\n}"))
        external_login = (f"    if ($goeuc_external = 1) {{ return 302 {base}/oauth2/start?rd=/; }}\n"
                          if state == "on" else "")
        server.append("location = /login {\n" + external_login + "    root /usr/share/nginx/html;\n"
                      "    try_files /login/index.html =404;\n" + '    add_header Cache-Control "no-store" always;\n}')
        server.append("location = /assets/goeuc-logo-white.png {\n    root /usr/share/nginx/html;\n}")
        server.append("location = /assets/favicon.ico {\n    root /usr/share/nginx/html;\n}")
        server.append("location = /api/session/status {\n" f"    proxy_pass {api}/status;\n" + session_api + "}")
        server.append("location = /api/session/login {\n    client_max_body_size 8k;\n"
                      f"    proxy_pass {api}/login;\n" + session_api + "}")
        server.append("location = /api/session/logout {\n    client_max_body_size 8k;\n"
                      f"    proxy_pass {api}/logout;\n" + session_api + "}")
        if state in ("testing", "on"):
            # Continue with Google on the sign-in page (local network too): past the sign-in container, nginx hands
            # the allowed Google address to go-euc-webfiles.py, which starts an appliance session.
            server.append("location = /goeuc-google {\n    internal;\n" + oauth2_auth + "}")
            server.append("location = /login/google {\n    auth_request /goeuc-google;\n"
                          "    auth_request_set $goeuc_google_email $upstream_http_x_auth_request_email;\n"
                          "    error_page 401 403 = @goeuc_google_failed;\n"
                          f"    proxy_pass {api}/google;\n"
                          "    proxy_set_header X-GOEUC-Google-Email $goeuc_google_email;\n" + session_api + "}")
            server.append("location @goeuc_google_failed {\n    return 302 /login?google=failed;\n}")
    elif state == "on":
        server.append("location = /goeuc-gate {\n    internal;\n    if ($goeuc_external = 0) { return 204; }\n" + oauth2_auth + "}")
        server.append("location @goeuc_signin {\n"
                      f"    if ($goeuc_external = 0) {{ {challenge} }}\n"
                      "    if ($goeuc_api) { return 401; }\n"
                      f"    {google_start}\n}}")
    else:
        server.append("location = /goeuc-gate {\n    internal;\n    return 204;\n}")
        server.append(f"location @goeuc_signin {{\n    {challenge}\n}}")
    if state in ("testing", "on"):
        server.append("location /oauth2/ {\n" + oauth2 + "    proxy_pass http://$goeuc_oauth2;\n" + headers + "}")
    server_conf = "\n".join(server) + "\n"
    write_file(HTTP_CONF, http_conf, 0o644)
    write_file(SERVER_CONF, server_conf, 0o644)


def patch_nginx():
    """Adds the includes and the gate to an older appliance's default.conf, in place (the file is bind-mounted, so a
    new inode would not reach the container). Returns the original text, or None when nothing changed."""
    try:
        text = open(NGINX_CONF, encoding="utf-8").read()
    except OSError:
        return None
    if SERVER_INCLUDE in text:
        new = patch_grafana_location(text)
        if new == text:
            return None
        with open(NGINX_CONF, "r+", encoding="utf-8") as fh:
            fh.seek(0)
            fh.write(new)
            fh.truncate()
        return text
    new = text
    first_server = new.find("server {")
    new = new[:first_server] + HTTP_INCLUDE + "\n\n" + new[first_server:]
    new = new.replace("  location /grafana/ {", f"  {SERVER_INCLUDE}\n\n  location /grafana/ {{", 1)

    def login(m):
        block = m.group(0)
        if "location ^~ /telegraf/" in block:  # machine downloads: the appliance login only
            return block
        indent = m.group(2)
        return block.replace(f'auth_basic "{REALM}";', "auth_basic $goeuc_basic;").replace(
            "auth_basic_user_file /etc/nginx/auth/htpasswd;",
            "auth_basic_user_file /etc/nginx/auth/htpasswd;\n" + indent + GATE.format(i=indent))
    new = re.sub(r'(location [^{\n]*\{\n(\s+)auth_basic "' + REALM + r'";\n\s+auth_basic_user_file [^\n]*;)', login, new)
    for loc in ("location /grafana/ {", "location /portainer/ {", "location /goeucweb/ {"):
        new = new.replace(f"  {loc}\n", f"  {loc}\n    {GATE.format(i='    ')}\n", 1)
    new = patch_grafana_location(new)
    if new == text:
        return None
    with open(NGINX_CONF, "r+", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write(new)
        fh.truncate()
    return text


def patch_grafana_location(text):
    """The Google address for Grafana's single sign-on, after the gate of /grafana/ (once)."""
    if "X-WEBAUTH-USER" in text:
        return text
    anchor = "  location /grafana/ {\n    auth_request /goeuc-gate;\n    error_page 401 = @goeuc_signin;\n"
    return text.replace(anchor, anchor + GRAFANA_HEADERS, 1) if anchor in text else text


def nginx_running():
    r = run("docker", "inspect", "-f", "{{.State.Running}}", NGINX, timeout=30)
    return r.returncode == 0 and r.stdout.strip() == "true"


def nginx_check_reload():
    if not nginx_running():
        return
    r = run("docker", "exec", NGINX, "nginx", "-t", timeout=60)
    if r.returncode != 0:
        raise Fail(f"nginx rejected the configuration: {(r.stderr or r.stdout).strip()[-300:]}")
    run("docker", "exec", NGINX, "nginx", "-s", "reload", timeout=60, check=True)


# ----------------------------------------------------------------------------- Grafana single sign-on

def nginx_address():
    r = run("docker", "inspect", "-f", '{{(index .NetworkSettings.Networks "%s").IPAddress}}' % STACK_NETWORK, NGINX, timeout=30)
    ip = r.stdout.strip() if r.returncode == 0 else ""
    try:
        ipaddress.ip_address(ip)
        return ip
    except ValueError:
        return ""


def grafana_env(state):
    """Grafana's auth proxy: on only while Google sign-in is on, and only for requests from nginx's address. Without
    nginx's address it stays off (Grafana's own login)."""
    ip = nginx_address() if state == "on" else ""
    if not ip:
        return "# Generated by go-euc-sso.py: Google sign-in is off, Grafana uses its own login.\nGF_AUTH_PROXY_ENABLED=false\n"
    return ("# Generated by go-euc-sso.py: Grafana signs in the Google user nginx passes (only from nginx, %s).\n" % ip
            + "GF_AUTH_PROXY_ENABLED=true\nGF_AUTH_PROXY_HEADER_NAME=X-WEBAUTH-USER\nGF_AUTH_PROXY_HEADER_PROPERTY=email\n"
            + "GF_AUTH_PROXY_HEADERS=Role:X-WEBAUTH-ROLE\nGF_AUTH_PROXY_AUTO_SIGN_UP=true\n"
            + f"GF_AUTH_PROXY_WHITELIST={ip}\nGF_AUTH_PROXY_ENABLE_LOGIN_TOKEN=false\n")


def patch_compose():
    """grafana's env_file (optional) in an older appliance's compose file; True when it changed."""
    try:
        text = open(COMPOSE_FILE, encoding="utf-8").read()
    except OSError:
        return False
    start = text.find("\n  grafana:\n")
    if start < 0:
        return False
    end = re.search(r"\n  [A-Za-z0-9_-]+:\n|\n[A-Za-z]", text[start + 1:])
    block_end = start + 1 + (end.start() if end else len(text) - start - 1)
    block = text[start:block_end]
    if "sso.env" in block or "    environment:\n" not in block:
        return False
    block = block.replace("    environment:\n", "    env_file:\n      - path: ./grafana/sso.env\n        required: false\n    environment:\n", 1)
    write_file(COMPOSE_FILE, text[:start] + block + text[block_end:], 0o644)
    return True


def apply_grafana(state):
    """Writes Grafana's single sign-on settings; recreates Grafana when they (or its compose entry) changed."""
    new = grafana_env(state)
    try:
        old = open(GRAFANA_ENV, encoding="utf-8").read()
    except OSError:
        old = None
    compose_changed = patch_compose()
    if new == old and not compose_changed:
        return False
    write_file(GRAFANA_ENV, new, 0o644)
    if old is None and not compose_changed and state != "on":
        return False  # first boot: compose starts Grafana with it
    if run("docker", "inspect", "grafana", timeout=30).returncode == 0:
        run("docker", "compose", "-f", COMPOSE_FILE, "up", "-d", "grafana", timeout=300, check=True)
    return True


# ----------------------------------------------------------------------------- the sign-in container

def nginx_network():
    r = run("docker", "inspect", "-f", "{{range $k, $v := .NetworkSettings.Networks}}{{$k}}\n{{end}}", NGINX, timeout=30)
    nets = [n for n in r.stdout.split() if n]
    if r.returncode != 0 or not nets:
        raise Fail("The appliance's web server (goeuc-nginx) isn't running.")
    return nets[0]


def container_state():
    r = run("docker", "inspect", "-f", "{{.State.Status}}", CONTAINER, timeout=30)
    return r.stdout.strip() if r.returncode == 0 else "none"


def start_container():
    s = settings()
    base, host, problem = public_base()
    if problem:
        raise Fail(problem)
    emails = [e for e in s.get("SSO_EMAILS", "").split(",") if e]
    write_file(EMAILS_FILE, "".join(e + "\n" for e in emails), 0o644)
    os.chmod(SSO_DIR, 0o755)
    env = {
        "OAUTH2_PROXY_PROVIDER": "google",
        "OAUTH2_PROXY_CLIENT_ID": s["SSO_CLIENT_ID"],
        "OAUTH2_PROXY_CLIENT_SECRET": s["SSO_CLIENT_SECRET"],
        "OAUTH2_PROXY_COOKIE_SECRET": s["SSO_COOKIE_SECRET"],
        "OAUTH2_PROXY_REDIRECT_URL": f"{base}/oauth2/callback",
        "OAUTH2_PROXY_AUTHENTICATED_EMAILS_FILE": "/etc/oauth2-proxy/emails",
        "OAUTH2_PROXY_HTTP_ADDRESS": "0.0.0.0:4180",
        "OAUTH2_PROXY_REVERSE_PROXY": "true",
        "OAUTH2_PROXY_UPSTREAMS": "static://202",
        "OAUTH2_PROXY_SKIP_PROVIDER_BUTTON": "true",
        "OAUTH2_PROXY_COOKIE_NAME": "_goeuc_signin",
        "OAUTH2_PROXY_COOKIE_SECURE": "true",
        "OAUTH2_PROXY_COOKIE_EXPIRE": "12h",
        "OAUTH2_PROXY_WHITELIST_DOMAINS": host,
        "OAUTH2_PROXY_SET_XAUTHREQUEST": "true",
        "OAUTH2_PROXY_REQUEST_LOGGING": "false",
        "OAUTH2_PROXY_CODE_CHALLENGE_METHOD": "S256",
        "OAUTH2_PROXY_PROMPT": "select_account",  # Google's account picker, not its consent screen at every sign-in
    }
    write_file(CONTAINER_ENV, "".join(f"{k}={v}\n" for k, v in env.items()), 0o600)
    network = nginx_network()
    run("docker", "rm", "-f", CONTAINER, timeout=60)
    run("docker", "run", "-d", "--name", CONTAINER, "--network", network, "--restart", "unless-stopped",
        "--env-file", CONTAINER_ENV, "-v", f"{EMAILS_FILE}:/etc/oauth2-proxy/emails:ro",
        "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", IMAGE, timeout=300, check=True)


def stop_container():
    run("docker", "rm", "-f", CONTAINER, timeout=60)


def last_sign_in(since):
    """The newest successful Google sign-in of an allowed address since a time (container log), or None."""
    if container_state() != "running" or not since:
        return None
    r = run("docker", "logs", "--since", since, CONTAINER, timeout=30)
    found = None
    for line in (r.stdout + r.stderr).splitlines():
        if "[AuthSuccess]" in line:
            m = re.search(r"(\S+@\S+) \[([^\]]+)\] \[AuthSuccess\]", line)
            if m:
                found = {"email": m.group(1), "at": m.group(2)}
    return found


# ----------------------------------------------------------------------------- commands

def apply(_=None):
    s = settings()
    render()
    original = patch_nginx()
    try:
        if s["SSO_STATE"] in ("testing", "on") and s.get("SSO_CLIENT_ID"):
            if container_state() != "running":
                start_container()
        else:
            stop_container()
        nginx_check_reload()
        apply_grafana(s["SSO_STATE"])
    except Fail:
        if original is not None:
            with open(NGINX_CONF, "r+", encoding="utf-8") as fh:
                fh.seek(0)
                fh.write(original)
                fh.truncate()
        raise
    return {"ok": True, "state": s["SSO_STATE"], "patched": original is not None}


def cmd_status(_):
    s = settings()
    base, host, problem = public_base()
    emails = [e for e in s.get("SSO_EMAILS", "").split(",") if e]
    return {"ok": True, "state": s["SSO_STATE"], "public_base": base, "problem": problem,
            "redirect_uri": f"{base}/oauth2/callback" if base else "", "origin": base,
            "test_url": f"{base}/oauth2/start?rd=/oauth2/userinfo" if base else "",
            "client_id": s.get("SSO_CLIENT_ID", ""), "client_secret_set": bool(s.get("SSO_CLIENT_SECRET")),
            "emails": emails, "saved": s.get("SSO_SAVED_AT", ""), "container": container_state(),
            "test": last_sign_in(s.get("SSO_SAVED_AT", "")), "local_networks": local_networks()}


def cmd_save(data):
    s = settings()
    client_id = str(data.get("client_id", "")).strip()
    secret = str(data.get("client_secret", "")).strip() or s.get("SSO_CLIENT_SECRET", "")
    emails = sorted({e.strip().lower() for e in re.split(r"[\s,;]+", str(data.get("emails", ""))) if e.strip()})
    if not CLIENT_ID_RE.match(client_id):
        raise Fail("The client ID looks like 123456789-abc.apps.googleusercontent.com.")
    if not CLIENT_SECRET_RE.match(secret):
        raise Fail("Paste the client secret (it starts with GOCSPX-).")
    bad = [e for e in emails if not EMAIL_RE.match(e)]
    if bad or not emails:
        raise Fail(f"Allowed email addresses: one or more, separated by commas{f' ({bad[0]} is not one)' if bad else ''}.")
    if len(emails) > 50:
        raise Fail("At most 50 email addresses.")
    _base, _host, problem = public_base()
    if problem:
        raise Fail(problem)
    changed = client_id != s.get("SSO_CLIENT_ID") or secret != s.get("SSO_CLIENT_SECRET")
    s.update(SSO_CLIENT_ID=client_id, SSO_CLIENT_SECRET=secret, SSO_EMAILS=",".join(emails),
             SSO_COOKIE_SECRET=s.get("SSO_COOKIE_SECRET") if not changed and s.get("SSO_COOKIE_SECRET")
             else base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()[:32],
             SSO_SAVED_AT=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    # A changed client is tested again before it is enforced; a changed list of addresses applies at once when on.
    if s["SSO_STATE"] != "on" or changed:
        s["SSO_STATE"] = "testing"
    save_settings(s)
    stop_container()
    result = apply()
    return {"ok": True, "state": result["state"],
            "message": "Saved. Test the sign-in next: open the test link and sign in with one of the allowed addresses."
            if result["state"] == "testing" else "Saved: the allowed addresses apply now."}


def cmd_enable(_):
    s = settings()
    if not s.get("SSO_CLIENT_ID"):
        raise Fail("Set up the Google client first.")
    if not last_sign_in(s.get("SSO_SAVED_AT", "")):
        raise Fail("Test the sign-in first: open the test link and sign in with an allowed address. Google sign-in "
                   "is only switched on after that worked, so you can't lock yourself out.")
    s["SSO_STATE"] = "on"
    save_settings(s)
    apply()
    return {"ok": True, "state": "on", "message": "Google sign-in is on: everything opened from outside needs a Google "
                                                  "sign-in by an allowed address. Your local network keeps the appliance login."}


def cmd_disable(_):
    s = settings()
    s["SSO_STATE"] = "off"
    save_settings(s)
    apply()
    return {"ok": True, "state": "off", "message": "Google sign-in is off: the appliance login applies everywhere again "
                                                   "(the Google settings are kept)."}


def cmd_forget(_):
    save_settings({"SSO_STATE": "off"})
    apply()
    for path in (CONTAINER_ENV, EMAILS_FILE):
        try:
            os.remove(path)
        except OSError:
            pass
    return {"ok": True, "state": "off", "message": "Google sign-in is off and its settings are deleted. Delete the OAuth "
                                                  "client in the Google Cloud Console too."}


def cmd_render(_):
    render()
    return {"ok": True}


COMMANDS = {"status": cmd_status, "save": cmd_save, "enable": cmd_enable, "disable": cmd_disable, "forget": cmd_forget,
            "render": cmd_render, "apply": apply}


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable, *sys.argv])
    data = {}
    if sys.argv[1] in ("save",):
        raw = sys.stdin.read()
        try:
            data = json.loads(raw) if raw.strip() else {}
        except ValueError:
            data = {}
    try:
        out = COMMANDS[sys.argv[1]](data)
    except Fail as err:
        out = {"ok": False, "message": str(err)}
    except (OSError, subprocess.TimeoutExpired) as err:
        out = {"ok": False, "message": f"{type(err).__name__}: {err}"}
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
