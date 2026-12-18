#!/usr/bin/env python3
"""GO-EUC appliance: who gets in, rendered for nginx, and Google as the only way in from outside.

    go-euc-sso.py status       JSON: state, Continue with Google on, last Google sign-in on this appliance, local
                               networks
    go-euc-sso.py enable       from outside, only Continue with Google (needs one Google sign-in on this appliance first)
    go-euc-sso.py disable      from outside, the sign-in page as on the local network (password or Google)
    go-euc-sso.py render       write the nginx include files for the saved state (first boot)
    go-euc-sso.py apply        render, add the includes to an older nginx config, remove the old sign-in container,
                               check and reload nginx, Grafana's single sign-on (go-euc-local-access.sh, releases)

The appliance login is the sign-in page (/login): the password, or Continue with Google through GO-EUC's sign-in
relay (go-euc-webfiles.py checks both and keeps the sessions). nginx asks /goeuc-gate before the landing page, /api/
and the Research Builder; Grafana, Portainer and GO-EUC Web keep their own logins on the local network.

State "on" (from outside, only Google; off until the owner switches it on): a request is external when it came
through a reverse proxy (X-Forwarded-For or Forwarded header) or from an address outside the appliance's local
subnets. External requests for the landing
page, /api/, /builder/, Grafana, Portainer and GO-EUC Web need a session started with Continue with Google by a GO-EUC
member (the relay's Google client is internal to the go-euc.com Workspace); the password and basic auth don't let
them in. Grafana signs them in as their Google address. Local requests keep the password, so a Google problem can't lock you out. Not behind Google, because
machines use them: the InfluxDB API (/api/v2/, /influx/: tokens), /telegraf/ downloads (basic auth), Let's Encrypt and
/config.txt (local only).

GO-EUC tunnel (go-euc-tunnel.py): while one is set up, sso-server.conf adds nginx's tunnel-only port 8443, which
only the appliance's cloudflared container reaches (it isn't published). Every request on it is external, whatever this
switch says, and /config.txt refuses it.

nginx: default.conf includes /etc/nginx/auth/sso-http.conf (http level: who is external) and sso-server.conf (the
gate, the sign-in page and its endpoints). Both always exist. Settings: /etc/go-euc/sso.env (root-only).
Until v5.0 "on" used the appliance's own Google client and an oauth2-proxy container (goeuc-oauth2): apply removes
the container and its settings; "on" stays on (now through the relay), anything else is off.
"""
import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys

CONTAINER = "goeuc-oauth2"  # the sign-in container until v5.0: removed by apply
NGINX = "goeuc-nginx"
SETTINGS = "/etc/go-euc/sso.env"
SSO_DIR = "/etc/go-euc/sso"  # the old container's settings: removed by apply
# Continue with Google (go-euc-webfiles.py): on or off, and the last Google sign-in on this appliance.
GOOGLE_LOGIN_FILE = "/etc/go-euc/google-login.env"
GOOGLE_LAST_OK = "/var/lib/go-euc/google-last-ok.json"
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
# The /login page: installed with the release under LOGIN_SOURCE, served from the web root (render copies it).
LOGIN_SOURCE = "/opt/go-euc-installer/web/login"
LOGIN_DIR = "/opt/influx-grafana/public/login"
# GO-EUC tunnel (go-euc-tunnel.py): cloudflared sends its traffic to this nginx port on the stack network.
TUNNEL_SETTINGS = "/etc/go-euc/tunnel.env"
TUNNEL_TOKEN = "/etc/go-euc/tunnel-token.env"
TUNNEL_PORT = 8443
# /config.txt holds appliance credentials: never through the tunnel (added to default.conf by patch_nginx).
CONFIG_TXT_TUNNEL = "    if ($goeuc_tunnel) { return 403; }\n"
# InfluxDB marks its scripts public for hours: a cache (Cloudflare in front of the GO-EUC tunnel, the browser) would keep a
# copy from before the rewrite, which loads the UI from / and leaves the page blank.
INFLUX_NO_CACHE = ("    # Not kept by Cloudflare or the browser: a copy from before the rewrite leaves the page blank.\n"
                   "    proxy_hide_header Cache-Control;\n"
                   "    add_header Cache-Control \"private, no-cache\" always;\n")
