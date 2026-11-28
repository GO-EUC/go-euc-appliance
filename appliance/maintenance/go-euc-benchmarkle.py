#!/usr/bin/env python3
"""GO-EUC appliance <-> GO-EUC/benchmarkle (the landing page's Testing section).

    go-euc-benchmarkle <command>            JSON in on stdin (secrets only ever arrive this way), JSON out

Commands:
    status                    tools, GitHub access, Anthropic key, environment, Azure sign-in and jobs
    set-github-token          {"token"}     check and store a GitHub token (root-only)
    clear-github-token
    set-anthropic-key         {"key"}       store the Anthropic API key (credentials.env and config.txt)
    clear-anthropic-key
    setup-environment         {"name", "obux_email"}
                                            InfluxDB bucket and token, then the person's GitHub environment
                                            with INFLUXDB_TOKEN, ANTHROPIC_API_KEY, INFLUX_URL, INFLUX_ORG, OBUX_EMAIL
    azure-login               {"tenant"}    start an Azure device sign-in (code shown by status)
    azure-cancel                            stop a pending sign-in or setup
    azure-subscriptions                     subscriptions of the signed-in account
    azure-setup               {"subscription", "location"}
                                            run benchmarkle's scripts/Setup.ps1 for the person (background job)
    research-list                           research files in the repository
    run-research              {"config", "validate_only", "analyse"}
                                            start the Research workflow in the person's environment
    runs                                    recent Research runs of the person's environment
    run-progress              {"id"}        one of those runs, job by job (status and current step)
    builder-context                         Research Builder: schema, research files, catalogue templates, your open PRs
    research-file             {"path", "branch"}   one research file (from the configured ref, or a research/* branch)
    azure-check               {"file"}      read-only Azure checks for a research: images, VM sizes, quota, ephemeral disks
    submit-research           {"file", "mode": new|edit|update, "path", "branch", "pr_title", "pr_body", "validate"}
                                            branch + commit + pull request, then a validate-only run on the branch
    pr-status                 {"number"}    review state of a research pull request (waiting, approved, changes, merged)
    research-prs                            your research pull requests (open, or closed in the last 30 days)
    claude-research           {"prompt", "current"}   Claude designs a research from a description, with the guides

Runs as root (the landing page's API backend runs as root). Settings: /etc/go-euc/benchmarkle.env.
"""

import base64
import json
import os
import re
import shlex
import ssl
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

SETTINGS_FILE = "/etc/go-euc/benchmarkle.env"
CREDENTIALS_FILE = "/opt/influx-grafana/credentials.env"
CONFIG_TXT = "/opt/influx-grafana/public/config.txt"
PUBLIC_URL_CMD = "/usr/local/bin/go-euc-public-url.sh"
STATE_DIR = "/var/lib/go-euc/benchmarkle"
CLONE_DIR = os.path.join(STATE_DIR, "repo")
GH_CONFIG_DIR = "/var/lib/go-euc/gh"
AZURE_CONFIG_DIR = "/var/lib/go-euc/azure"
INFLUX_LOCAL = "https://127.0.0.1:8086"
GITHUB_API = "https://api.github.com"
DEFAULT_REPO = "GO-EUC/benchmarkle"
DEFAULT_REF = "main"
WORKFLOW = "research.yml"
# What a real run needs in the environment (benchmarkle main): step 1 writes ENV_VARS and ENV_SECRETS,
# Setup.ps1 writes AZURE_VARS (a real run's azure/login fails without them).
ENV_VARS = ("INFLUX_URL", "INFLUX_ORG")
ENV_SECRETS = ("INFLUXDB_TOKEN",)
AZURE_VARS = ("AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_SUBSCRIPTION_ID", "TF_STATE_RG", "TF_STATE_STORAGE", "TF_STATE_CONTAINER")
BUCKETS = ("Tests", "Performance", "OBUX")
JOBS = {"azure-login": "goeuc-benchmarkle-azure-login", "azure-setup": "goeuc-benchmarkle-azure-setup"}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,29}$")
CONFIG_PATH_RE = re.compile(r"^research/[A-Za-z0-9._-]+\.json$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
LOCATION_RE = re.compile(r"^[a-z0-9]{2,40}$")
TENANT_RE = re.compile(r"^[A-Za-z0-9.-]{3,100}$")
BRANCH_RE = re.compile(r"^research/[a-z0-9][a-z0-9-]{0,60}$")
SCHEMA_PATH = "research/config.schema.json"
CLAUDE_HELPER = "/usr/local/bin/go-euc-research-claude.py"
CLAUDE_PYTHON = "/opt/go-euc/python/bin/python3"
GUIDE_PATHS = ("docs/designing-a-research.md", "docs/test-scenario-catalogue.md", "docs/framework-limits.md", SCHEMA_PATH)
CATALOGUE_PATH = "docs/test-scenario-catalogue.md"
# Research Builder. Built-in scenario settings ($SettingsDefaults in benchmarkle's scripts/Benchmarkle.psm1, as listed
# in docs/designing-a-research.md); generated files pin all of them in "defaults".
BUILTIN_DEFAULTS = {
    "location": "West Europe", "vm_count": 1, "vm_size": "Standard_D4as_v6",
    "image_publisher": "MicrosoftWindowsDesktop", "image_offer": "windows-11", "image_sku": "win11-25h2-ent",
    "image_version": "latest", "os_disk_type": "Premium_LRS", "os_disk_size_gb": 512, "os_disk_caching": "ReadWrite",
    "os_disk_placement": "None", "obux": {"email": "", "timeout_minutes": 60},
}
DEFAULT_EXECUTION = {"max_failed_vms": 3, "max_attempts": 2, "on_scenario_failure": "continue"}
# Generated files carry this placeholder; the environment's INFLUX_URL / INFLUX_ORG replace it at run time.
INFLUX_PLACEHOLDER = {"url": "https://influx.example.com", "org": "GO"}


class Fail(Exception):
    """An error to report to the user (message only, never a secret)."""


# ----------------------------------------------------------------------------- files

def read_env(path):
    values = {}
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        return values
    for line in text.splitlines():
        try:
            parts = shlex.split(line, comments=True)
        except ValueError:
            continue
        if len(parts) == 1 and "=" in parts[0]:
            key, value = parts[0].split("=", 1)
            values[key] = value
    return values


def upsert_env(path, updates, mode=0o600):
    """Set (value) or remove (None) keys in a KEY=value file, keeping everything else."""
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        lines = []
    keys = set(updates)
    kept = [line for line in lines if not re.match(r"^(?:export\s+)?(%s)=" % "|".join(map(re.escape, keys)), line)]
    kept += [f"{key}={shlex.quote(value)}" for key, value in updates.items() if value is not None]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(kept) + "\n")
    try:
        st = os.stat(path)
        os.chown(path + ".tmp", st.st_uid, st.st_gid)
    except OSError:
        pass
    os.chmod(path + ".tmp", mode)
    os.replace(path + ".tmp", path)