INFLUX_SW = "    add_header Service-Worker-Allowed \"/api/v2/\";\n"
# InfluxDB's web interface under /influx/ (it expects the root of a host): its page and script loader are told the path;
# its own API calls go to /api/v2/ and /health, which nginx sends to InfluxDB as well. Added after the /influx/ proxy_pass.
INFLUX_UI = (
    "    # InfluxDB's web interface under /influx/ (go-euc-sso.py): its page and script loader are told the path.\n"
    "    proxy_set_header Accept-Encoding \"\";\n"
    "    sub_filter_types text/javascript application/javascript;\n"
    "    sub_filter_once off;\n"
    "    sub_filter '<base href=\"/\">' '<base href=\"/influx/\">';\n"
    "    sub_filter '<base href=\"\">' '';\n"
    "    sub_filter 'data-basepath=\"\"' 'data-basepath=\"/influx\"';\n"
    "    sub_filter 'src=\"/' 'src=\"/influx/';\n"
    "    sub_filter 'href=\"/favicon' 'href=\"/influx/favicon';\n"
    "    sub_filter 'o.p=\"/\"' 'o.p=\"/influx/\"';\n"
    "    # Its query service worker (a script under /influx/) works on /api/v2/query.\n"
    "    add_header Service-Worker-Allowed \"/api/v2/\";\n" + INFLUX_NO_CACHE)
INFLUX_UI_ANCHOR = "    proxy_pass http://influxdb:8086/;\n"
# InfluxDB from outside: an API token or the appliance's sign-in ($goeuc_influx_open, sso-http.conf).
INFLUX_GATE = ("    # From outside: an API token, or the appliance's sign-in (go-euc-sso.py).\n"
               "    auth_request /goeuc-influx-gate;\n    error_page 401 = @goeuc_signin;\n")
INFLUX_GATE_ANCHORS = ("  location /influx/ {\n", "  location /api/v2/ {\n")
# /telegraf/ from outside: at most 30 requests a minute per visitor (password guessing), a burst of 20 for downloads.
TELEGRAF_LIMIT = "    limit_req zone=goeuc_files burst=20 nodelay;\n"
# /telegraf/: a signed-in browser (session) gets in too; Windows machines keep the username and password.
TELEGRAF_SESSION = "    satisfy any;\n    auth_request /goeuc-telegraf-session;\n"
TELEGRAF_ANCHOR = "  location ^~ /telegraf/ {\n"
REALM = "GO-EUC Appliance"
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


def tunnel_on():
    return bool(read_env(TUNNEL_SETTINGS).get("TUNNEL_HOSTNAME")) and os.path.exists(TUNNEL_TOKEN)


def render():
    """The two include files for the saved state. They always exist. Without the login page (an older release's
    files) it is HTTP basic auth everywhere, as before the sign-in page. default.conf doesn't change: its locations ask
    /goeuc-gate, and $goeuc_basic switches nginx's basic auth off once the page is there."""
    s = settings()
    login_page = ensure_login_page()
    state = s["SSO_STATE"] if login_page else "off"
    lines = ["# Generated by go-euc-sso.py: which requests are external (from outside, only Google when it is on).",
             "map $uri $goeuc_api { ~^/api/ 1; default 0; }",
             "# The GO-EUC tunnel's port (cloudflared): always external.",
             f"map $server_port $goeuc_tunnel {{ {TUNNEL_PORT} 1; default 0; }}"]
    if state == "on":
        lines.append("geo $goeuc_local_net {\n  default 0;\n" + "".join(f"  {n} 1;\n" for n in local_networks()) + "}")
        lines.append('map "$goeuc_tunnel:$goeuc_local_net:$http_x_forwarded_for$http_forwarded" $goeuc_external '
                     '{ "0:1:" 0; default 1; }')
    else:
        lines.append("map $goeuc_tunnel $goeuc_external { 1 1; default 0; }")
    if login_page:
        lines += ["map $uri $goeuc_basic { default off; }",
                  "# Locations whose app has its own login: open on the local network; from outside, Google when on.",
                  "map $request_uri $goeuc_login_needed { ~^/(grafana|portainer|goeucweb)(/|$) 0; default 1; }",
                  'map "$goeuc_external:$goeuc_login_needed" $goeuc_gate { "0:0" open; default session; }']
    else:
        lines.append(f'map $goeuc_external $goeuc_basic {{ 0 "{REALM}"; default off; }}')
    lines += [
        "# InfluxDB from outside (go-euc-sso.py): with an API token (Telegraf, Proxmox, tools), or behind the appliance's",
        "# sign-in: its web UI and its own sign-in (/api/v2/signin, basic auth) aren't open to the internet. Health checks are.",
        "# $request_uri: the visitor's (in the auth subrequest $uri is the gate's own).",
        'map "$goeuc_external#$request_uri#$http_authorization" $goeuc_influx_open {',
        '  "~^0#" 1;',
        '  "~^1#/influx/(health|ping)(\\?[^#]*)?#" 1;',
        '  "~*^1#[^#]*#(token|bearer) " 1;',
        "  default 0;",
        "}",
        "# Rate limits for requests from outside only (empty key: not counted). Through the tunnel every request comes from",
        "# cloudflared, so the visitor is Cloudflare's CF-Connecting-IP (only cloudflared reaches the tunnel port).",
        "map $goeuc_tunnel $goeuc_client { 1 $http_cf_connecting_ip; default $binary_remote_addr; }",
        'map $goeuc_external $goeuc_limit { 1 $goeuc_client; default ""; }',
        "limit_req_zone $goeuc_limit zone=goeuc_files:1m rate=30r/m;",
        "limit_req_status 429;",
    ]
    http_conf = "\n".join(lines) + "\n"

    tunnel = login_page and tunnel_on()  # without the sign-in page nothing would keep the tunnel's visitors out
    server = ["# Generated by go-euc-sso.py (from outside, only Google: %s; appliance login: %s; GO-EUC tunnel: %s)."
              % (state, "page" if login_page else "basic", "on" if tunnel else "off")]
    if tunnel:
        # Only cloudflared reaches it (not published by the compose file). Redirects keep the visitor's port (443).
        server.append(f"listen {TUNNEL_PORT} ssl;\nport_in_redirect off;")
    # The internal gate locations below have no body limit of their own (client_max_body_size 0): nginx checks the limit
    # again in each location a request passes, also an auth_request subrequest, and the gates never read the body. The
    # public location keeps its limit (20 MB for uploads, 32 MB for InfluxDB writes).
    if login_page:
        api = "http://unix:/run/go-euc/api.sock:/api/session"
        session_api = ("    proxy_set_header Host $host;\n"
                       "    proxy_set_header X-Real-IP $remote_addr;\n"
                       "    proxy_set_header X-GOEUC-External $goeuc_external;\n"
                       "    proxy_set_header X-GOEUC-Tunnel $goeuc_tunnel;\n"
                       '    add_header Cache-Control "no-store" always;\n')
        server.append("location = /goeuc-gate {\n    internal;\n    client_max_body_size 0;\n    if ($goeuc_gate = open) { return 204; }\n"
                      "    rewrite ^ /goeuc-session last;\n}")
        # The session check: from outside (state on) only a session started with Google; it answers the Google address
        # in X-Auth-Request-Email, which /grafana/ passes on to Grafana's auth proxy.
        server.append("location = /goeuc-session {\n    internal;\n    client_max_body_size 0;\n"
                      f"    proxy_pass {api}/check;\n    proxy_pass_request_body off;\n"
                      '    proxy_set_header Content-Length "";\n    proxy_set_header X-Real-IP $remote_addr;\n'
                      "    proxy_set_header X-GOEUC-External $goeuc_external;\n"
                      "    proxy_set_header X-GOEUC-Tunnel $goeuc_tunnel;\n"
                      "    proxy_set_header X-Original-URI $request_uri;\n}")
        # InfluxDB (/influx/, /api/v2/): open on the local network and with an API token; otherwise the session.
        server.append("location = /goeuc-influx-gate {\n    internal;\n    client_max_body_size 0;\n    if ($goeuc_influx_open) { return 204; }\n"
                      "    rewrite ^ /goeuc-session last;\n}")
        # /telegraf/ (satisfy any): a session opens it in a browser; the password stays for Windows machines.
        server.append("location = /goeuc-telegraf-session {\n    internal;\n    client_max_body_size 0;\n    rewrite ^ /goeuc-session last;\n}")
        server.append("location @goeuc_signin {\n    if ($goeuc_api) { return 401; }\n    return 302 /login?next=$uri;\n}")
        server.append("location = /login {\n    root /usr/share/nginx/html;\n"
                      "    try_files /login/index.html =404;\n" + '    add_header Cache-Control "no-store" always;\n}')
        # InfluxDB's web interface (under /influx/) checks InfluxDB's /health at the root.
        server.append("location = /health {\n    proxy_pass http://influxdb:8086/health;\n}")
        server.append("location = /assets/goeuc-logo-white.png {\n    root /usr/share/nginx/html;\n}")
        server.append("location = /assets/favicon.ico {\n    root /usr/share/nginx/html;\n}")
        server.append("location = /api/session/status {\n" f"    proxy_pass {api}/status;\n" + session_api + "}")
        for name in ("login", "logout", "google/start"):
            server.append(f"location = /api/session/{name} {{\n    client_max_body_size 8k;\n"
                          f"    proxy_pass {api}/{name};\n" + session_api + "}")
        server.append("location = /login/google/callback {\n" f"    proxy_pass {api}/google/callback;\n" + session_api + "}")
    else:
        challenge = f'add_header WWW-Authenticate \'Basic realm="{REALM}"\' always; return 401;'
        server.append("location = /goeuc-gate {\n    internal;\n    client_max_body_size 0;\n    return 204;\n}")
        server.append("location = /goeuc-influx-gate {\n    internal;\n    client_max_body_size 0;\n    return 204;\n}")  # as before the sign-in page
        # No sign-in page, no sessions: /telegraf/ keeps the password only.
        server.append("location = /goeuc-telegraf-session {\n    internal;\n    client_max_body_size 0;\n    return 401;\n}")
        server.append(f"location @goeuc_signin {{\n    {challenge}\n}}")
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
        new = patch_telegraf_limit(patch_telegraf_session(patch_influx_gate(patch_influx_ui(patch_config_txt(patch_grafana_location(text))))))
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
    new = patch_telegraf_limit(patch_telegraf_session(patch_influx_gate(patch_influx_ui(patch_config_txt(patch_grafana_location(new))))))
    if new == text:
        return None
    with open(NGINX_CONF, "r+", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write(new)
        fh.truncate()
    return text


def patch_influx_ui(text):
    """InfluxDB's web interface under /influx/ (once)."""
    if "data-basepath" in text:  # an earlier version of the rules: add what it lacks
        if INFLUX_NO_CACHE not in text and INFLUX_SW in text:
            return text.replace(INFLUX_SW, INFLUX_SW + INFLUX_NO_CACHE, 1)
        return text
    if INFLUX_UI_ANCHOR not in text:
        return text
    return text.replace(INFLUX_UI_ANCHOR, INFLUX_UI_ANCHOR + INFLUX_UI, 1)


def patch_telegraf_session(text):
    """/telegraf/ takes a session as well as the password (once)."""
    if TELEGRAF_SESSION in text or TELEGRAF_ANCHOR not in text:  # anywhere: the rate limit line comes first
        return text
    return text.replace(TELEGRAF_ANCHOR, TELEGRAF_ANCHOR + TELEGRAF_SESSION, 1)


def patch_influx_gate(text):
    """/influx/ and /api/v2/ from outside: an API token or the sign-in (once)."""
    for anchor in INFLUX_GATE_ANCHORS:
        if anchor in text and anchor + INFLUX_GATE not in text:
            text = text.replace(anchor, anchor + INFLUX_GATE, 1)
    return text


def patch_telegraf_limit(text):
    """/telegraf/ from outside: rate limited (once). After patch_telegraf_session: the limit comes first."""
    if TELEGRAF_LIMIT in text or TELEGRAF_ANCHOR not in text:
        return text
    return text.replace(TELEGRAF_ANCHOR, TELEGRAF_ANCHOR + TELEGRAF_LIMIT, 1)


def patch_config_txt(text):
    """/config.txt refuses the GO-EUC tunnel (once)."""
    if CONFIG_TXT_TUNNEL in text:
        return text
    anchor = "  location = /config.txt {\n    auth_basic off;\n"
    return text.replace(anchor, anchor + CONFIG_TXT_TUNNEL, 1) if anchor in text else text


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

def container_state():
    r = run("docker", "inspect", "-f", "{{.State.Status}}", CONTAINER, timeout=30)
    return r.stdout.strip() if r.returncode == 0 else "none"


def stop_container():
    run("docker", "rm", "-f", CONTAINER, timeout=60)


# ----------------------------------------------------------------------------- commands

def google_on():
    """Continue with Google is on (GO-EUC members): without it, from outside, only Google lets nobody in."""
    return read_env(GOOGLE_LOGIN_FILE).get("GOOGLE_LOGIN_GOEUC", "on") != "off"


def last_google():
    try:
        data = json.load(open(GOOGLE_LAST_OK, encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("email") else None
    except (OSError, ValueError):
        return None


def migrate_old_google():
    """Until v5.0, "on" used the appliance's own Google client and the oauth2-proxy container: the client settings
    and the container go. "on" stays on; anything else (v5.0's "testing") is off."""
    s = settings()
    if not any(k in s for k in ("SSO_CLIENT_ID", "SSO_CLIENT_SECRET", "SSO_EMAILS")) and container_state() == "none":
        return
    save_settings({"SSO_STATE": "on" if s["SSO_STATE"] == "on" else "off"})
    stop_container()
    for name in ("oauth2.env", "emails"):
        try:
            os.remove(os.path.join(SSO_DIR, name))
        except OSError:
            pass


def apply(_=None):
    migrate_old_google()
    s = settings()
    render()
    original = patch_nginx()
    try:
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
    last, login_page = last_google(), ensure_login_page()
    return {"ok": True, "state": s["SSO_STATE"], "google": google_on(), "last_google": last, "login_page": login_page,
            "ready": bool(last) and google_on() and login_page, "local_networks": local_networks()}


def cmd_enable(_):
    if not ensure_login_page():
        raise Fail("This appliance has no sign-in page yet: update it first.")
    if not google_on():
        raise Fail("Switch Continue with Google on first: otherwise nobody gets in from outside.")
    if not last_google():
        raise Fail("Sign in once with Continue with Google on this appliance first (sign out, then use the button on "
                   "the sign-in page). From outside, only Google is switched on after that worked, so you know it "
                   "works.")
    save_settings({"SSO_STATE": "on"})
    apply()
    message = ("From outside, only Google: everything opened from outside needs Continue with Google by a GO-EUC "
               "member. Your local network keeps the password.")
    return {"ok": True, "state": "on", "message": message}


def cmd_disable(_):
    save_settings({"SSO_STATE": "off"})
    apply()
    return {"ok": True, "state": "off", "message": "From outside, the sign-in page works as on your local network again "
                                                   "(password or Google)."}


def cmd_render(_):
    render()
    return {"ok": True}


COMMANDS = {"status": cmd_status, "enable": cmd_enable, "disable": cmd_disable, "render": cmd_render, "apply": apply}


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable, *sys.argv])
    try:
        out = COMMANDS[sys.argv[1]]({})
    except Fail as err:
        out = {"ok": False, "message": str(err)}
    except (OSError, subprocess.TimeoutExpired) as err:
        out = {"ok": False, "message": f"{type(err).__name__}: {err}"}
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