def config_txt_section(name, values):
    """Replace (or add, or with values=None remove) one section of config.txt, in place (keeps owner and mode)."""
    try:
        text = open(CONFIG_TXT, encoding="utf-8").read()
    except OSError:
        return
    blocks = text.rstrip("\n").split("\n\n")
    blocks = [b for b in blocks if b.split("\n", 1)[0].strip() != name]
    if values:
        blocks.append("\n".join([name] + [f"{k}={v}" for k, v in values.items()]))
    new = "\n\n".join(blocks) + "\n"
    with open(CONFIG_TXT, "r+", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write(new)
        fh.truncate()


def settings():
    s = read_env(SETTINGS_FILE)
    s.setdefault("BENCHMARKLE_REPO", DEFAULT_REPO)
    s.setdefault("BENCHMARKLE_REF", DEFAULT_REF)
    return s


def save_settings(**updates):
    upsert_env(SETTINGS_FILE, updates)


def slugify(name):
    """Same as benchmarkle's ConvertTo-Slug (environment names must match Setup.ps1)."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", ascii_name.lower())).strip("-")


def public_address():
    try:
        out = subprocess.run([PUBLIC_URL_CMD], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def tool_versions():
    def run(cmd):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            return r.stdout.strip() if r.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None
    gh = run(["gh", "--version"])
    return {
        "pwsh": run(["pwsh", "-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString()"]),
        "az": run(["az", "version", "--query", '"azure-cli"', "-o", "tsv"]) if os.path.exists("/usr/bin/az") else None,
        "gh": gh.split()[2] if gh else None,
    }


# ----------------------------------------------------------------------------- HTTP

def http(method, url, headers=None, body=None, timeout=30, verify=True):
    data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    ctx = None if verify else ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw and raw[:1] in (b"{", b"[") else raw)
    except urllib.error.HTTPError as err:
        raw = err.read()
        try:
            return err.code, json.loads(raw)
        except ValueError:
            return err.code, raw
    except (urllib.error.URLError, OSError) as err:
        raise Fail(f"cannot reach {urllib.parse.urlsplit(url).netloc}: {getattr(err, 'reason', err)}")


def github(method, path, token, body=None, raw=False):
    headers = {"Authorization": f"Bearer {token}", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "go-euc-appliance", "Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json"}
    return http(method, f"{GITHUB_API}{path}", headers, body)


def need_token(s):
    token = s.get("GITHUB_TOKEN")
    if not token:
        raise Fail("Add a GitHub token first (Testing > GitHub access).")
    return token


def need_environment(s):
    slug = s.get("BENCHMARKLE_ENV")
    if not slug:
        raise Fail("Set up your environment first (Testing > 1. Your environment).")
    return slug


def influx(method, path, body=None):
    cred = read_env(CREDENTIALS_FILE)
    token = cred.get("SAVED_INFLUX_ADMIN_TOKEN")
    if not token:
        raise Fail("InfluxDB admin token not found on the appliance.")
    code, data = http(method, f"{INFLUX_LOCAL}{path}", {"Authorization": f"Token {token}"}, body, verify=False)
    return code, data, cred


def gh_env():
    env = dict(os.environ, GH_TOKEN=need_token(settings()), GH_CONFIG_DIR=GH_CONFIG_DIR,
               GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", NO_COLOR="1")
    os.makedirs(GH_CONFIG_DIR, mode=0o700, exist_ok=True)
    return env


def az(*args, timeout=120):
    env = dict(os.environ, AZURE_CONFIG_DIR=AZURE_CONFIG_DIR, AZURE_CORE_LOGIN_EXPERIENCE_V2="off",
               AZURE_CORE_COLLECT_TELEMETRY="false", AZURE_CORE_ONLY_SHOW_ERRORS="true")
    os.makedirs(AZURE_CONFIG_DIR, mode=0o700, exist_ok=True)
    try:
        return subprocess.run(["az", *args], capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError:
        raise Fail("The Azure CLI isn't installed yet: run Maintenance > Run Full Appliance Update.")


# ----------------------------------------------------------------------------- background jobs

def job_paths(job):
    return os.path.join(STATE_DIR, f"{job}.log"), os.path.join(STATE_DIR, f"{job}.rc")


def start_job(job, argv, env, cwd=None):
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    unit = JOBS[job]
    subprocess.run(["systemctl", "stop", unit], capture_output=True)
    subprocess.run(["systemctl", "reset-failed", unit], capture_output=True)
    log, rc = job_paths(job)
    envfile = os.path.join(STATE_DIR, f"{job}.env")
    for path in (log, rc):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
    # Secrets (GH_TOKEN) go through a root-only environment file, never the command line; removed when done.
    fd = os.open(envfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("".join(f"{k}={shlex.quote(v)}\n" for k, v in env.items()))
    script = (f"set -a; . {shlex.quote(envfile)}; set +a; rm -f {shlex.quote(envfile)}; "
              f"{shlex.join(argv)} >>{shlex.quote(log)} 2>&1; echo $? >{shlex.quote(rc)}")
    cmd = ["systemd-run", "--unit", unit, "--collect", "--quiet", "-p", "TimeoutStopSec=10"]
    if cwd:
        cmd += ["-p", f"WorkingDirectory={cwd}"]
    cmd += ["/bin/bash", "-c", script]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise Fail(f"could not start {job}: {result.stderr.strip()[:200]}")


def job_status(job):
    log, rc = job_paths(job)
    active = subprocess.run(["systemctl", "is-active", JOBS[job]], capture_output=True, text=True).stdout.strip()
    try:
        text = open(log, encoding="utf-8", errors="replace").read()
    except OSError:
        text = None
    try:
        code = int(open(rc).read().strip())
    except (OSError, ValueError):
        code = None
    state = "running" if active in ("active", "activating") else ("none" if text is None else ("succeeded" if code == 0 else "failed"))
    return {"state": state, "exit_code": code, "log": "\n".join((text or "").splitlines()[-80:])}


def environment_missing(s, token, slug):
    """What a real run needs that the environment lacks: {"environment": [...], "azure": [...]}, or None
    if GitHub can't tell. ANTHROPIC_API_KEY and OBUX_EMAIL are optional, so not listed."""
    base = f"/repos/{s['BENCHMARKLE_REPO']}/environments/{slug}"
    code, body = github("GET", f"{base}/variables?per_page=30", token)
    scode, sbody = github("GET", f"{base}/secrets?per_page=30", token)
    if code != 200 or scode != 200 or not isinstance(body, dict) or not isinstance(sbody, dict):
        return None
    present = {v.get("name") for v in body.get("variables", []) if v.get("value")}
    present |= {v.get("name") for v in sbody.get("secrets", [])}
    return {"environment": [n for n in ENV_VARS + ENV_SECRETS if n not in present],
            "azure": [n for n in AZURE_VARS if n not in present]}


# ----------------------------------------------------------------------------- commands

def cmd_status(_):
    s = settings()
    pub = public_address()
    cred = read_env(CREDENTIALS_FILE)
    key = cred.get("SAVED_ANTHROPIC_API_KEY", "")
    login = job_status("azure-login")
    device = None
    if login["state"] == "running":
        m = re.search(r"(https://\S*(?:devicelogin|/device)\S*)\D+?code ([A-Z0-9]{6,12})", login["log"])
        if m:
            device = {"url": m.group(1), "code": m.group(2)}
    account = None
    if os.path.exists("/usr/bin/az"):
        r = az("account", "show", "-o", "json", timeout=30)
        if r.returncode == 0:
            a = json.loads(r.stdout)
            account = {"user": a.get("user", {}).get("name"), "subscription": a.get("name"),
                       "subscription_id": a.get("id"), "tenant_id": a.get("tenantId")}
    repo, slug = s["BENCHMARKLE_REPO"], s.get("BENCHMARKLE_ENV")
    missing = environment_missing(s, s["GITHUB_TOKEN"], slug) if s.get("GITHUB_TOKEN") and slug else None
    if missing is None:
        missing = {"environment": list(ENV_VARS + ENV_SECRETS), "azure": list(AZURE_VARS)}
    return {
        "ok": True,
        "tools": tool_versions(),
        "repo": repo, "ref": s["BENCHMARKLE_REF"],
        "github": {"configured": bool(s.get("GITHUB_TOKEN")), "login": s.get("GITHUB_LOGIN", "")},
        "anthropic": {"configured": bool(key), "hint": f"...{key[-4:]}" if len(key) > 8 else ""},
        "environment": {"name": s.get("BENCHMARKLE_NAME", ""), "slug": slug or "", "obux_email": s.get("OBUX_EMAIL", ""),
                        "set_up": s.get("BENCHMARKLE_SETUP_UTC", ""), "missing": missing["environment"],
                        "url": f"https://github.com/{repo}/settings/environments" if slug else ""},
        "public": {"base_url": pub.get("PUBLIC_BASE", ""), "source": pub.get("PUBLIC_SOURCE", ""),
                   "tls_verify": pub.get("PUBLIC_TLS_VERIFY") == "true"},
        "azure": {"account": account, "device": device, "login": login, "setup": job_status("azure-setup"),
                  "ready": not missing["azure"], "missing": missing["azure"]},
    }


def cmd_set_github_token(data):
    token = str(data.get("token", "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{20,255}", token):
        raise Fail("That doesn't look like a GitHub token (github_pat_... or ghp_...).")
    s = settings()
    repo = s["BENCHMARKLE_REPO"]
    code, user = github("GET", "/user", token)
    if code == 401:
        raise Fail("GitHub rejected the token (401): check it hasn't expired.")
    code, info = github("GET", f"/repos/{repo}", token)
    if code != 200:
        raise Fail(f"The token can't see {repo} ({code}). Give it access to that repository.")
    if not info.get("permissions", {}).get("admin"):
        raise Fail(f"Your account needs admin on {repo} to create environments.")
    code, _ = github("GET", f"/repos/{repo}/environments", token)
    if code != 200:
        raise Fail(f"The token can't read environments of {repo} ({code}): grant Administration and Environments (read and write).")
    login = user.get("login", "") if isinstance(user, dict) else ""
    save_settings(GITHUB_TOKEN=token, GITHUB_LOGIN=login)
    return {"ok": True, "message": f"GitHub token saved: signed in as {login}, admin on {repo}."}


def cmd_clear_github_token(_):
    save_settings(GITHUB_TOKEN=None, GITHUB_LOGIN=None)
    return {"ok": True, "message": "GitHub token removed from the appliance."}


def cmd_set_anthropic_key(data):
    key = str(data.get("key", "")).strip()
    if not re.fullmatch(r"sk-ant-[A-Za-z0-9_-]{20,300}", key):
        raise Fail("That doesn't look like an Anthropic API key (sk-ant-...).")
    note = ""
    try:
        code, _ = http("GET", "https://api.anthropic.com/v1/models?limit=1",
                       {"x-api-key": key, "anthropic-version": "2023-06-01", "User-Agent": "go-euc-appliance"}, timeout=15)
        if code in (401, 403):
            raise Fail("Anthropic rejected the key: check it in the Anthropic console.")
        note = " Checked with Anthropic." if code == 200 else ""
    except Fail as err:
        if "rejected" in str(err):
            raise
        note = " (Not checked: Anthropic wasn't reachable.)"
    upsert_env(CREDENTIALS_FILE, {"SAVED_ANTHROPIC_API_KEY": key})
    config_txt_section("Anthropic", {"ApiKey": key})
    s = settings()
    if s.get("GITHUB_TOKEN") and s.get("BENCHMARKLE_ENV"):
        set_secret(s["BENCHMARKLE_REPO"], s["BENCHMARKLE_ENV"], "ANTHROPIC_API_KEY", key)
        note += f" Also updated in your environment '{s['BENCHMARKLE_ENV']}'."
    return {"ok": True, "message": "Anthropic API key saved." + note}


def cmd_clear_anthropic_key(_):
    upsert_env(CREDENTIALS_FILE, {"SAVED_ANTHROPIC_API_KEY": None})
    config_txt_section("Anthropic", None)
    return {"ok": True, "message": "Anthropic API key removed from the appliance (a copy in a GitHub environment stays until you remove it there)."}


def set_secret(repo, slug, name, value):
    try:
        r = subprocess.run(["gh", "secret", "set", name, "--env", slug, "--repo", repo], input=value,
                           capture_output=True, text=True, env=gh_env(), timeout=60)
    except FileNotFoundError:
        raise Fail("The GitHub CLI isn't installed yet: run Maintenance > Run Full Appliance Update.")
    if r.returncode != 0:
        raise Fail(f"could not set the secret {name}: {r.stderr.strip()[:200]}")


def set_variable(repo, slug, token, name, value):
    path = f"/repos/{repo}/environments/{urllib.parse.quote(slug)}/variables"
    code, _ = github("PATCH", f"{path}/{name}", token, {"name": name, "value": value})
    if code == 404:
        code, _ = github("POST", path, token, {"name": name, "value": value})
    if code not in (200, 201, 204):
        raise Fail(f"could not set the variable {name} ({code})")


def ensure_influx_token(slug):
    """Buckets Tests/Performance/OBUX exist; a token with read+write on them for this environment (reused if valid)."""
    code, orgs, cred = influx("GET", "/api/v2/orgs?org=" + urllib.parse.quote(read_env(CREDENTIALS_FILE).get("SAVED_INFLUX_ADMIN_ORG", "")))
    if code != 200 or not orgs.get("orgs"):
        raise Fail(f"InfluxDB org not found ({code}).")
    org = orgs["orgs"][0]
    ids, created = {}, []
    for name in BUCKETS:
        code, found, _ = influx("GET", f"/api/v2/buckets?orgID={org['id']}&name={name}")
        buckets = found.get("buckets", []) if code == 200 else []
        if buckets:
            ids[name] = buckets[0]["id"]
            continue
        code, made, _ = influx("POST", "/api/v2/buckets", {"orgID": org["id"], "name": name, "retentionRules": []})
        if code not in (200, 201):
            raise Fail(f"could not create the InfluxDB bucket {name} ({code}).")
        ids[name] = made["id"]
        created.append(name)
    s = settings()
    token_id, token = s.get("INFLUX_TOKEN_ID"), s.get("INFLUX_TOKEN")
    if token_id and token and s.get("INFLUX_TOKEN_ENV") == slug:
        code, auth, _ = influx("GET", f"/api/v2/authorizations/{token_id}")
        if code == 200 and auth.get("status") == "active":
            return org["name"], token, created, False
    perms = [{"action": action, "resource": {"type": "buckets", "id": ids[b], "orgID": org["id"]}}
             for b in BUCKETS for action in ("read", "write")]
    code, auth, _ = influx("POST", "/api/v2/authorizations",
                           {"orgID": org["id"], "description": f"benchmarkle {slug} (read/write Tests, Performance, OBUX)",
                            "permissions": perms})
    if code not in (200, 201):
        raise Fail(f"could not create the InfluxDB token ({code}).")
    save_settings(INFLUX_TOKEN_ID=auth["id"], INFLUX_TOKEN=auth["token"], INFLUX_TOKEN_ENV=slug)
    return org["name"], auth["token"], created, True


def cmd_setup_environment(data):
    name = " ".join(str(data.get("name", "")).split())
    slug = slugify(name)
    if not name or not SLUG_RE.match(slug):
        raise Fail("Enter your full name (letters, digits and spaces; it becomes the environment name, max 30 characters).")
    email = str(data.get("obux_email", "")).strip()
    if email and not EMAIL_RE.match(email):
        raise Fail("The OBUX email address isn't valid.")
    s = settings()
    token, repo = need_token(s), s["BENCHMARKLE_REPO"]
    pub = public_address()
    if pub.get("PUBLIC_SOURCE", "ip") == "ip":
        raise Fail("The appliance has no public address yet. GitHub's runners and the Azure test VMs write to its "
                   "InfluxDB over the internet: set Maintenance > Public host name (or get a Let's Encrypt certificate) first.")
    steps = []
    org, influx_token, created, new = ensure_influx_token(slug)
    if created:
        steps.append(f"created InfluxDB bucket(s): {', '.join(created)}")
    steps.append(("created" if new else "reused") + " the InfluxDB token for this environment (read/write Tests, Performance, OBUX)")

    code, _ = github("PUT", f"/repos/{repo}/environments/{urllib.parse.quote(slug)}", token, {})
    if code not in (200, 201):
        raise Fail(f"could not create the GitHub environment '{slug}' ({code}).")
    steps.append(f"GitHub environment '{slug}' ready")
    set_secret(repo, slug, "INFLUXDB_TOKEN", influx_token)
    steps.append("secret INFLUXDB_TOKEN set")
    key = read_env(CREDENTIALS_FILE).get("SAVED_ANTHROPIC_API_KEY")
    if key:
        set_secret(repo, slug, "ANTHROPIC_API_KEY", key)
        steps.append("secret ANTHROPIC_API_KEY set")
    else:
        steps.append("no Anthropic API key on the appliance: the analysis will produce statistics only (add one and run this again)")
    variables = {"INFLUX_URL": pub["PUBLIC_BASE"], "INFLUX_ORG": org}
    if email:
        variables["OBUX_EMAIL"] = email
    for var, value in variables.items():
        set_variable(repo, slug, token, var, value)
        steps.append(f"variable {var} = {value}")
    save_settings(BENCHMARKLE_NAME=name, BENCHMARKLE_ENV=slug, OBUX_EMAIL=email or None,
                  BENCHMARKLE_SETUP_UTC=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
    if not pub.get("PUBLIC_TLS_VERIFY") == "true":
        steps.append(f"note: make sure {pub['PUBLIC_BASE']} has a trusted certificate (Let's Encrypt here or on your reverse proxy): runners and test VMs verify it")
    return {"ok": True, "slug": slug, "message": f"Environment '{slug}' is ready in {repo}. Next: Azure setup.",
            "output": "\n".join(f"- {line}" for line in steps)}


def cmd_azure_login(data):
    tenant = str(data.get("tenant", "")).strip()
    if tenant and not TENANT_RE.match(tenant):
        raise Fail("The tenant must be a tenant ID or a domain such as contoso.onmicrosoft.com.")
    if not os.path.exists("/usr/bin/az"):
        raise Fail("The Azure CLI isn't installed yet: run Maintenance > Run Full Appliance Update.")
    argv = ["az", "login", "--use-device-code", "--output", "none"] + (["--tenant", tenant] if tenant else [])
    start_job("azure-login", argv, {"AZURE_CONFIG_DIR": AZURE_CONFIG_DIR, "AZURE_CORE_LOGIN_EXPERIENCE_V2": "off",
                                    "AZURE_CORE_COLLECT_TELEMETRY": "false"})
    return {"ok": True, "message": "Azure sign-in started: the code appears in a few seconds."}


def cmd_azure_cancel(_):
    for unit in JOBS.values():
        subprocess.run(["systemctl", "stop", unit], capture_output=True)
    return {"ok": True, "message": "Stopped."}


def cmd_azure_subscriptions(_):
    r = az("account", "list", "--query", "[?state=='Enabled'].{id:id,name:name,tenantId:tenantId,isDefault:isDefault}", "-o", "json")
    if r.returncode != 0:
        raise Fail("Not signed in to Azure.")
    return {"ok": True, "subscriptions": json.loads(r.stdout or "[]")}


def cmd_azure_setup(data):
    s = settings()
    token, repo = need_token(s), s["BENCHMARKLE_REPO"]
    slug, name = need_environment(s), s.get("BENCHMARKLE_NAME", "")
    sub = str(data.get("subscription", "")).strip()
    location = str(data.get("location", "westeurope")).strip().lower() or "westeurope"
    if not UUID_RE.match(sub):
        raise Fail("Pick a subscription.")
    if not LOCATION_RE.match(location):
        raise Fail("The location must be an Azure region name such as westeurope.")
    for tool in ("pwsh", "az", "gh"):
        if subprocess.run(["which", tool], capture_output=True).returncode != 0:
            raise Fail(f"{tool} isn't installed yet: run Maintenance > Run Full Appliance Update.")
    r = az("account", "set", "--subscription", sub)
    if r.returncode != 0:
        raise Fail("Not signed in to Azure, or the subscription isn't available to you.")
    # A fresh copy of the repository for Setup.ps1 (small, shallow).
    subprocess.run(["rm", "-rf", "--one-file-system", CLONE_DIR], capture_output=True)
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    clone = subprocess.run(["gh", "repo", "clone", repo, CLONE_DIR, "--", "--depth", "1", "--branch", s["BENCHMARKLE_REF"], "-q"],
                           capture_output=True, text=True, env=gh_env(), timeout=120)
    if clone.returncode != 0:
        raise Fail(f"could not download {repo}: {clone.stderr.strip()[:200]}")
    argv = ["pwsh", "-NoProfile", "-NonInteractive", "-File", os.path.join(CLONE_DIR, "scripts", "Setup.ps1"),
            "-Name", name, "-Repo", repo, "-Location", location]
    env = {"GH_TOKEN": token, "GH_CONFIG_DIR": GH_CONFIG_DIR, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1",
           "AZURE_CONFIG_DIR": AZURE_CONFIG_DIR, "AZURE_CORE_LOGIN_EXPERIENCE_V2": "off", "AZURE_CORE_ONLY_SHOW_ERRORS": "true"}
    start_job("azure-setup", argv, env, cwd=CLONE_DIR)
    save_settings(AZURE_SUBSCRIPTION=sub, AZURE_LOCATION=location)
    return {"ok": True, "message": f"Setup.ps1 started for '{slug}' in subscription {sub}: follow it in Activity (a few minutes)."}


def research_files(s, token):
    repo, ref = s["BENCHMARKLE_REPO"], s["BENCHMARKLE_REF"]
    code, listing = github("GET", f"/repos/{repo}/contents/research?ref={urllib.parse.quote(ref)}", token)
    if code != 200 or not isinstance(listing, list):
        raise Fail(f"could not list research files in {repo} ({code}).")
    files = []
    for item in listing:
        path = item.get("path", "")
        if not CONFIG_PATH_RE.match(path) or path.endswith("config.schema.json"):
            continue
        code, raw = github("GET", f"/repos/{repo}/contents/{path}?ref={urllib.parse.quote(ref)}", token, raw=True)
        entry = {"config": path, "title": path, "scenarios": 0, "vms": 0}
        try:
            cfg = raw if isinstance(raw, dict) else json.loads(raw)  # http() already parses JSON bodies
            defaults = cfg.get("defaults", {})
            entry.update(id=cfg["research"].get("id", ""), title=cfg["research"].get("title", path),
                         description=cfg["research"].get("description", ""),
                         scenarios=len(cfg.get("scenarios", [])),
                         vms=sum(int(sc.get("vm_count", defaults.get("vm_count", 1))) for sc in cfg.get("scenarios", [])))
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
        files.append(entry)
    return files


def cmd_research_list(_):
    s = settings()
    return {"ok": True, "research": research_files(s, need_token(s)), "repo": s["BENCHMARKLE_REPO"], "ref": s["BENCHMARKLE_REF"]}


def recent_runs(s, token, slug, limit=10):
    code, data = github("GET", f"/repos/{s['BENCHMARKLE_REPO']}/actions/workflows/{WORKFLOW}/runs?per_page=50", token)
    if code != 200:
        raise Fail(f"could not list workflow runs ({code}).")
    runs = [r for r in data.get("workflow_runs", []) if f"({slug})" in (r.get("display_title") or "")]
    return [{"id": r["id"], "title": r.get("display_title"), "status": r.get("status"), "conclusion": r.get("conclusion"),
             "created": r.get("created_at"), "url": r.get("html_url")} for r in runs[:limit]]


def dispatch_research(s, token, ref, slug, config, validate_only, analyse):
    """Start the Research workflow on a branch and return its run (or None if it doesn't show up within 30 s)."""
    started = time.time()
    code, body = github("POST", f"/repos/{s['BENCHMARKLE_REPO']}/actions/workflows/{WORKFLOW}/dispatches", token,
                        {"ref": ref,
                         "inputs": {"environment": slug, "config": config,
                                    "validate_only": str(validate_only).lower(), "analyse": str(analyse).lower()}})
    if code not in (200, 204):
        msg = body.get("message", "") if isinstance(body, dict) else ""
        raise Fail(f"GitHub didn't start the workflow ({code}) {msg}".strip())
    for _ in range(10):
        time.sleep(3)
        for r in recent_runs(s, token, slug, limit=5):
            created = datetime.strptime(r["created"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            if config in (r["title"] or "") and created >= started - 10:
                return r
    return None


def cmd_run_research(data):
    s = settings()
    token, slug = need_token(s), need_environment(s)
    config = str(data.get("config", ""))
    if not CONFIG_PATH_RE.match(config):
        raise Fail("Pick a research file.")
    if config not in {f["config"] for f in research_files(s, token)}:
        raise Fail(f"{config} isn't in the repository.")
    validate_only = bool(data.get("validate_only"))
    analyse = bool(data.get("analyse", True))
    if not validate_only:
        missing = environment_missing(s, token, slug)
        if missing is None:
            raise Fail(f"could not read the variables and secrets of environment '{slug}' on GitHub.")
        if missing["environment"]:
            raise Fail(f"Environment '{slug}' lacks {', '.join(missing['environment'])}: "
                       "run Testing > 1. Your environment (Set up environment) again. Validate only works without them.")
        if missing["azure"]:
            raise Fail(f"Environment '{slug}' has no Azure settings yet ({', '.join(missing['azure'])}): "
                       "finish Testing > 2. Azure (sign in, pick the subscription, Run Setup.ps1) first. "
                       "Validate only works without them.")
    run = dispatch_research(s, token, s["BENCHMARKLE_REF"], slug, config, validate_only, analyse)
    what = "Validation" if validate_only else "Research"
    if run:
        return {"ok": True, "run": run, "message": f"{what} started: {run['url']}"}
    return {"ok": True, "message": f"{what} requested; it will show up under Recent runs shortly."}


def cmd_run_progress(data):
    """One of your environment's runs, job by job, for the Activity panel."""
    s = settings()
    token, slug = need_token(s), need_environment(s)
    run_id = str(data.get("id", ""))
    if not run_id.isdigit():
        raise Fail("No run id.")
    base = f"/repos/{s['BENCHMARKLE_REPO']}/actions/runs/{run_id}"
    code, run = github("GET", base, token)
    if code != 200 or f"({slug})" not in (run.get("display_title") or ""):
        raise Fail(f"Run {run_id} isn't one of environment '{slug}'.")
    code, body = github("GET", f"{base}/jobs?per_page=100", token)
    jobs = []
    for j in (body.get("jobs", []) if code == 200 else []):
        steps = j.get("steps") or []
        current = next((st.get("name") for st in steps if st.get("status") == "in_progress"), "")
        jobs.append({"name": j.get("name"), "status": j.get("status"), "conclusion": j.get("conclusion"),
                     "step": current, "steps_done": sum(1 for st in steps if st.get("status") == "completed"),
                     "steps": len(steps), "url": j.get("html_url")})
    return {"ok": True, "run": {"id": run["id"], "title": run.get("display_title"), "status": run.get("status"),
                                "conclusion": run.get("conclusion"), "url": run.get("html_url")}, "jobs": jobs}

# ----------------------------------------------------------------------------- Research Builder

def parse_catalogue(text):
    """Templates from docs/test-scenario-catalogue.md: the base file, then for every "### n.n Title <status>"
    its question, JSON fragment (laid over the base) and caveats; plus the "Not possible yet" table."""
    base_m = re.search(r"^## The base file\s*$.*?```json\s*\n(.*?)\n```", text, re.S | re.M)
    if not base_m:
        raise ValueError("no base file")
    base = json.loads(base_m.group(1))
    templates, category, not_possible = [], "", []
    sections = re.split(r"^(#{2,3} .*)$", text, flags=re.M)
    for i in range(1, len(sections), 2):
        heading, body = sections[i].strip(), sections[i + 1]
        m2 = re.match(r"^## (\d+)\.\s+(.*)$", heading)
        if m2:
            category = m2.group(2).strip()
            if category.lower().startswith("not possible"):
                for row in re.findall(r"^\|([^|\n]+)\|", body, re.M):
                    cell = row.strip()
                    if cell and not set(cell) <= set("-: ") and cell.lower() != "test type":
                        not_possible.append(cell)
            continue
        m3 = re.match(r"^### (\d+\.\d+)\s+(.*?)\s*(✅|⚠️|⚠|❌)?\s*$", heading)
        if not m3:
            continue
        q = re.search(r"^\*([^*\n][^*]*?)\*", body, re.M)
        block = re.search(r"```json\s*\n(.*?)\n```", body, re.S)
        caveats = [re.sub(r"\s+", " ", b).strip() for b in re.findall(r"^\* (.*(?:\n  .*)*)", body, re.M)]
        entry = {"number": m3.group(1), "title": m3.group(2).strip(), "category": category,
                 "status": {"✅": "ok", "⚠️": "warn", "⚠": "warn", "❌": "no"}.get(m3.group(3) or "", "ok"),
                 "question": q.group(1).strip() if q else "", "caveats": caveats, "file": None}
        if block:
            try:
                fragment = json.loads(block.group(1))
                merged = json.loads(json.dumps(base))
                for key in ("research", "scenarios", "execution", "influx"):
                    if key in fragment:
                        merged[key] = fragment[key]
                for key, value in (fragment.get("defaults") or {}).items():
                    if key == "obux" and isinstance(value, dict):
                        merged["defaults"]["obux"] = {**merged["defaults"].get("obux", {}), **value}
                    else:
                        merged["defaults"][key] = value
                entry["file"] = merged
            except (ValueError, KeyError, TypeError, AttributeError):
                entry["file"] = None
        templates.append(entry)
    return {"base": base, "templates": templates, "not_possible": not_possible}


def repo_text(s, token, path, ref=None):
    code, raw = github("GET", f"/repos/{s['BENCHMARKLE_REPO']}/contents/{path}?ref={urllib.parse.quote(ref or s['BENCHMARKLE_REF'])}",
                       token, raw=True)
    if code != 200:
        return None
    return raw.decode("utf-8") if isinstance(raw, bytes) else json.dumps(raw)


def repo_file_sha(s, token, path, ref):
    code, body = github("GET", f"/repos/{s['BENCHMARKLE_REPO']}/contents/{path}?ref={urllib.parse.quote(ref)}", token)
    return body.get("sha") if code == 200 and isinstance(body, dict) else None


def my_research_prs(s, token):
    """Open pull requests by the token's user from research/* branches of the repository, with their research file."""
    repo, login = s["BENCHMARKLE_REPO"], s.get("GITHUB_LOGIN", "")
    code, pulls = github("GET", f"/repos/{repo}/pulls?state=open&per_page=100", token)
    prs = []
    for pr in (pulls if code == 200 and isinstance(pulls, list) else []):
        head = pr.get("head") or {}
        if (pr.get("user") or {}).get("login") != login or not BRANCH_RE.match(head.get("ref", "")) \
                or (head.get("repo") or {}).get("full_name") != repo:
            continue
        fcode, files = github("GET", f"/repos/{repo}/pulls/{pr['number']}/files?per_page=50", token)
        paths = [f.get("filename") for f in (files if fcode == 200 and isinstance(files, list) else [])
                 if CONFIG_PATH_RE.match(f.get("filename") or "") and f.get("status") != "removed"
                 and not f.get("filename", "").endswith("config.schema.json")]
        if paths:
            prs.append({"number": pr["number"], "title": pr.get("title"), "branch": head["ref"], "url": pr.get("html_url"),
                        "path": paths[0]})
    return prs


def pr_state(s, token, number):
    """Where a research pull request stands: open and waiting for approval, approved, changes requested, merged or closed."""
    repo = s["BENCHMARKLE_REPO"]
    code, pr = github("GET", f"/repos/{repo}/pulls/{number}", token)
    if code != 200 or not isinstance(pr, dict):
        raise Fail(f"could not read pull request #{number} ({code}).")
    latest = {}
    rcode, reviews = github("GET", f"/repos/{repo}/pulls/{number}/reviews?per_page=100", token)
    for review in (reviews if rcode == 200 and isinstance(reviews, list) else []):
        who, state = (review.get("user") or {}).get("login"), review.get("state")
        if who and state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[who] = state
    approved = sorted(w for w, st in latest.items() if st == "APPROVED")
    changes = sorted(w for w, st in latest.items() if st == "CHANGES_REQUESTED")
    if pr.get("merged_at"):
        state, text = "merged", "Merged: the research is on main and can be run."
    elif pr.get("state") == "closed":
        state, text = "closed", "Closed without merging."
    elif changes:
        state, text = "changes", f"Changes requested by {', '.join(changes)}: update the research and submit again."
    elif approved:
        state, text = "approved", f"Approved by {', '.join(approved)}: ready to be merged by a maintainer."
    else:
        waiting = [r.get("login") for r in pr.get("requested_reviewers") or [] if r.get("login")]
        state = "review"
        text = "Waiting for approval: a maintainer has to review and approve the pull request before it's merged" + \
               (f" (requested: {', '.join(waiting)})." if waiting else ".")
    return {"number": pr["number"], "title": pr.get("title"), "url": pr.get("html_url"), "branch": (pr.get("head") or {}).get("ref"),
            "state": state, "text": text, "draft": bool(pr.get("draft")), "updated": pr.get("updated_at")}


def cmd_pr_status(data):
    s = settings()
    token = need_token(s)
    number = str(data.get("number", ""))
    if not number.isdigit():
        raise Fail("No pull request number.")
    return {"ok": True, "pr": pr_state(s, token, int(number))}


def cmd_research_prs(_):
    """The user's research pull requests (open, plus those closed or merged in the last 30 days) with their review state."""
    s = settings()
    token = s.get("GITHUB_TOKEN")
    login = s.get("GITHUB_LOGIN", "")
    if not token or not login:
        return {"ok": True, "prs": []}
    repo = s["BENCHMARKLE_REPO"]
    code, pulls = github("GET", f"/repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page=50", token)
    cutoff = time.time() - 30 * 86400
    out = []
    for pr in (pulls if code == 200 and isinstance(pulls, list) else []):
        if (pr.get("user") or {}).get("login") != login or not BRANCH_RE.match((pr.get("head") or {}).get("ref", "")):
            continue
        updated = datetime.strptime(pr["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
        if pr.get("state") != "open" and updated < cutoff:
            continue
        out.append(pr_state(s, token, pr["number"]))
        if len(out) >= 10:
            break
    return {"ok": True, "prs": out}


def cmd_builder_context(_):
    s = settings()
    token = need_token(s)
    schema_text = repo_text(s, token, SCHEMA_PATH)
    try:
        schema = json.loads(schema_text) if schema_text else None
    except ValueError:
        schema = None
    catalogue, catalogue_error = None, ""
    text = repo_text(s, token, CATALOGUE_PATH)
    if text is None:
        catalogue_error = f"{CATALOGUE_PATH} isn't in the repository."
    else:
        try:
            catalogue = parse_catalogue(text)
        except (ValueError, KeyError, TypeError) as err:
            catalogue_error = f"could not read the catalogue ({err}); start blank or from an existing file."
    account = None
    if subprocess.run(["which", "az"], capture_output=True).returncode == 0:
        r = az("account", "show", "-o", "json", timeout=30)
        if r.returncode == 0:
            a = json.loads(r.stdout)
            account = {"user": a.get("user", {}).get("name"), "subscription": a.get("name"), "subscription_id": a.get("id")}
    repo, ref = s["BENCHMARKLE_REPO"], s["BENCHMARKLE_REF"]
    key = read_env(CREDENTIALS_FILE).get("SAVED_ANTHROPIC_API_KEY", "")
    sdk = os.path.exists(CLAUDE_HELPER) and subprocess.run([CLAUDE_PYTHON, "-c", "import anthropic"], capture_output=True).returncode == 0 \
        if os.path.exists(CLAUDE_PYTHON) else False
    claude = {"available": bool(key) and sdk, "key": bool(key), "sdk": sdk}
    return {"ok": True, "repo": repo, "ref": ref, "login": s.get("GITHUB_LOGIN", ""), "claude": claude,
            "environment": s.get("BENCHMARKLE_ENV", ""), "schema": schema, "schema_error": "" if schema else f"could not read {SCHEMA_PATH}.",
            "research": research_files(s, token), "catalogue": catalogue, "catalogue_error": catalogue_error,
            "prs": my_research_prs(s, token), "builtin_defaults": BUILTIN_DEFAULTS, "default_execution": DEFAULT_EXECUTION,
            "influx_placeholder": INFLUX_PLACEHOLDER, "azure": account, "locations": azure_locations() if account else [],
            "docs": {name: f"https://github.com/{repo}/blob/{urllib.parse.quote(ref)}/docs/{name}.md"
                     for name in ("designing-a-research", "test-scenario-catalogue", "framework-limits")}}


def run_claude(request, key):
    """One request to the Claude helper (its own Python with the Anthropic SDK); the key goes in its environment."""
    env = {"PATH": "/usr/bin:/bin", "ANTHROPIC_API_KEY": key, "HOME": STATE_DIR}
    try:
        r = subprocess.run([CLAUDE_PYTHON, CLAUDE_HELPER], input=json.dumps(request), capture_output=True, text=True,
                           env=env, timeout=600)
    except subprocess.TimeoutExpired:
        raise Fail("Claude took too long to answer: try again, or ask for a smaller research.")
    try:
        out = json.loads(r.stdout)
    except ValueError:
        raise Fail(f"The Claude helper failed: {(r.stderr or r.stdout).strip()[-300:]}")
    if not out.get("ok"):
        raise Fail(out.get("message") or "Claude couldn't design the research.")
    return out


def cmd_claude_research(data):
    """Ask Claude to design a research from a description, using benchmarkle's own guides; then check the result
    with the builder's rules and let Claude repair it once if needed."""
    s = settings()
    token = need_token(s)
    key = read_env(CREDENTIALS_FILE).get("SAVED_ANTHROPIC_API_KEY", "")
    if not key:
        raise Fail("Save an Anthropic API key first (Testing > Anthropic API key).")
    if not os.path.exists(CLAUDE_PYTHON):
        raise Fail("The Anthropic SDK isn't installed yet: run Maintenance > Run Full Appliance Update.")
    prompt = str(data.get("prompt", "")).strip()
    if len(prompt) < 10:
        raise Fail("Describe what you want to test (a sentence or two).")
    if len(prompt) > 8000:
        raise Fail("The description is too long (8000 characters at most).")
    current = data.get("current") if isinstance(data.get("current"), dict) else None
    docs = {}
    for path in GUIDE_PATHS:
        text = repo_text(s, token, path)
        if text is None:
            raise Fail(f"could not read {path} from the repository.")
        docs[path.rsplit("/", 1)[-1]] = text
    schema = json.loads(docs["config.schema.json"])
    context = {"existing_ids": [r.get("id") for r in research_files(s, token) if r.get("id")],
               "locations": [l.get("display") for l in azure_locations()],
               "azure_subscription": ""}
    out = run_claude({"mode": "design", "prompt": prompt, "docs": docs, "context": context, "current": current}, key)
    usage = [out.get("usage") or {}]
    problems = blocking_problems(out["research"], schema)
    if out["research"].get("research", {}).get("id") in context["existing_ids"]:
        problems.append(f"research.id {out['research']['research']['id']} is already used")
    repaired = False
    if problems:
        fixed = run_claude({"mode": "repair", "prompt": prompt, "docs": docs, "context": context,
                            "current": out["research"], "problems": problems}, key)
        usage.append(fixed.get("usage") or {})
        fixed_problems = blocking_problems(fixed["research"], schema)
        if len(fixed_problems) < len(problems):
            out["research"], out["caveats"], problems, repaired = fixed["research"], fixed["caveats"] or out["caveats"], fixed_problems, True
            out["explanation"] = fixed.get("explanation") or out["explanation"]
    return {"ok": True, "research": out["research"], "explanation": out.get("explanation", ""), "caveats": out.get("caveats", []),
            "problems": problems, "repaired": repaired, "usage": usage,
            "message": "Claude designed the research." + (" It needed one repair." if repaired else "")
                       + (f" {len(problems)} problem(s) left to fix in the builder." if problems else "")}


def cmd_research_file(data):
    s = settings()
    token = need_token(s)
    path, branch = str(data.get("path", "")), str(data.get("branch", "") or "")
    if not CONFIG_PATH_RE.match(path) or path.endswith("config.schema.json"):
        raise Fail("Pick a research file.")
    if branch and not BRANCH_RE.match(branch):
        raise Fail("That isn't a research branch.")
    text = repo_text(s, token, path, branch or None)
    if text is None:
        raise Fail(f"{path} isn't on {branch or s['BENCHMARKLE_REF']}.")
    try:
        return {"ok": True, "path": path, "branch": branch, "file": json.loads(text)}
    except ValueError:
        raise Fail(f"{path} isn't valid JSON.")


# --- checks shared with the page (the page has the full set; these are the ones that block a submit)

def schema_errors(schema, value, node=None, path="", root=None):
    """A small JSON-schema check covering what config.schema.json uses."""
    root = root if root is not None else schema
    node = schema if node is None else node
    if "$ref" in node:
        target = root
        for part in node["$ref"].lstrip("#/").split("/"):
            target = target[part]
        return schema_errors(schema, value, target, path, root)
    errors = []
    for sub in node.get("allOf", []):
        errors += schema_errors(schema, value, sub, path, root)
    t = node.get("type")
    where = path or "/"
    if t == "object" or "properties" in node or "required" in node:
        if not isinstance(value, dict):
            return errors + [f"{where}: must be an object"]
        for key in node.get("required", []):
            if key not in value:
                errors.append(f"{where}: {key} is required")
        props = node.get("properties", {})
        for key, sub in value.items():
            if key in props:
                errors += schema_errors(schema, sub, props[key], f"{path}/{key}", root)
            elif node.get("additionalProperties") is False:
                # allOf branches (scenario = settings + required name) see only their own properties.
                if not any(key in (b.get("properties") or {}) or "$ref" in b for b in node.get("allOf", [])):
                    errors.append(f"{where}: unknown key {key}")
    elif t == "array":
        if not isinstance(value, list):
            return errors + [f"{where}: must be a list"]
        if len(value) < node.get("minItems", 0):
            errors.append(f"{where}: needs at least {node['minItems']} item(s)")
        for i, item in enumerate(value):
            errors += schema_errors(schema, item, node.get("items", {}), f"{path}/{i}", root)
    elif t == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            return errors + [f"{where}: must be a whole number"]
    elif t == "string":
        if not isinstance(value, str):
            return errors + [f"{where}: must be text"]
        if len(value) < node.get("minLength", 0) or len(value) > node.get("maxLength", 10 ** 6):
            errors.append(f"{where}: length must be {node.get('minLength', 0)}-{node.get('maxLength', '...')}")
        if "pattern" in node and not re.search(node["pattern"], value):
            errors.append(f"{where}: doesn't match {node['pattern']}")
    if "enum" in node and value not in node["enum"]:
        errors.append(f"{where}: must be one of {', '.join(map(str, node['enum']))}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in node and value < node["minimum"]:
            errors.append(f"{where}: at least {node['minimum']}")
        if "maximum" in node and value > node["maximum"]:
            errors.append(f"{where}: at most {node['maximum']}")
    return errors


def effective_scenarios(cfg):
    out = []
    defaults = cfg.get("defaults") or {}
    for sc in cfg.get("scenarios") or []:
        eff = {**BUILTIN_DEFAULTS, **{k: v for k, v in defaults.items() if k not in ("name", "obux")},
               **{k: v for k, v in sc.items() if k != "obux"}}
        eff["obux"] = {**BUILTIN_DEFAULTS["obux"], **(defaults.get("obux") or {}), **(sc.get("obux") or {})}
        out.append(eff)
    return out


def blocking_problems(cfg, schema):
    problems = schema_errors(schema, cfg) if schema else []
    scenarios = effective_scenarios(cfg) if isinstance(cfg.get("scenarios"), list) else []
    names = [sc.get("name") for sc in scenarios]
    if len(names) != len(set(names)):
        problems.append("scenario names must be unique")
    if len(scenarios) < 2:
        problems.append("at least 2 scenarios: the analysis compares with a baseline (use an A/A pair for one setup)")
    counts = [sc.get("vm_count", 1) for sc in scenarios if isinstance(sc.get("vm_count", 1), int)]
    failed = (cfg.get("execution") or {}).get("max_failed_vms", DEFAULT_EXECUTION["max_failed_vms"])
    if counts and isinstance(failed, int) and failed >= min(counts):
        problems.append(f"execution.max_failed_vms ({failed}) must be below the smallest vm_count ({min(counts)})")
    for sc in scenarios:
        if sc.get("os_disk_placement", "None") != "None" and (sc.get("os_disk_type") != "Standard_LRS" or sc.get("os_disk_caching") != "ReadOnly"):
            problems.append(f"scenario {sc.get('name')}: an ephemeral OS disk needs os_disk_type Standard_LRS and os_disk_caching ReadOnly")
        if sc.get("os_disk_type") == "PremiumV2_LRS":
            problems.append(f"scenario {sc.get('name')}: PremiumV2_LRS can't be an OS disk")
    text = json.dumps(cfg)
    if re.search(r"github_pat_|ghp_[A-Za-z0-9]{20}|sk-ant-|-----BEGIN", text):
        problems.append("the file looks like it contains a secret")
    return problems


def azure_locations():
    """Physical Azure regions of the signed-in account ({display, name, geo}), kept for a week; [] when not signed in."""
    cache = os.path.join(STATE_DIR, "locations.json")
    try:
        if time.time() - os.path.getmtime(cache) < 7 * 86400:
            return json.load(open(cache, encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if subprocess.run(["which", "az"], capture_output=True).returncode != 0:
        return []
    try:
        r = az("account", "list-locations", "--query",
               "[?metadata.regionType=='Physical'].{name:name, display:displayName, geo:metadata.geographyGroup}",
               "-o", "json", timeout=60)
    except subprocess.TimeoutExpired:
        return []
    if r.returncode != 0:
        return []
    try:
        locations = sorted(json.loads(r.stdout), key=lambda x: (x.get("geo") or "", x.get("display") or ""))
    except ValueError:
        return []
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    with open(cache, "w", encoding="utf-8") as fh:
        json.dump(locations, fh)
    return locations


def vm_sizes(sub_id, loc):
    """The VM sizes Azure offers a subscription in a region, compact: {name_lower: {...}}.

    One Resource SKUs API call (a few seconds; "az vm list-skus" filters the same list client-side and takes
    minutes), kept for a day in the state directory because sizes and restrictions rarely change."""
    cache = os.path.join(STATE_DIR, f"vm-sizes-{sub_id}-{loc}.json")
    try:
        if time.time() - os.path.getmtime(cache) < 86400:
            return json.load(open(cache, encoding="utf-8"))
    except (OSError, ValueError):
        pass
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    raw = cache + ".download"
    url = (f"https://management.azure.com/subscriptions/{sub_id}/providers/Microsoft.Compute/skus"
           f"?api-version=2021-07-01&$filter=location eq '{loc}'")
    sizes = {}
    while url:
        r = az("rest", "--method", "get", "--url", url, "--output-file", raw, timeout=300)
        if r.returncode != 0:
            raise Fail(f"could not list the VM sizes in {loc}: {(r.stderr or '').strip()[-200:]}")
        data = json.load(open(raw, encoding="utf-8"))
        for sku in data.get("value", []):
            if sku.get("resourceType") != "virtualMachines":
                continue
            caps = {c.get("name"): c.get("value") for c in sku.get("capabilities") or []}
            sizes[sku["name"].lower()] = {
                "name": sku["name"], "family": sku.get("family") or "",
                "restricted": [x.get("reasonCode") or x.get("type") for x in sku.get("restrictions") or [] if x.get("type") == "Location"],
                "vcpus": int(caps.get("vCPUs") or 0),
                "cache_gib": int(caps.get("CachedDiskBytes") or 0) / 2 ** 30,
                "resource_gib": int(caps.get("MaxResourceVolumeMB") or 0) / 1024,
                "nvme_gib": int(caps.get("NvmeDiskSizeInMiB") or 0) / 1024,
                "placements": caps.get("SupportedEphemeralOSDiskPlacements") or "",
                "generations": caps.get("HyperVGenerations") or ""}
        url = data.get("nextLink")
    try:
        os.remove(raw)
    except OSError:
        pass
    with open(cache, "w", encoding="utf-8") as fh:
        json.dump(sizes, fh)
    return sizes


def cmd_azure_check(data):
    """Read-only Azure checks for the builder: image SKUs, VM sizes (restrictions, vCPUs, local disks) and quota."""
    s = settings()
    cfg = data.get("file")
    if not isinstance(cfg, dict):
        raise Fail("No research to check.")
    r = az("account", "show", "-o", "json", timeout=30)
    if r.returncode != 0:
        raise Fail("Not signed in to Azure: sign in under Testing > 2. Azure first.")
    sub_args = ["--subscription", s["AZURE_SUBSCRIPTION"]] if UUID_RE.match(s.get("AZURE_SUBSCRIPTION", "")) else []
    account = json.loads(r.stdout)
    if sub_args:
        r2 = az("account", "show", *sub_args, "-o", "json", timeout=30)
        if r2.returncode == 0:
            account = json.loads(r2.stdout)
    scenarios = effective_scenarios(cfg)
    norm = lambda loc: re.sub(r"[^a-z0-9]", "", str(loc).lower())
    results = []
    jobs = {}

    def run_json(*args):
        try:
            res = az(*args, *sub_args, "-o", "json", timeout=240)
        except subprocess.TimeoutExpired:
            return None, ["Azure took too long to answer"]
        if res.returncode != 0:
            return None, (res.stderr or "").strip().splitlines()[-1:] or ["az failed"]
        try:
            return json.loads(res.stdout or "null"), None
        except ValueError:
            return None, ["unreadable az output"]

    def sizes_of(loc):
        try:
            return vm_sizes(account["id"], loc), None
        except (Fail, subprocess.TimeoutExpired, OSError, ValueError) as err:
            return None, [str(err) or "could not list the VM sizes"]

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as pool:
        for sc in scenarios:
            loc = norm(sc["location"])
            key = ("image", loc, sc["image_publisher"], sc["image_offer"], sc["image_sku"], sc["image_version"])
            if key not in jobs:
                if sc["image_version"] == "latest":
                    jobs[key] = pool.submit(run_json, "vm", "image", "list-skus", "-l", loc, "-p", sc["image_publisher"], "-f", sc["image_offer"])
                else:
                    jobs[key] = pool.submit(run_json, "vm", "image", "show", "-l", loc,
                                            "--urn", f"{sc['image_publisher']}:{sc['image_offer']}:{sc['image_sku']}:{sc['image_version']}")
            key = ("skus", loc)
            if key not in jobs:
                jobs[key] = pool.submit(sizes_of, loc)
            key = ("usage", loc)
            if key not in jobs:
                jobs[key] = pool.submit(run_json, "vm", "list-usage", "-l", loc)
        done = {k: f.result() for k, f in jobs.items()}

    sizes = {}
    for (kind, loc, *rest), (value, err) in done.items():
        if kind == "image":
            pub, offer, sku, version = rest
            label = f"image {offer}/{sku}" + ("" if version == "latest" else f" version {version}") + f" in {loc}"
            if err:
                results.append({"level": "fail", "text": f"{label}: not found ({err[0][:160]})"})
            elif version == "latest":
                names = [x.get("name") for x in (value or [])]
                results.append({"level": "ok", "text": f"{label}: available"} if sku in names else
                               {"level": "fail", "text": f"{label}: not offered (the offer has: {', '.join(n for n in names if n)[:200] or 'nothing'})"})
            else:
                results.append({"level": "ok", "text": f"{label}: available"})
        elif kind == "skus":
            for name in sorted({sc["vm_size"] for sc in scenarios if norm(sc["location"]) == loc}):
                if err:
                    results.append({"level": "warn", "text": f"{name} in {loc}: could not check ({err[0][:160]})"})
                    continue
                info = value.get(name.lower())
                if not info:
                    results.append({"level": "fail", "text": f"{name} in {loc}: not offered in this region"})
                    continue
                sizes[(loc, name.lower())] = info
                if info["restricted"]:
                    results.append({"level": "fail", "text": f"{name} in {loc}: restricted for this subscription ({', '.join(info['restricted'])})"})
                else:
                    results.append({"level": "ok", "text": f"{name} in {loc}: offered, {info['vcpus']} vCPUs"})

    # quota: scenarios run one at a time, so the largest scenario per family (and region) must fit
    for loc in sorted({norm(sc["location"]) for sc in scenarios}):
        usage, err = done.get(("usage", loc), (None, ["no usage data"]))
        if err:
            results.append({"level": "warn", "text": f"quota in {loc}: could not read ({err[0][:160]})"})
            continue
        by_name = {(u.get("name") or {}).get("value", "").lower(): u for u in usage or []}
        need_family, need_total = {}, 0
        for sc in scenarios:
            info = sizes.get((norm(sc["location"]), sc["vm_size"].lower()))
            if norm(sc["location"]) != loc or not info:
                continue
            need = info["vcpus"] * int(sc["vm_count"])
            need_total = max(need_total, need)
            need_family[info["family"]] = max(need_family.get(info["family"], 0), need)
        checks = [("cores", "regional vCPUs", need_total)] + [(fam, fam, n) for fam, n in need_family.items()]
        for key, label, need in checks:
            u = by_name.get(key.lower())
            if not u or not need:
                continue
            free = int(u.get("limit", 0)) - int(u.get("currentValue", 0))
            level = "ok" if need <= free else "fail"
            results.append({"level": level, "text": f"quota {label} in {loc}: largest scenario needs {need}, {free} of {u.get('limit')} free"})

    for sc in scenarios:
        placement = sc.get("os_disk_placement", "None")
        info = sizes.get((norm(sc["location"]), sc["vm_size"].lower()))
        if placement == "None" or not info:
            continue
        local = {"CacheDisk": info["cache_gib"], "ResourceDisk": info["resource_gib"], "NvmeDisk": info["nvme_gib"]}.get(placement, 0)
        label = f"scenario {sc['name']}: ephemeral {placement} on {sc['vm_size']}"
        if info["placements"] and placement not in info["placements"]:
            results.append({"level": "fail", "text": f"{label}: the size supports {info['placements'] or 'no ephemeral placement'}"})
        elif not local:
            results.append({"level": "warn", "text": f"{label}: Azure doesn't report the local disk size; Azure checks it at deploy time"})
        elif sc["os_disk_size_gb"] > local:
            results.append({"level": "fail", "text": f"{label}: {sc['os_disk_size_gb']} GB doesn't fit the {local:.0f} GiB local disk"})
        else:
            results.append({"level": "ok", "text": f"{label}: {sc['os_disk_size_gb']} GB fits the {local:.0f} GiB local disk"})
    return {"ok": True, "subscription": account.get("name"), "subscription_id": account.get("id"), "results": results,
            "sizes": {f"{k[0]}|{k[1]}": v for k, v in sizes.items()}}


def cmd_submit_research(data):
    """Branch, commit and pull request for a research file from the builder; then validate it on the branch."""
    s = settings()
    token = need_token(s)
    repo, login = s["BENCHMARKLE_REPO"], s.get("GITHUB_LOGIN", "")
    cfg, mode = data.get("file"), str(data.get("mode", "new"))
    if not isinstance(cfg, dict) or mode not in ("new", "edit", "update"):
        raise Fail("Nothing to submit.")
    schema_text = repo_text(s, token, SCHEMA_PATH)
    schema = json.loads(schema_text) if schema_text else None
    problems = blocking_problems(cfg, schema)
    if problems:
        raise Fail("The research isn't ready: " + "; ".join(problems[:5]))
    rid, title = cfg["research"]["id"], cfg["research"]["title"]

    def perm(code, what):
        if code in (401, 403, 404):
            raise Fail(f"GitHub refused {what} ({code}). Edit your token: add Contents and Pull requests "
                       "read and write for the benchmarkle repository.")
        raise Fail(f"GitHub refused {what} ({code}).")

    code, info = github("GET", f"/repos/{repo}", token)
    if code != 200:
        perm(code, "reading the repository")
    base = info.get("default_branch") or "main"

    def branch_exists(name):
        return github("GET", f"/repos/{repo}/git/ref/heads/{name}", token)[0] == 200

    pr = None
    if mode == "update":
        branch, path = str(data.get("branch", "")), str(data.get("path", ""))
        if not BRANCH_RE.match(branch) or not CONFIG_PATH_RE.match(path):
            raise Fail("Pick one of your open pull requests.")
        pr = next((p for p in my_research_prs(s, token) if p["branch"] == branch), None)
        if not pr:
            raise Fail(f"{branch} has no open pull request of yours: submit it as a new research or a dated edit.")
        sha = repo_file_sha(s, token, path, branch)
    else:
        if mode == "new":
            path = f"research/{rid}.json"
            if repo_file_sha(s, token, path, base):
                raise Fail(f"{path} already exists on {base}: edit it instead, or pick another id.")
            branch = f"research/{rid}"
            if branch_exists(branch):
                mine = next((p for p in my_research_prs(s, token) if p["branch"] == branch), None)
                raise Fail(f"You already have pull request #{mine['number']} for {rid}: continue it from Start > Continue my open PR."
                           if mine else f"The branch {branch} already exists: pick another id.")
            sha = None
        else:
            path = str(data.get("path", ""))
            if not CONFIG_PATH_RE.match(path):
                raise Fail("Pick the research file to edit.")
            sha = repo_file_sha(s, token, path, base)
            if not sha:
                raise Fail(f"{path} isn't on {base}.")
            stem = f"research/{rid}-{datetime.now(timezone.utc).strftime('%Y%m%d')}"
            branch, n = stem, 2
            while branch_exists(branch):
                branch, n = f"{stem}-{n}", n + 1
        code, ref = github("GET", f"/repos/{repo}/git/ref/heads/{base}", token)
        if code != 200:
            perm(code, f"reading {base}")
        code, _ = github("POST", f"/repos/{repo}/git/refs", token, {"ref": f"refs/heads/{branch}", "sha": ref["object"]["sha"]})
        if code != 201:
            perm(code, f"creating the branch {branch}")

    content = (json.dumps(cfg, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    message = {"new": f"Research: {title}", "edit": f"Update research {rid}", "update": f"Research {rid}: update from the Research Builder"}[mode]
    body = {"message": message, "branch": branch, "content": base64.b64encode(content).decode()}
    if sha:
        body["sha"] = sha
    code, put = github("PUT", f"/repos/{repo}/contents/{path}", token, body)
    if code not in (200, 201):
        perm(code, f"committing {path}")
    steps = [f"branch {branch}", f"committed {path}"]

    if mode == "update":
        github("POST", f"/repos/{repo}/issues/{pr['number']}/comments", token,
               {"body": "Updated from the GO-EUC appliance's Research Builder."})
        steps.append(f"updated PR #{pr['number']}")
    else:
        pr_title = str(data.get("pr_title") or f"Research: {title}")[:200]
        pr_body = str(data.get("pr_body") or "")[:60000]
        code, created = github("POST", f"/repos/{repo}/pulls", token, {"title": pr_title, "head": branch, "base": base, "body": pr_body})
        if code != 201:
            perm(code, "opening the pull request")
        pr = {"number": created["number"], "url": created.get("html_url"), "branch": branch, "path": path, "title": pr_title}
        steps.append(f"opened PR #{pr['number']}")

    run, note = None, ""
    if data.get("validate", True):
        slug = s.get("BENCHMARKLE_ENV")
        if not slug:
            note = " Validation skipped: set up your environment first (Testing > 1)."
        else:
            try:
                run = dispatch_research(s, token, branch, slug, path, True, False)
                steps.append("validation started" if run else "validation requested")
            except Fail as err:
                note = f" Validation didn't start: {err}"
    try:
        pr.update(pr_state(s, token, pr["number"]))
    except Fail:
        pass
    return {"ok": True, "mode": mode, "branch": branch, "path": path, "pr": pr, "run": run, "steps": steps,
            "message": f"Pull request #{pr['number']} {'updated' if mode == 'update' else 'opened'}: {pr.get('url', '')}. "
                       f"It needs a maintainer's approval before it's merged and can be run.{note}"}


def cmd_runs(_):
    s = settings()
    slug = s.get("BENCHMARKLE_ENV")
    if not (s.get("GITHUB_TOKEN") and slug):
        return {"ok": True, "runs": []}
    return {"ok": True, "runs": recent_runs(s, s["GITHUB_TOKEN"], slug)}


COMMANDS = {
    "status": cmd_status, "set-github-token": cmd_set_github_token, "clear-github-token": cmd_clear_github_token,
    "set-anthropic-key": cmd_set_anthropic_key, "clear-anthropic-key": cmd_clear_anthropic_key,
    "setup-environment": cmd_setup_environment, "azure-login": cmd_azure_login, "azure-cancel": cmd_azure_cancel,
    "azure-subscriptions": cmd_azure_subscriptions, "azure-setup": cmd_azure_setup,
    "research-list": cmd_research_list, "run-research": cmd_run_research, "runs": cmd_runs,
    "run-progress": cmd_run_progress, "builder-context": cmd_builder_context, "research-file": cmd_research_file,
    "azure-check": cmd_azure_check, "submit-research": cmd_submit_research, "pr-status": cmd_pr_status, "claude-research": cmd_claude_research,
    "research-prs": cmd_research_prs,
}


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(__doc__, file=sys.stderr)
        sys.exit(64)
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable, *sys.argv])
    raw = "" if sys.stdin.isatty() else sys.stdin.read()
    try:
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        print(json.dumps({"ok": False, "message": "Invalid JSON input."}))
        sys.exit(2)
    try:
        result = COMMANDS[sys.argv[1]](data)
    except Fail as err:
        result = {"ok": False, "message": str(err)}
    except subprocess.TimeoutExpired:
        result = {"ok": False, "message": "A step took too long; try again."}
    print(json.dumps(result))
    sys.exit(0 if result.get("ok") else 1)


if __name__ == "__main__":
    main()
