#!/usr/bin/env python3
"""GO-EUC appliance <-> GO-EUC/benchmarkle (the landing page's Testing section).

    go-euc-benchmarkle <command>            JSON in on stdin (secrets only ever arrive this way), JSON out

Commands:
    status                    tools, GitHub access, Anthropic key, environment, Azure, AWS and GCP sign-in and jobs
    set-github-token          {"token"}     check and store a GitHub token (root-only)
    clear-github-token
    set-anthropic-key         {"key"}       store the Anthropic API key (credentials.env and config.txt)
    clear-anthropic-key
    setup-environment         {"name", "obux_email"}
                                            InfluxDB bucket and token, then the person's GitHub environment
                                            with INFLUXDB_TOKEN, ANTHROPIC_API_KEY, INFLUX_URL, INFLUX_ORG, OBUX_EMAIL
    azure-login               {"tenant"}    start an Azure device sign-in (code shown by status)
    azure-cancel                            stop a pending Azure sign-in or setup
    azure-subscriptions                     subscriptions of the signed-in account
    azure-setup               {"subscription", "location"}
                                            run benchmarkle's scripts/azure/Setup.ps1 for the person (background job)
    aws-login                 {"region"}    start an AWS sign-in (aws login --remote; the URL is shown by status)
    aws-login-code            {"code"}      pass the authorization code from the browser to the waiting sign-in
    aws-cancel                              stop a pending AWS sign-in or setup
    aws-regions                             AWS regions (enabled ones when signed in, else the common ones)
    aws-setup                 {"region", "research_regions"}
                                            run benchmarkle's scripts/aws/Setup.ps1 for the person (background job)
    gcp-login                               start a Google Cloud sign-in (gcloud auth login --no-launch-browser;
                                            the URL is shown by status)
    gcp-login-code            {"code"}      pass the verification code from the browser to the waiting sign-in
    gcp-cancel                              stop a pending Google Cloud sign-in or setup
    gcp-regions                             GCP regions (the project's when signed in with one, else the known list)
    gcp-billing                             the open billing accounts the signed-in Google account can see (read-only)
    gcp-setup                 {"region", "project_id", "billing_account"}
                                            run benchmarkle's scripts/gcp/Setup.ps1 for the person (background job)
    nutanix-discover          {"endpoint", "port", "username", "password", "insecure"}
                                            Nutanix CE: log in to Prism Central (read-only) and list its clusters,
                                            subnets, storage containers and ISO images for the wizard; nothing stored
    nutanix-setup             {..discover's fields.., "cluster", "subnet", "storage_container", "isos"}
                                            run benchmarkle's scripts/nutanix/Setup.ps1 in the runner image (background
                                            job): writes the environment's Nutanix variables and secrets
    nutanix-remove                          Setup.ps1 -Teardown (the runner, images, VMs and state are kept)
    runner-setup                            build the runner image (once) and register this appliance's self-hosted
                                            runner go-euc-<environment> (labels benchmarkle, benchmarkle-<environment>)
    runner-remove                           stop and unregister the runner (the Terraform state folder is kept)
    research-list                           research files in the repository (with their cloud)
    run-research              {"config", "validate_only", "analyse"}
                                            start the Research workflow in the person's environment
    runs                                    recent Research runs of the person's environment
    run-progress              {"id"}        one of those runs, job by job (status and current step)
    builder-context                         Research Builder: per cloud schema, catalogue, defaults, account and
                                            regions; research files, your open PRs
    research-file             {"path", "branch"}   one research file (from the configured ref, or a research/* branch)
    cloud-check               {"file"}      read-only checks of a research in its cloud (Azure: images, VM sizes,
                                            quota, ephemeral disks; AWS: AMI, instance types, vCPU quota, volume;
                                            GCP: image, machine types and zones, CPU/IP/disk quota, boot disk)
    azure-check               {"file"}      alias of cloud-check
    submit-research           {"file", "mode": new|edit|update, "path", "branch", "pr_title", "pr_body", "validate"}
                                            branch + commit + pull request, then a validate-only run on the branch
    pr-status                 {"number"}    review state of a research pull request (waiting, approved, changes, merged)
    research-prs                            your research pull requests (open, or closed in the last 30 days)
    claude-research           {"prompt", "cloud", "current"}   Claude designs a research from a description, with
                                            the guides of that cloud

Runs as root (the landing page's API backend runs as root). Settings: /etc/go-euc/benchmarkle.env.
"""

import base64
import json
import os
import re
import shlex
import shutil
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
CLONE_DIR = os.path.join(STATE_DIR, "repo")  # before multi-cloud; now repo-azure / repo-aws (see fresh_clone)
GH_CONFIG_DIR = "/var/lib/go-euc/gh"
AZURE_CONFIG_DIR = "/var/lib/go-euc/azure"
# The AWS CLI's config, credentials and caches (aws login keeps its session under $HOME/.aws/login), root-only.
AWS_DIR = "/var/lib/go-euc/aws"
# The Google Cloud CLI's configuration and sign-in (CLOUDSDK_CONFIG), root-only.
GCLOUD_DIR = "/var/lib/go-euc/gcloud"
INFLUX_LOCAL = "https://127.0.0.1:8086"
GITHUB_API = "https://api.github.com"
DEFAULT_REPO = "GO-EUC/benchmarkle"
DEFAULT_REF = "main"
WORKFLOW = "research.yml"
CLOUDS = ("azure", "aws", "gcp")
CLOUD_LABELS = {"azure": "Azure", "aws": "AWS", "gcp": "GCP"}
CLOUD_NAMES = {"azure": "Azure", "aws": "AWS", "gcp": "Google Cloud"}  # in sentences and Setup card titles
# What a real run needs in the environment (benchmarkle main): step 1 writes ENV_VARS and ENV_SECRETS (both clouds),
# scripts/<cloud>/Setup.ps1 writes AZURE_VARS, AWS_VARS or GCP_VARS (a run of a research needs the variables of its
# cloud; AWS_RESEARCH_REGIONS is optional).
ENV_VARS = ("INFLUX_URL", "INFLUX_ORG")
ENV_SECRETS = ("INFLUXDB_TOKEN",)
AZURE_VARS = ("AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_SUBSCRIPTION_ID", "TF_STATE_RG", "TF_STATE_STORAGE", "TF_STATE_CONTAINER")
AWS_VARS = ("AWS_ROLE_ARN", "AWS_REGION", "TF_STATE_BUCKET")
GCP_VARS = ("GCP_PROJECT_ID", "GCP_WORKLOAD_IDENTITY_PROVIDER", "GCP_SERVICE_ACCOUNT", "GCP_STATE_BUCKET")
# Nutanix CE (on-prem): what scripts/nutanix/Setup.ps1 writes that a real run needs (the ISO variables: at least one
# OS ISO, checked by Setup itself; the storage container is optional)
NUTANIX_VARS = ("NUTANIX_ENDPOINT", "NUTANIX_PORT", "NUTANIX_INSECURE", "NUTANIX_USERNAME", "NUTANIX_CLUSTER",
                "NUTANIX_SUBNET", "NUTANIX_VIRTIO_ISO", "TF_STATE_DIR")
NUTANIX_SECRETS = ("NUTANIX_PASSWORD", "IMAGE_ADMIN_USERNAME", "IMAGE_ADMIN_PASSWORD")
CLOUD_VARS = {"azure": AZURE_VARS, "aws": AWS_VARS, "gcp": GCP_VARS, "nutanix": NUTANIX_VARS + NUTANIX_SECRETS}
CLOUD_LABELS_ALL = {"nutanix": "Nutanix"}  # hypervisors next to CLOUD_LABELS, for the availability check
RUNNER_CMD = "/usr/local/bin/go-euc-runner.sh"
RUNNER_IMAGE = "go-euc/benchmarkle-runner:latest"
TF_STATE_DIR = "/var/lib/go-euc/tfstate"
ISO_CMD = "/usr/local/bin/go-euc-iso.py"
APPLIANCE_LOGIN_FILE = "/opt/influx-grafana/appliance-login.env"  # APPLIANCE_LOGIN_USER / _PASSWORD (first boot)
NUTANIX_CHECKS = os.path.join(STATE_DIR, "nutanix-checks.json")
PC_PROVEN = "pc.2024.3"  # the Prism Central version benchmarkle's Packer plugin and Terraform provider are pinned to
PRISM_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
PRISM_NAME_RE = re.compile(r"^[^\x00-\x1f]{1,80}$")
# Installation media: wizard key -> (go-euc-iso slot, Setup.ps1 parameter)
NUTANIX_ISOS = {"ws2022": ("windows_server_2022", "IsoWs2022"), "ws2025": ("windows_server_2025", "IsoWs2025"),
                "win11": ("windows_11", "IsoWin11"), "virtio": ("nutanix_virtio", "VirtioIso")}
BUCKETS = ("Tests", "Performance", "OBUX")
JOBS = {"azure-login": "goeuc-benchmarkle-azure-login", "azure-setup": "goeuc-benchmarkle-azure-setup",
        "aws-login": "goeuc-benchmarkle-aws-login", "aws-setup": "goeuc-benchmarkle-aws-setup",
        "gcp-login": "goeuc-benchmarkle-gcp-login", "gcp-setup": "goeuc-benchmarkle-gcp-setup",
        "nutanix-setup": "goeuc-benchmarkle-nutanix-setup", "nutanix-remove": "goeuc-benchmarkle-nutanix-remove",
        "runner-setup": "goeuc-benchmarkle-runner-setup", "runner-remove": "goeuc-benchmarkle-runner-remove"}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,29}$")
CONFIG_PATH_RE = re.compile(r"^research/[A-Za-z0-9._-]+\.json$")
SCHEMA_FILE_RE = re.compile(r"^research/config(\.[A-Za-z0-9_-]+)?\.schema\.json$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")
LOCATION_RE = re.compile(r"^[a-z0-9]{2,40}$")
AWS_REGION_RE = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d+$")
GCP_REGION_RE = re.compile(r"^[a-z]+-[a-z]+[0-9]+$")
GCP_BUCKET_LOCATION_RE = re.compile(r"^([a-z]+-[a-z]+[0-9]+|eu|us|asia)$")
GCP_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
GCP_BILLING_RE = re.compile(r"^[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}$")
TENANT_RE = re.compile(r"^[A-Za-z0-9.-]{3,100}$")
BRANCH_RE = re.compile(r"^research/[a-z0-9][a-z0-9-]{0,60}$")
CLAUDE_HELPER = "/usr/local/bin/go-euc-research-claude.py"
CLAUDE_PYTHON = "/opt/go-euc/python/bin/python3"
# benchmarkle's documents: shared by both clouds, and per cloud under docs/<cloud>/.
SHARED_DOCS = ("docs/designing-a-research.md", "docs/framework-limits.md")
AWS_SIGNIN_DEFAULT = "eu-central-1"  # region of the AWS sign-in and Setup.ps1 unless one is picked
AWS_MIN_CLI = (2, 32)  # aws login
GCP_SETUP_DEFAULT = "europe-west4"  # location of the GCP state bucket unless one is picked


def schema_path(cloud):
    return f"research/config.{cloud}.schema.json"


def catalogue_path(cloud):
    return f"docs/{cloud}/test-scenario-catalogue.md"


def guide_paths(cloud):
    """What Ask Claude reads for a research in this cloud (in this order)."""
    return SHARED_DOCS + (f"docs/{cloud}/README.md", catalogue_path(cloud), f"docs/{cloud}/framework-limits.md", schema_path(cloud))


# Research Builder. Built-in scenario settings per cloud ($SettingsDefaults / $AwsDefaults / $ObuxDefaults in
# benchmarkle's scripts/Benchmarkle.psm1); generated files pin all of them in "defaults". The nested blocks (NESTED)
# are merged per key: built-in -> defaults -> scenario.
BUILTIN_DEFAULTS = {
    "azure": {
        "location": "West Europe", "vm_count": 1, "vm_size": "Standard_D4as_v6",
        "image_publisher": "MicrosoftWindowsDesktop", "image_offer": "windows-11", "image_sku": "win11-25h2-ent",
        "image_version": "latest", "os_disk_type": "Premium_LRS", "os_disk_size_gb": 512, "os_disk_caching": "ReadWrite",
        "os_disk_placement": "None", "obux": {"email": "", "timeout_minutes": 60},
    },
    "aws": {
        "location": "eu-central-1", "vm_count": 1, "vm_size": "m7i.xlarge", "os_disk_size_gb": 128,
        "aws": {"ami_owner": "amazon", "ami_name": "Windows_Server-2025-English-Full-Base-*", "root_volume_type": "gp3"},
        "obux": {"email": "", "timeout_minutes": 60},
    },
    "gcp": {
        "location": "europe-west4", "vm_count": 1, "vm_size": "n2-standard-4", "os_disk_size_gb": 128,
        "gcp": {"image_project": "windows-cloud", "image_family": "windows-2025", "boot_disk_type": "pd-balanced"},
        "obux": {"email": "", "timeout_minutes": 60},
    },
}
NESTED = {"azure": ("obux",), "aws": ("obux", "aws"), "gcp": ("obux", "gcp")}
DEFAULT_EXECUTION = {"max_failed_vms": 3, "max_attempts": 2, "on_scenario_failure": "continue"}
# Generated files carry this placeholder; the environment's INFLUX_URL / INFLUX_ORG replace it at run time.
INFLUX_PLACEHOLDER = {"url": "https://influx.example.com", "org": "GO"}
# AWS region names, for lists (AWS has no API for them without extra permissions). The first block is enabled in
# every account (shown when nobody is signed in); the others are opt-in.
AWS_REGION_NAMES = {
    "us-east-1": "US East (N. Virginia)", "us-east-2": "US East (Ohio)", "us-west-1": "US West (N. California)",
    "us-west-2": "US West (Oregon)", "ca-central-1": "Canada (Central)", "sa-east-1": "South America (Sao Paulo)",
    "eu-central-1": "Europe (Frankfurt)", "eu-west-1": "Europe (Ireland)", "eu-west-2": "Europe (London)",
    "eu-west-3": "Europe (Paris)", "eu-north-1": "Europe (Stockholm)", "ap-south-1": "Asia Pacific (Mumbai)",
    "ap-northeast-1": "Asia Pacific (Tokyo)", "ap-northeast-2": "Asia Pacific (Seoul)",
    "ap-northeast-3": "Asia Pacific (Osaka)", "ap-southeast-1": "Asia Pacific (Singapore)",
    "ap-southeast-2": "Asia Pacific (Sydney)",
    # opt-in
    "af-south-1": "Africa (Cape Town)", "ap-east-1": "Asia Pacific (Hong Kong)", "ap-east-2": "Asia Pacific (Taipei)",
    "ap-south-2": "Asia Pacific (Hyderabad)", "ap-southeast-3": "Asia Pacific (Jakarta)",
    "ap-southeast-4": "Asia Pacific (Melbourne)", "ap-southeast-5": "Asia Pacific (Malaysia)",
    "ap-southeast-6": "Asia Pacific (New Zealand)", "ap-southeast-7": "Asia Pacific (Thailand)",
    "ca-west-1": "Canada West (Calgary)", "eu-central-2": "Europe (Zurich)", "eu-south-1": "Europe (Milan)",
    "eu-south-2": "Europe (Spain)", "il-central-1": "Israel (Tel Aviv)", "me-central-1": "Middle East (UAE)",
    "me-south-1": "Middle East (Bahrain)", "mx-central-1": "Mexico (Central)",
}
AWS_COMMON_REGIONS = list(AWS_REGION_NAMES)[:17]
AWS_GEO = {"us": "US", "ca": "Canada", "mx": "Mexico", "sa": "South America", "eu": "Europe", "ap": "Asia Pacific",
           "me": "Middle East", "il": "Middle East", "af": "Africa", "cn": "China"}
# EC2 On-Demand vCPU quota "Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances"; other families
# (G, P, X, Inf, DL, HPC, Mac, Trn, U, ...) have quotas of their own.
AWS_STANDARD_QUOTA = "L-1216C47A"
AWS_STANDARD_FAMILY_RE = re.compile(r"^(?!inf|dl|hpc|mac|trn)[acdhimrtz][a-z0-9-]*$")
# GCP regions (name -> where), for lists when nobody is signed in or no project exists yet.
GCP_REGION_NAMES = {
    "europe-west1": "Belgium", "europe-west2": "London", "europe-west3": "Frankfurt", "europe-west4": "Netherlands",
    "europe-west6": "Zurich", "europe-west8": "Milan", "europe-west9": "Paris", "europe-west10": "Berlin",
    "europe-west12": "Turin", "europe-north1": "Finland", "europe-north2": "Stockholm", "europe-central2": "Warsaw",
    "europe-southwest1": "Madrid", "us-central1": "Iowa", "us-east1": "South Carolina", "us-east4": "Northern Virginia",
    "us-east5": "Columbus", "us-south1": "Dallas", "us-west1": "Oregon", "us-west2": "Los Angeles",
    "us-west3": "Salt Lake City", "us-west4": "Las Vegas", "northamerica-northeast1": "Montreal",
    "northamerica-northeast2": "Toronto", "northamerica-south1": "Queretaro", "southamerica-east1": "Sao Paulo",
    "southamerica-west1": "Santiago", "asia-east1": "Taiwan", "asia-east2": "Hong Kong", "asia-northeast1": "Tokyo",
    "asia-northeast2": "Osaka", "asia-northeast3": "Seoul", "asia-south1": "Mumbai", "asia-south2": "Delhi",
    "asia-southeast1": "Singapore", "asia-southeast2": "Jakarta", "australia-southeast1": "Sydney",
    "australia-southeast2": "Melbourne", "me-central1": "Doha", "me-central2": "Dammam", "me-west1": "Tel Aviv",
    "africa-south1": "Johannesburg",
}
GCP_GEO = {"europe": "Europe", "us": "US", "northamerica": "North America", "southamerica": "South America",
           "asia": "Asia Pacific", "australia": "Asia Pacific", "me": "Middle East", "africa": "Africa"}
# Boot disk types per machine series (benchmarkle docs/gcp: C4/N4 only Hyperdisk, N2/N2D only pd-*); other series
# aren't checked. Arm64 series don't run Windows.
GCP_HYPERDISK_ONLY = ("c4", "c4a", "c4d", "n4", "n4a", "n4d", "x4", "h4d")
GCP_PD_ONLY = ("n1", "n2", "n2d", "e2", "c2", "c2d", "t2d")
# EBS root volume limits (per type): IOPS range, IOPS per GiB, gp3 throughput range and MB/s per IOPS.
EBS_LIMITS = {"gp3": {"iops": (3000, 80000), "per_gib": 500, "throughput": (125, 2000), "mbps_per_iops": 0.25},
              "io1": {"iops": (100, 64000), "per_gib": 50},
              "io2": {"iops": (100, 256000), "per_gib": 1000}}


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
    awsv = run([aws_bin(), "--version"]) if aws_bin() else None
    return {
        "pwsh": run(["pwsh", "-NoProfile", "-Command", "$PSVersionTable.PSVersion.ToString()"]),
        "az": run(["az", "version", "--query", '"azure-cli"', "-o", "tsv"]) if os.path.exists("/usr/bin/az") else None,
        "aws": awsv.split()[0].split("/", 1)[-1] if awsv else None,
        "gcloud": run([gcloud_bin(), "version", "--format=value(\"Google Cloud SDK\")"]) if gcloud_bin() else None,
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
        raise Fail("Add a GitHub token first (Setup > GitHub access).")
    return token


def need_environment(s):
    slug = s.get("BENCHMARKLE_ENV")
    if not slug:
        raise Fail("Set up your environment first (Setup > GitHub access > Set up environment).")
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


def aws_bin():
    """The AWS CLI v2 (go-euc-install-test-tools.sh puts it in /usr/local/bin), or None."""
    return shutil.which("aws") or ("/usr/local/bin/aws" if os.path.exists("/usr/local/bin/aws") else None)


def aws_env(region=None):
    """The AWS CLI's environment: config, credentials and the sign-in cache root-only in AWS_DIR, no pager or prompts."""
    os.makedirs(AWS_DIR, mode=0o700, exist_ok=True)
    return {"AWS_CONFIG_FILE": os.path.join(AWS_DIR, "config"), "AWS_SHARED_CREDENTIALS_FILE": os.path.join(AWS_DIR, "credentials"),
            "HOME": AWS_DIR, "AWS_PAGER": "", "AWS_CLI_AUTO_PROMPT": "off",
            "AWS_DEFAULT_REGION": region or settings().get("AWS_SIGNIN_REGION") or AWS_SIGNIN_DEFAULT}


def aws(*args, region=None, timeout=60):
    exe = aws_bin()
    if not exe:
        raise Fail("The AWS CLI isn't installed yet: run Maintenance > Run Full Appliance Update.")
    env = dict(os.environ, **aws_env(region))
    return subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout, env=env)


def aws_json(*args, region=None, timeout=60):
    """(parsed JSON output, None) or (None, last error line) of one aws call."""
    try:
        r = aws(*args, "--output", "json", region=region, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "AWS took too long to answer"
    if r.returncode != 0:
        lines = [line.strip() for line in (r.stderr or "").splitlines() if line.strip()]
        return None, (lines[-1] if lines else "aws failed")[:300]
    try:
        return json.loads(r.stdout or "null"), None
    except ValueError:
        return None, "unreadable aws output"


def aws_account():
    """The signed-in AWS identity ({"account_id", "arn"}), or None (not installed, not signed in, session expired)."""
    if not aws_bin():
        return None
    ident, err = aws_json("sts", "get-caller-identity", timeout=30)
    if err or not isinstance(ident, dict):
        return None
    return {"account_id": ident.get("Account"), "arn": ident.get("Arn")}


def aws_cli_version():
    try:
        out = aws("--version", timeout=30).stdout
        return tuple(int(x) for x in re.match(r"aws-cli/(\d+)\.(\d+)", out).groups())
    except (AttributeError, ValueError, subprocess.TimeoutExpired):
        return None


def gcloud_bin():
    """The Google Cloud CLI (go-euc-install-test-tools.sh installs it from Google's apt repository), or None."""
    return shutil.which("gcloud")


def gcloud_env():
    """gcloud's environment: its configuration and sign-in root-only in GCLOUD_DIR, never a prompt."""
    os.makedirs(GCLOUD_DIR, mode=0o700, exist_ok=True)
    return {"CLOUDSDK_CONFIG": GCLOUD_DIR, "CLOUDSDK_CORE_DISABLE_PROMPTS": "1",
            "CLOUDSDK_COMPONENT_MANAGER_DISABLE_UPDATE_CHECK": "1", "CLOUDSDK_CORE_DISABLE_USAGE_REPORTING": "1"}


def gcloud(*args, timeout=60):
    exe = gcloud_bin()
    if not exe:
        raise Fail("The Google Cloud CLI isn't installed yet: run Maintenance > Run Full Appliance Update.")
    return subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout,
                          env=dict(os.environ, **gcloud_env()), stdin=subprocess.DEVNULL)


def gcloud_json(*args, timeout=60):
    """(parsed JSON output, None) or (None, last error line) of one gcloud call."""
    try:
        r = gcloud(*args, "--format=json", timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "Google Cloud took too long to answer"
    if r.returncode != 0:
        lines = [line.strip() for line in (r.stderr or "").splitlines() if line.strip() and not line.startswith("WARNING")]
        return None, (lines[-1] if lines else "gcloud failed")[:300]
    try:
        return json.loads(r.stdout or "null"), None
    except ValueError:
        return None, "unreadable gcloud output"


def gcp_account():
    """The signed-in Google account ({"account", "project"}), or None (not installed, not signed in, expired).
    project: gcloud's configured project ('' when none)."""
    if not gcloud_bin():
        return None
    accounts, err = gcloud_json("auth", "list", "--filter=status:ACTIVE", timeout=30)
    if err or not accounts:
        return None
    try:  # the sign-in must still work (refreshes the access token when needed)
        if gcloud("auth", "print-access-token", "--quiet", timeout=30).returncode != 0:
            return None
    except subprocess.TimeoutExpired:
        return None
    try:
        project = gcloud("config", "get-value", "project", timeout=30).stdout.strip()
    except subprocess.TimeoutExpired:
        project = ""
    return {"account": accounts[0].get("account"), "project": project if GCP_PROJECT_RE.match(project) else ""}


# ----------------------------------------------------------------------------- background jobs

def job_paths(job):
    return os.path.join(STATE_DIR, f"{job}.log"), os.path.join(STATE_DIR, f"{job}.rc")


def job_fifo(job):
    return os.path.join(STATE_DIR, f"{job}.stdin")


def start_job(job, argv, env, cwd=None, stdin_fifo=False):
    """Run argv as a transient systemd unit, output to the job's log. With stdin_fifo the command reads its input
    from a FIFO (job_fifo) that the job itself holds open, so a later request can type into it (aws login --remote)."""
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
    pre, stdin, post = "", " </dev/null", ""
    if stdin_fifo:
        fifo = shlex.quote(job_fifo(job))
        pre, stdin, post = f"rm -f {fifo}; mkfifo -m 600 {fifo}; exec 3<>{fifo}; ", " <&3", f"; rm -f {fifo}"
    script = (f"set -a; . {shlex.quote(envfile)}; set +a; rm -f {shlex.quote(envfile)}; {pre}"
              f"{shlex.join(argv)}{stdin} >>{shlex.quote(log)} 2>&1; echo $? >{shlex.quote(rc)}{post}")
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
    # When it finished (the exit-code file's time): the page leaves out finished jobs older than its last Clear
    try:
        finished = datetime.fromtimestamp(os.path.getmtime(rc), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if state != "running" else None
    except OSError:
        finished = None
    return {"state": state, "exit_code": code, "finished": finished, "log": "\n".join((text or "").splitlines()[-80:])}


def environment_missing(s, token, slug):
    """What a real run needs that the environment lacks: {"environment": [...], "azure": [...], "aws": [...]}, or None
    if GitHub can't tell. ANTHROPIC_API_KEY, OBUX_EMAIL and AWS_RESEARCH_REGIONS are optional, so not listed."""
    base = f"/repos/{s['BENCHMARKLE_REPO']}/environments/{slug}"
    code, body = github("GET", f"{base}/variables?per_page=30", token)
    scode, sbody = github("GET", f"{base}/secrets?per_page=30", token)
    if code != 200 or scode != 200 or not isinstance(body, dict) or not isinstance(sbody, dict):
        return None
    values = {v.get("name"): v.get("value") for v in body.get("variables", []) if v.get("value")}
    present = set(values) | {v.get("name") for v in sbody.get("secrets", [])}
    return {"environment": [n for n in ENV_VARS + ENV_SECRETS if n not in present],
            **{cloud: [n for n in names if n not in present] for cloud, names in CLOUD_VARS.items()},
            "values": values}


def all_missing():
    return {"environment": list(ENV_VARS + ENV_SECRETS), **{cloud: list(names) for cloud, names in CLOUD_VARS.items()},
            "values": {}}


def missing_or_all(s):
    """environment_missing for the configured environment, everything when there is none (or GitHub can't tell)."""
    slug = s.get("BENCHMARKLE_ENV")
    missing = environment_missing(s, s["GITHUB_TOKEN"], slug) if s.get("GITHUB_TOKEN") and slug else None
    return missing or all_missing()


# ----------------------------------------------------------------------------- commands

def azure_account():
    """The signed-in Azure account, or None."""
    if not os.path.exists("/usr/bin/az"):
        return None
    r = az("account", "show", "-o", "json", timeout=30)
    if r.returncode != 0:
        return None
    a = json.loads(r.stdout)
    return {"user": a.get("user", {}).get("name"), "subscription": a.get("name"),
            "subscription_id": a.get("id"), "tenant_id": a.get("tenantId")}


def aws_sign_in(login):
    """The URL of a running aws login --remote, and whether it waits for the authorization code."""
    if login["state"] != "running":
        return None
    m = re.search(r"(https://[A-Za-z0-9.-]*signin\.aws\.amazon\.com/\S+)", login["log"])
    if not m:
        return None
    return {"url": m.group(1), "waiting": "authorization code" in login["log"].lower()}


def gcp_sign_in(login):
    """The URL of a running gcloud auth login --no-launch-browser, and whether it waits for the verification code."""
    if login["state"] != "running":
        return None
    m = re.search(r"(https://accounts\.google\.com/\S+)", login["log"])
    if not m:
        return None
    return {"url": m.group(1), "waiting": "verification code" in login["log"].lower()}


def cloud_availability(s, token):
    """{cloud: (available, reason)}: a cloud is offered when benchmarkle's configured ref has its schema
    (research/config.<cloud>.schema.json). Kept for 10 minutes; without a token every cloud counts as available."""
    ref = s["BENCHMARKLE_REF"]
    kinds = CLOUDS + tuple(CLOUD_LABELS_ALL)
    if not token:
        return {c: (True, "") for c in kinds}
    cache = os.path.join(STATE_DIR, "clouds-" + re.sub(r"[^A-Za-z0-9._-]", "_", f"{s['BENCHMARKLE_REPO']}-{ref}") + ".json")
    try:
        if time.time() - os.path.getmtime(cache) < 600:
            cached = {c: tuple(v) for c, v in json.load(open(cache, encoding="utf-8")).items()}
            if all(c in cached for c in kinds):
                return cached
    except (OSError, ValueError):
        pass
    found, codes = {}, []
    for cloud in kinds:
        code, _ = github("GET", f"/repos/{s['BENCHMARKLE_REPO']}/contents/{schema_path(cloud)}?ref={urllib.parse.quote(ref)}", token)
        codes.append(code)
        if code == 404:
            label = CLOUD_LABELS.get(cloud) or CLOUD_LABELS_ALL[cloud]
            found[cloud] = (False, f"benchmarkle {ref} has no {label} support yet")
        else:  # also when GitHub can't tell (rate limit, network): don't hide a cloud by mistake
            found[cloud] = (True, "")
    if all(code in (200, 404) for code in codes):
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        with open(cache, "w", encoding="utf-8") as fh:
            json.dump(found, fh)
    return found


def need_available(s, cloud):
    available, reason = cloud_availability(s, s.get("GITHUB_TOKEN"))[cloud]
    if not available:
        raise Fail(f"{reason}: it appears here once benchmarkle has it.")


def cmd_status(_):
    s = settings()
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=7) as pool:
        f_pub, f_tools = pool.submit(public_address), pool.submit(tool_versions)
        f_az, f_aws, f_gcp = pool.submit(azure_account), pool.submit(aws_account), pool.submit(gcp_account)
        f_missing, f_avail = pool.submit(missing_or_all, s), pool.submit(cloud_availability, s, s.get("GITHUB_TOKEN"))
        pub, tools, account, aws_acct, missing = f_pub.result(), f_tools.result(), f_az.result(), f_aws.result(), f_missing.result()
        gcp_acct, avail = f_gcp.result(), f_avail.result()
        nutanix = nutanix_status(s, missing, avail)
        runner = runner_status(s)
    cred = read_env(CREDENTIALS_FILE)
    key = cred.get("SAVED_ANTHROPIC_API_KEY", "")
    login = job_status("azure-login")
    device = None
    if login["state"] == "running":
        m = re.search(r"(https://\S*(?:devicelogin|/device)\S*)\D+?code ([A-Z0-9]{6,12})", login["log"])
        if m:
            device = {"url": m.group(1), "code": m.group(2)}
    aws_login, gcp_login = job_status("aws-login"), job_status("gcp-login")
    repo, slug = s["BENCHMARKLE_REPO"], s.get("BENCHMARKLE_ENV")
    return {
        "ok": True,
        "tools": tools,
        "repo": repo, "ref": s["BENCHMARKLE_REF"],
        "github": {"configured": bool(s.get("GITHUB_TOKEN")), "login": s.get("GITHUB_LOGIN", "")},
        "anthropic": {"configured": bool(key), "hint": f"...{key[-4:]}" if len(key) > 8 else ""},
        "environment": {"name": s.get("BENCHMARKLE_NAME", ""), "slug": slug or "", "obux_email": s.get("OBUX_EMAIL", ""),
                        "set_up": s.get("BENCHMARKLE_SETUP_UTC", ""), "missing": missing["environment"],
                        "url": f"https://github.com/{repo}/settings/environments" if slug else ""},
        "public": {"base_url": pub.get("PUBLIC_BASE", ""), "source": pub.get("PUBLIC_SOURCE", ""),
                   "tls_verify": pub.get("PUBLIC_TLS_VERIFY") == "true"},
        "azure": {"available": avail["azure"][0], "unavailable_reason": avail["azure"][1],
                  "account": account, "device": device, "login": login, "setup": job_status("azure-setup"),
                  "ready": not missing["azure"], "missing": missing["azure"]},
        "aws": {"account": aws_acct, "sign_in": aws_sign_in(aws_login), "login": aws_login, "setup": job_status("aws-setup"),
                "ready": not missing["aws"], "missing": missing["aws"],
                "region": s.get("AWS_SIGNIN_REGION") or AWS_SIGNIN_DEFAULT, "setup_region": s.get("AWS_SETUP_REGION", ""),
                "research_regions": s.get("AWS_RESEARCH_REGIONS", ""),
                "available": avail["aws"][0], "unavailable_reason": avail["aws"][1]},
        "gcp": {"available": avail["gcp"][0], "unavailable_reason": avail["gcp"][1],
                "account": gcp_acct, "sign_in": gcp_sign_in(gcp_login), "login": gcp_login, "setup": job_status("gcp-setup"),
                "ready": not missing["gcp"], "missing": missing["gcp"],
                "project": missing["values"].get("GCP_PROJECT_ID") or s.get("GCP_SETUP_PROJECT") or (gcp_acct or {}).get("project", ""),
                "region": s.get("GCP_SETUP_REGION") or GCP_SETUP_DEFAULT, "billing_account": s.get("GCP_BILLING_ACCOUNT", "")},
        "nutanix": nutanix,
        "runner": runner,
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
        raise Fail("The appliance has no public address yet. GitHub's runners and the test VMs write to its InfluxDB "
                   "over the internet: do Setup step 1 Public host name (or step 3 Certificates, Let's Encrypt) first.")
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
    return {"ok": True, "slug": slug, "message": f"Environment '{slug}' is ready in {repo}. Next: Cloud Providers (Azure, AWS or Google Cloud).",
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
    for job in ("azure-login", "azure-setup"):
        subprocess.run(["systemctl", "stop", JOBS[job]], capture_output=True)
    return {"ok": True, "message": "Stopped."}


def cmd_azure_subscriptions(_):
    r = az("account", "list", "--query", "[?state=='Enabled'].{id:id,name:name,tenantId:tenantId,isDefault:isDefault}", "-o", "json")
    if r.returncode != 0:
        raise Fail("Not signed in to Azure.")
    return {"ok": True, "subscriptions": json.loads(r.stdout or "[]")}


def fresh_clone(s, cloud):
    """A fresh shallow copy of the repository at the configured ref for a Setup.ps1 (one per cloud, so an Azure and an
    AWS setup can run side by side)."""
    target = os.path.join(STATE_DIR, f"repo-{cloud}")
    subprocess.run(["rm", "-rf", "--one-file-system", target, CLONE_DIR], capture_output=True)
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    clone = subprocess.run(["gh", "repo", "clone", s["BENCHMARKLE_REPO"], target, "--", "--depth", "1",
                            "--branch", s["BENCHMARKLE_REF"], "-q"], capture_output=True, text=True, env=gh_env(), timeout=120)
    if clone.returncode != 0:
        raise Fail(f"could not download {s['BENCHMARKLE_REPO']}: {clone.stderr.strip()[:200]}")
    return target


def need_tools(*tools):
    for tool in tools:
        if not (aws_bin() if tool == "aws" else shutil.which(tool)):
            raise Fail(f"{tool} isn't installed yet: run Maintenance > Run Full Appliance Update.")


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
    need_tools("pwsh", "az", "gh")
    r = az("account", "set", "--subscription", sub)
    if r.returncode != 0:
        raise Fail("Not signed in to Azure, or the subscription isn't available to you.")
    clone = fresh_clone(s, "azure")
    argv = ["pwsh", "-NoProfile", "-NonInteractive", "-File", os.path.join(clone, "scripts", "azure", "Setup.ps1"),
            "-Name", name, "-Repo", repo, "-Location", location]
    env = {"GH_TOKEN": token, "GH_CONFIG_DIR": GH_CONFIG_DIR, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1",
           "AZURE_CONFIG_DIR": AZURE_CONFIG_DIR, "AZURE_CORE_LOGIN_EXPERIENCE_V2": "off", "AZURE_CORE_ONLY_SHOW_ERRORS": "true"}
    start_job("azure-setup", argv, env, cwd=clone)
    save_settings(AZURE_SUBSCRIPTION=sub, AZURE_LOCATION=location)
    return {"ok": True, "message": f"scripts/azure/Setup.ps1 started for '{slug}' in subscription {sub}: follow it in Activity (a few minutes)."}


# ----------------------------------------------------------------------------- AWS

def aws_region_arg(value, default):
    region = str(value or "").strip().lower() or default
    if not AWS_REGION_RE.match(region):
        raise Fail("The region must be an AWS region name such as eu-central-1.")
    return region


def cmd_aws_login(data):
    """aws login --remote: the CLI prints a sign-in URL, the person signs in in any browser, and the browser shows an
    authorization code that goes back to the waiting CLI through aws-login-code."""
    region = aws_region_arg(data.get("region"), settings().get("AWS_SIGNIN_REGION") or AWS_SIGNIN_DEFAULT)
    need_tools("aws")
    version = aws_cli_version()
    if version and version < AWS_MIN_CLI:
        raise Fail(f"The AWS CLI is {'.'.join(map(str, version))}; aws login needs 2.32 or newer: run Maintenance > Run Full Appliance Update.")
    for job in ("aws-login",):
        subprocess.run(["systemctl", "stop", JOBS[job]], capture_output=True)
    start_job("aws-login", [aws_bin(), "login", "--remote", "--region", region], aws_env(region), stdin_fifo=True)
    save_settings(AWS_SIGNIN_REGION=region)
    return {"ok": True, "message": "AWS sign-in started: the sign-in link appears in a few seconds."}


def send_login_code(job, code, what):
    """Type a pasted code into a waiting sign-in job (its FIFO standard input)."""
    code = str(code or "").strip()
    if not code or len(code) > 4096 or re.search(r"\s|[\x00-\x1f\x7f]", code):
        raise Fail(f"Paste the {what} that the browser shows after you signed in.")
    if job_status(job)["state"] != "running":
        raise Fail("No sign-in is waiting for a code: start the sign-in again.")
    try:
        fd = os.open(job_fifo(job), os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        raise Fail("The sign-in isn't ready for a code: start the sign-in again.")
    try:
        os.write(fd, (code + "\n").encode())
    finally:
        os.close(fd)
    return {"ok": True, "message": "Code sent: the sign-in finishes in a few seconds."}


def cmd_aws_login_code(data):
    return send_login_code("aws-login", data.get("code"), "authorization code")


def cmd_aws_cancel(_):
    for job in ("aws-login", "aws-setup"):
        subprocess.run(["systemctl", "stop", JOBS[job]], capture_output=True)
    return {"ok": True, "message": "Stopped."}


def aws_regions():
    """AWS regions as {display, name, geo}: the account's enabled regions when signed in (kept for a week),
    else the regions every account has."""
    cache = os.path.join(STATE_DIR, "aws-regions.json")
    names = None
    try:
        if time.time() - os.path.getmtime(cache) < 7 * 86400:
            names = json.load(open(cache, encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if names is None and aws_account():
        found, err = aws_json("ec2", "describe-regions", "--query", "Regions[].RegionName", timeout=60)
        if not err and isinstance(found, list) and found:
            names = sorted(found)
            os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
            with open(cache, "w", encoding="utf-8") as fh:
                json.dump(names, fh)
    regions = [{"display": AWS_REGION_NAMES.get(n, n), "name": n, "geo": AWS_GEO.get(n.split("-")[0], "Other")}
               for n in (names or AWS_COMMON_REGIONS)]
    return sorted(regions, key=lambda r: (r["geo"], r["display"]))


def cmd_aws_regions(_):
    return {"ok": True, "regions": aws_regions()}


def cmd_aws_setup(data):
    s = settings()
    token, repo = need_token(s), s["BENCHMARKLE_REPO"]
    slug, name = need_environment(s), s.get("BENCHMARKLE_NAME", "")
    region = aws_region_arg(data.get("region"), s.get("AWS_SETUP_REGION") or s.get("AWS_SIGNIN_REGION") or AWS_SIGNIN_DEFAULT)
    extra = [r.strip().lower() for r in str(data.get("research_regions", "") or "").split(",") if r.strip()]
    if any(not AWS_REGION_RE.match(r) for r in extra):
        raise Fail("Research regions must be AWS region names separated by commas, such as eu-west-1,eu-north-1.")
    need_tools("pwsh", "aws", "gh")
    account = aws_account()
    if not account:
        raise Fail("Not signed in to AWS (or the sign-in expired): sign in under Cloud Providers > AWS first.")
    clone = fresh_clone(s, "aws")
    argv = ["pwsh", "-NoProfile", "-NonInteractive", "-File", os.path.join(clone, "scripts", "aws", "Setup.ps1"),
            "-Name", name, "-Repo", repo, "-Region", region]
    if extra:
        argv += ["-ResearchRegions", ",".join(extra)]
    env = {"GH_TOKEN": token, "GH_CONFIG_DIR": GH_CONFIG_DIR, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", **aws_env(region)}
    start_job("aws-setup", argv, env, cwd=clone)
    save_settings(AWS_SETUP_REGION=region, AWS_RESEARCH_REGIONS=",".join(extra) or None)
    return {"ok": True, "message": f"scripts/aws/Setup.ps1 started for '{slug}' in account {account['account_id']} ({region}): "
                                   "follow it in Activity (a few minutes)."}


# ----------------------------------------------------------------------------- Google Cloud

def cmd_gcp_login(_):
    """gcloud auth login --no-launch-browser: gcloud prints a Google sign-in URL, the person signs in in any browser,
    and the browser shows a verification code that goes back to the waiting gcloud through gcp-login-code."""
    s = settings()
    need_available(s, "gcp")
    need_tools("gcloud")
    subprocess.run(["systemctl", "stop", JOBS["gcp-login"]], capture_output=True)
    start_job("gcp-login", [gcloud_bin(), "auth", "login", "--no-launch-browser"], gcloud_env(), stdin_fifo=True)
    return {"ok": True, "message": "Google Cloud sign-in started: the sign-in link appears in a few seconds."}


def cmd_gcp_login_code(data):
    return send_login_code("gcp-login", data.get("code"), "verification code")


def cmd_gcp_cancel(_):
    for job in ("gcp-login", "gcp-setup"):
        subprocess.run(["systemctl", "stop", JOBS[job]], capture_output=True)
    return {"ok": True, "message": "Stopped."}


def gcp_project(s, account=None):
    """The project for read-only checks: the environment's GCP_PROJECT_ID, else the one Setup.ps1 was given, else
    gcloud's configured project ('' when none)."""
    missing = missing_or_all(s)
    return (missing["values"].get("GCP_PROJECT_ID") or s.get("GCP_SETUP_PROJECT")
            or (account or gcp_account() or {}).get("project", ""))


def gcp_regions(s=None):
    """GCP regions as {display, name, geo}: the project's regions when signed in with a project (kept for a week),
    else the known list."""
    cache = os.path.join(STATE_DIR, "gcp-regions.json")
    names = None
    try:
        if time.time() - os.path.getmtime(cache) < 7 * 86400:
            names = json.load(open(cache, encoding="utf-8"))
    except (OSError, ValueError):
        pass
    if names is None and gcloud_bin():
        account = gcp_account()
        project = gcp_project(s or settings(), account) if account else ""
        if project:
            found, err = gcloud_json("compute", "regions", "list", "--project", project, "--format=json(name)", timeout=60)
            if not err and isinstance(found, list) and found:
                names = sorted(r["name"] for r in found if r.get("name"))
                os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
                with open(cache, "w", encoding="utf-8") as fh:
                    json.dump(names, fh)
    regions = [{"display": GCP_REGION_NAMES.get(n, n), "name": n, "geo": GCP_GEO.get(n.split("-")[0], "Other")}
               for n in (names or list(GCP_REGION_NAMES))]
    return sorted(regions, key=lambda r: (r["geo"], r["name"]))


def cmd_gcp_regions(_):
    return {"ok": True, "regions": gcp_regions()}


def cmd_gcp_billing(_):
    """Open billing accounts of the signed-in Google account, for the billing choice of gcp-setup (read-only).
    scripts/gcp/Setup.ps1 needs one only for a project without billing: it takes the only open one by itself and
    stops when there is none or several, so the landing page lists them and explains how to create one."""
    if not gcloud_bin():
        return {"ok": True, "signed_in": False, "accounts": []}
    account = gcp_account()
    if not account:
        return {"ok": True, "signed_in": False, "accounts": []}
    found, err = gcloud_json("billing", "accounts", "list", "--filter=open=true", timeout=60)
    if err:
        return {"ok": False, "signed_in": True, "account": account["account"],
                "message": f"Could not list your billing accounts: {err}"}
    accounts = [{"id": str(a.get("name", "")).replace("billingAccounts/", ""), "name": a.get("displayName") or ""}
                for a in (found or []) if a.get("name")]
    return {"ok": True, "signed_in": True, "account": account["account"],
            "accounts": [a for a in accounts if GCP_BILLING_RE.match(a["id"])]}


def cmd_gcp_setup(data):
    s = settings()
    token, repo = need_token(s), s["BENCHMARKLE_REPO"]
    slug, name = need_environment(s), s.get("BENCHMARKLE_NAME", "")
    need_available(s, "gcp")
    region = str(data.get("region") or s.get("GCP_SETUP_REGION") or GCP_SETUP_DEFAULT).strip().lower()
    if not GCP_BUCKET_LOCATION_RE.match(region):
        raise Fail("The region must be a GCP region such as europe-west4 (or eu, us, asia).")
    project = str(data.get("project_id") or "").strip().lower()
    if project and not GCP_PROJECT_RE.match(project):
        raise Fail("A project id has 6-30 lowercase letters, digits and hyphens, starting with a letter.")
    billing = str(data.get("billing_account") or "").strip().upper()
    if billing and not GCP_BILLING_RE.match(billing):
        raise Fail("A billing account id looks like 0X0X0X-0X0X0X-0X0X0X.")
    need_tools("pwsh", "gcloud", "gh")
    account = gcp_account()
    if not account:
        raise Fail("Not signed in to Google Cloud (or the sign-in expired): sign in under Cloud Providers > Google Cloud first.")
    clone = fresh_clone(s, "gcp")
    script = os.path.join(clone, "scripts", "gcp", "Setup.ps1")
    if not os.path.exists(script):
        raise Fail(f"benchmarkle {s['BENCHMARKLE_REF']} has no scripts/gcp/Setup.ps1 yet.")
    argv = ["pwsh", "-NoProfile", "-NonInteractive", "-File", script, "-Name", name, "-Repo", repo, "-Region", region]
    if project:
        argv += ["-ProjectId", project]
    if billing:
        argv += ["-BillingAccount", billing]
    env = {"GH_TOKEN": token, "GH_CONFIG_DIR": GH_CONFIG_DIR, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1", **gcloud_env()}
    start_job("gcp-setup", argv, env, cwd=clone)
    save_settings(GCP_SETUP_REGION=region, GCP_SETUP_PROJECT=project or None, GCP_BILLING_ACCOUNT=billing or None)
    return {"ok": True, "message": f"scripts/gcp/Setup.ps1 started for '{slug}' as {account['account']}"
                                   f"{f' in project {project}' if project else ''} ({region}): follow it in Activity (a few minutes)."}


# ----------------------------------------------------------------------------- Nutanix CE (on-prem)
# The wizard reads Prism Central (v3 API, read-only, the same calls as benchmarkle's scripts/nutanix/NutanixApi.psm1)
# to fill its drop-downs; the password is only used for that request and for Setup.ps1, never stored on the appliance.
# Setup.ps1 runs in the runner image (it checks the runner's tools and TF_STATE_DIR), then the runner is registered.

def prism_conn(data):
    raw = str(data.get("endpoint", "")).strip()
    m = re.match(r"^(?:https?://)?\[?([^/\]\s:]+)\]?(?::(\d{1,5}))?(?:/.*)?$", raw)
    if not m or not PRISM_HOST_RE.match(m.group(1)):
        raise Fail("Enter Prism Central's address: a host name or IP, optionally https://host:9440.")
    port = int(data.get("port") or m.group(2) or 9440)
    if not 1 <= port <= 65535:
        raise Fail("The port must be 1-65535 (Prism Central uses 9440).")
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    if not username or not PRISM_NAME_RE.match(username):
        raise Fail("Enter the Prism Central user name.")
    if not password:
        raise Fail("Enter the Prism Central password (it is not stored on the appliance).")
    return {"host": m.group(1), "port": port, "username": username, "password": password,
            "insecure": bool(data.get("insecure", True))}


def prism(conn, method, path, body=None, timeout=30):
    auth = base64.b64encode(f"{conn['username']}:{conn['password']}".encode()).decode()
    url = f"https://{conn['host']}:{conn['port']}/api/nutanix/v3{path}"
    try:
        code, resp = http(method, url, {"Authorization": f"Basic {auth}", "Accept": "application/json"}, body,
                          timeout, verify=not conn["insecure"])
    except Fail as err:
        text = str(err)
        if "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text:
            raise Fail("Prism Central's certificate isn't trusted by the appliance: tick 'Self-signed certificate' "
                       "(the Community Edition default).")
        raise Fail(f"Can't reach Prism Central at {conn['host']}:{conn['port']} ({text.split(': ', 1)[-1]}). "
                   "Check the address and that the appliance can reach it.")
    if code in (401, 403):
        raise Fail(f"Prism Central refused the login for {conn['username']}: check the user name and password "
                   "(a Prism Central user, for example a local one with the Prism Admin role).")
    if code == 404 and path == "/users/me":
        raise Fail(f"{conn['host']} has no Prism Central v3 API: enter Prism Central, not Prism Element "
                   f"(benchmarkle needs Prism Central, {PC_PROVEN} recommended).")
    if code != 200:
        detail = ""
        if isinstance(resp, dict):
            detail = "; ".join(str(x.get("message", "")) for x in resp.get("message_list", []) if isinstance(x, dict))
        raise Fail(f"Prism Central answered HTTP {code} on {path}{f': {detail}' if detail else ''}.")
    return resp


def prism_list(conn, kind):
    out, offset = [], 0
    while True:
        resp = prism(conn, "POST", f"/{kind}s/list", {"kind": kind, "length": 250, "offset": offset})
        entities = resp.get("entities") or []
        out.extend(entities)
        offset += len(entities)
        total = (resp.get("metadata") or {}).get("total_matches")
        if not entities or total is None or offset >= int(total):
            return out


def dig(obj, *paths):
    """The first non-empty value of several dotted paths (spec.name, status.name, ...)."""
    for path in paths:
        cur = obj
        for part in path.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        if cur not in (None, "", []):
            return cur
    return None


def prism_groups(conn, entity_type, attributes):
    body = {"entity_type": entity_type, "group_member_attributes": [{"attribute": a} for a in attributes],
            "group_member_count": 500, "group_member_offset": 0}
    resp = prism(conn, "POST", "/groups", body)
    rows = []
    for group in resp.get("group_results") or []:
        for entity in group.get("entity_results") or []:
            row = {"entity_id": str(entity.get("entity_id", ""))}
            for item in entity.get("data") or []:
                values = (item.get("values") or [{}])[0].get("values") or [None]
                row[item.get("name")] = values[0]
            rows.append(row)
    return rows


def to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def pc_version_note(version):
    """ok, newer or older than the proven Prism Central version (pc.2024.3), or unknown."""
    m = re.match(r"^pc\.(\d+)\.(\d+)(?:\.(\d+))?", version or "")
    proven = (2024, 3, 0)
    if not m:
        return "unknown"
    have = tuple(int(x or 0) for x in m.groups())
    return "ok" if have[:2] == proven[:2] else ("newer" if have > proven else "older")


def appliance_isos():
    """The appliance's ISOs (go-euc-iso status): {slot: {present, url, size, release}}."""
    try:
        out = subprocess.run([ISO_CMD, "status"], input=b"", capture_output=True, timeout=60).stdout
        isos = json.loads(out or b"{}").get("isos") or []
    except (OSError, ValueError, subprocess.TimeoutExpired):
        isos = []
    return {i["slot"]: {"present": bool(i.get("present")), "url": i.get("url"), "size": i.get("size"),
                        "release": i.get("release") or i.get("original_name"), "label": i.get("label")} for i in isos}


def cmd_nutanix_discover(data):
    conn = prism_conn(data)
    user = prism(conn, "GET", "/users/me")
    clusters, pcs = [], []
    for e in prism_list(conn, "cluster"):
        services = dig(e, "status.resources.config.service_list") or []
        item = {"name": str(dig(e, "spec.name", "status.name") or ""), "uuid": str(dig(e, "metadata.uuid") or ""),
                "version": str(dig(e, "status.resources.config.build.version") or "")}
        (pcs if "PRISM_CENTRAL" in services else clusters).append(item)
    if not pcs:
        raise Fail(f"{conn['host']} answers like Prism Element, not Prism Central: enter Prism Central's address "
                   f"(benchmarkle needs Prism Central, {PC_PROVEN} recommended).")
    if not clusters:
        raise Fail("Prism Central has no Prism Element cluster registered: register the CE cluster first.")
    by_uuid = {c["uuid"]: c for c in clusters}
    subnets = []
    for e in prism_list(conn, "subnet"):
        cuuid = str(dig(e, "spec.cluster_reference.uuid", "status.cluster_reference.uuid") or "")
        subnets.append({"name": str(dig(e, "spec.name", "status.name") or ""), "uuid": str(dig(e, "metadata.uuid") or ""),
                        "cluster_uuid": cuuid,
                        "cluster_name": str(dig(e, "spec.cluster_reference.name", "status.cluster_reference.name")
                                            or by_uuid.get(cuuid, {}).get("name", "")),
                        "type": str(dig(e, "spec.resources.subnet_type", "status.resources.subnet_type") or ""),
                        "ipam": bool(dig(e, "spec.resources.ip_config.subnet_ip", "status.resources.ip_config.subnet_ip"))})
    for sn in subnets:  # Setup.ps1 refuses a name that is on the cluster more than once
        sn["ambiguous"] = sum(1 for o in subnets if o["name"] == sn["name"] and o["cluster_uuid"] == sn["cluster_uuid"]) > 1
    containers, notes = [], []
    try:
        for row in prism_groups(conn, "storage_container", ["container_name", "cluster", "cluster_name",
                                                            "storage.free_bytes", "storage.user_free_bytes"]):
            free = to_int(row.get("storage.free_bytes"))
            containers.append({"name": str(row.get("container_name") or ""), "uuid": row["entity_id"],
                               "cluster_uuid": str(row.get("cluster") or ""), "cluster_name": str(row.get("cluster_name") or ""),
                               "free_bytes": free if free is not None else to_int(row.get("storage.user_free_bytes"))})
    except Fail as err:
        notes.append(f"Storage containers couldn't be listed ({err}); the cluster's default container is used.")
    try:  # capacity per cluster, for information (Test-Environment.ps1 checks it per research)
        mem = {r["entity_id"]: r for r in prism_groups(conn, "cluster", ["memory_capacity_bytes", "hypervisor_memory_usage_ppm"])}
        hosts = prism_groups(conn, "host", ["num_cpu_threads", "cluster"])
        for c in clusters:
            row = mem.get(c["uuid"]) or {}
            cap, ppm = to_int(row.get("memory_capacity_bytes")), to_int(row.get("hypervisor_memory_usage_ppm"))
            c["free_memory_bytes"] = int(cap * (1 - ppm / 1e6)) if cap is not None and ppm is not None else None
            threads = [to_int(h.get("num_cpu_threads")) for h in hosts if (h.get("cluster") or c["uuid"]) == c["uuid"]]
            threads = [t for t in threads if t]
            c["threads"] = sum(threads) if threads else None
            c["hosts"] = len(threads) or None
    except Fail:
        pass
    images = sorted({str(dig(e, "spec.name", "status.name") or "") for e in prism_list(conn, "image")
                     if dig(e, "spec.resources.image_type", "status.resources.image_type") == "ISO_IMAGE"
                     and dig(e, "status.state") in (None, "COMPLETE")} - {""})
    s = settings()
    creds = read_env(APPLIANCE_LOGIN_FILE)
    version = pcs[0]["version"]
    return {"ok": True, "endpoint": conn["host"], "port": conn["port"],
            "user": str(dig(user, "status.name", "spec.name", "metadata.name") or conn["username"]),
            "version": version, "version_note": pc_version_note(version), "proven": PC_PROVEN,
            "clusters": sorted(clusters, key=lambda c: c["name"].lower()),
            "subnets": sorted(subnets, key=lambda x: x["name"].lower()),
            "containers": sorted(containers, key=lambda x: x["name"].lower()),
            "iso_images": images, "appliance_isos": appliance_isos(), "notes": notes,
            "image_admin": creds.get("APPLIANCE_LOGIN_USER", ""),
            "environment": s.get("BENCHMARKLE_ENV", ""), "saved": nutanix_saved(s)}


def nutanix_saved(s):
    try:
        isos = json.loads(s.get("NUTANIX_ISO_CHOICES") or "{}")
    except ValueError:
        isos = {}
    return {"endpoint": s.get("NUTANIX_ENDPOINT", ""), "port": s.get("NUTANIX_PORT", ""),
            "insecure": s.get("NUTANIX_INSECURE", "true") == "true", "username": s.get("NUTANIX_USERNAME", ""),
            "cluster": s.get("NUTANIX_CLUSTER", ""), "subnet": s.get("NUTANIX_SUBNET", ""),
            "storage_container": s.get("NUTANIX_STORAGE_CONTAINER", ""), "isos": isos}


def runner_local():
    try:
        out = subprocess.run([RUNNER_CMD, "status"], capture_output=True, timeout=30).stdout
        return json.loads(out or b"{}")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}


def runner_github(s, token, name):
    """The runner on GitHub (online/offline, busy), or None when it isn't registered or GitHub can't tell."""
    code, body = github("GET", f"/repos/{s['BENCHMARKLE_REPO']}/actions/runners?per_page=100", token)
    if code != 200 or not isinstance(body, dict):
        return None
    for r in body.get("runners") or []:
        if r.get("name") == name:
            return {"status": r.get("status"), "busy": bool(r.get("busy")),
                    "labels": [label.get("name") for label in r.get("labels") or []]}
    return {"status": "not registered", "busy": False, "labels": []}


def nutanix_status(s, missing, avail):
    checks = read_json_file(NUTANIX_CHECKS)
    return {"available": avail["nutanix"][0], "unavailable_reason": avail["nutanix"][1],
            "ready": not missing["nutanix"], "missing": missing["nutanix"],
            "values": {k: v for k, v in missing["values"].items() if k.startswith("NUTANIX_") or k == "TF_STATE_DIR"},
            "setup": job_status("nutanix-setup"), "remove": job_status("nutanix-remove"),
            "checks": checks if isinstance(checks, list) else None, "saved": nutanix_saved(s)}


def runner_status(s):
    """The appliance's self-hosted runner (Setup > GitHub access): image, container, registration, and GitHub's view."""
    slug = s.get("BENCHMARKLE_ENV", "")
    local = runner_local()
    meta = local.get("runner") or {}
    gh_runner = None
    if local.get("registered") and s.get("GITHUB_TOKEN"):
        gh_runner = runner_github(s, s["GITHUB_TOKEN"], meta.get("name", ""))
    return {"image": bool(local.get("image")), "container": local.get("container", "none"),
            "registered": bool(local.get("registered")), "name": meta.get("name", "") or (f"go-euc-{slug}" if slug else ""),
            "environment": meta.get("environment", ""), "label": f"benchmarkle-{meta.get('environment') or slug}",
            "matches_environment": not meta or meta.get("environment") == slug,
            "github": gh_runner, "state_folders": local.get("state_folders", 0),
            "setup": job_status("runner-setup"), "remove": job_status("runner-remove")}


def read_json_file(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def runner_token(s, token, kind):
    """A short-lived runner registration or removal token (Administration: read and write)."""
    code, body = github("POST", f"/repos/{s['BENCHMARKLE_REPO']}/actions/runners/{kind}-token", token)
    if code == 403:
        raise Fail("The GitHub token can't manage self-hosted runners: edit it and grant Administration (read and write).")
    if code != 201 or not isinstance(body, dict) or not body.get("token"):
        raise Fail(f"GitHub didn't issue a runner {kind} token (HTTP {code}).")
    return body["token"]


def nutanix_iso_values(data, isos):
    """Setup.ps1's ISO values from the wizard's choices: the appliance's versioned URL, a Prism image name, or ''."""
    chosen, values = {}, {}
    for key, (slot, param) in NUTANIX_ISOS.items():
        pick = (data.get("isos") or {}).get(key) or {}
        kind = str(pick.get("kind", "none"))
        if kind == "appliance":
            iso = isos.get(slot) or {}
            if not iso.get("present") or not iso.get("url"):
                raise Fail(f"{iso.get('label') or slot} isn't on the appliance yet: add it under Installation ISOs, or pick another source.")
            values[param] = iso["url"]
        elif kind == "image":
            name = str(pick.get("name", ""))
            if not PRISM_NAME_RE.match(name):
                raise Fail("Pick the Prism image for each ISO.")
            values[param] = name
        else:
            kind, values[param] = "none", ""
        chosen[key] = {"kind": kind, "name": str(pick.get("name", "")) if kind == "image" else ""}
    if not values["VirtioIso"]:
        raise Fail("The Nutanix VirtIO drivers are needed: Windows setup loads its disk and network drivers from them.")
    if not (values["IsoWs2022"] or values["IsoWs2025"] or values["IsoWin11"]):
        raise Fail("Pick at least one Windows ISO (Server 2022, Server 2025 or Windows 11).")
    return values, chosen


def runner_container_args(clone):
    """docker run for a one-off container of the runner image: the clone read-only, the state folder, as the runner
    user. Secrets are named only (-e NAME): their values come from the job's environment, never the command line."""
    return ["docker", "run", "--rm", "--user", "1001", "-v", f"{clone}:/src:ro", "-v", f"{TF_STATE_DIR}:{TF_STATE_DIR}",
            "-w", "/src", "-e", "GH_TOKEN", "-e", "GH_PROMPT_DISABLED=1", "-e", "NO_COLOR=1", "-e", "NUTANIX_PASSWORD",
            "-e", "IMAGE_ADMIN_USERNAME", "-e", "IMAGE_ADMIN_PASSWORD", RUNNER_IMAGE,
            "pwsh", "-NoProfile", "-NonInteractive", "-File", "scripts/nutanix/Setup.ps1"]


def cmd_nutanix_setup(data):
    s = settings()
    token, repo = need_token(s), s["BENCHMARKLE_REPO"]
    slug, name = need_environment(s), s.get("BENCHMARKLE_NAME", "")
    need_available(s, "nutanix")
    if job_status("nutanix-setup")["state"] == "running" or job_status("nutanix-remove")["state"] == "running":
        raise Fail("A Nutanix setup or removal is already running: follow it in Activity.")
    conn = prism_conn(data)
    cluster, subnet = str(data.get("cluster", "")), str(data.get("subnet", ""))
    container = str(data.get("storage_container", ""))
    if not PRISM_NAME_RE.match(cluster) or not PRISM_NAME_RE.match(subnet) or (container and not PRISM_NAME_RE.match(container)):
        raise Fail("Pick the cluster, subnet and storage container.")
    values, chosen = nutanix_iso_values(data, appliance_isos())
    login = read_env(APPLIANCE_LOGIN_FILE)
    admin_user, admin_password = login.get("APPLIANCE_LOGIN_USER", ""), login.get("APPLIANCE_LOGIN_PASSWORD", "")
    if not admin_user or not admin_password:
        raise Fail("The appliance's login (the images' failsafe admin) can't be read from its credentials file.")
    need_tools("docker", "gh")
    clone = fresh_clone(s, "nutanix")
    if not os.path.exists(os.path.join(clone, "scripts", "nutanix", "Setup.ps1")):
        raise Fail(f"benchmarkle {s['BENCHMARKLE_REF']} has no scripts/nutanix/Setup.ps1 yet.")
    args = ["-Name", name, "-Repo", repo, "-NonInteractive", "-Json", "-Endpoint", conn["host"], "-Port", str(conn["port"]),
            "-Insecure", "true" if conn["insecure"] else "false", "-Username", conn["username"], "-Cluster", cluster,
            "-Subnet", subnet, "-StorageContainer", container, "-StateDir", TF_STATE_DIR]
    for param, value in values.items():
        args += [f"-{param}", value]
    checks = shlex.quote(NUTANIX_CHECKS)
    script = "\n".join([
        f"rm -f {checks}",
        "echo '==> Runner image (built once, a few minutes)'",
        f"{RUNNER_CMD} image || exit 1",
        "echo '==> scripts/nutanix/Setup.ps1: checks Prism Central, the ISOs and the runner tools; writes GitHub only when all pass'",
        f"{shlex.join(runner_container_args(clone) + args)} >{checks}",
        "rc=$?",
        "if [ $rc -ne 0 ]; then echo \"Setup.ps1 stopped (exit code $rc): nothing was written to GitHub. See the checks in the wizard.\"; exit $rc; fi",
        "echo '==> Done: Nutanix CE is set up for this environment.'",
    ])
    env = {"GH_TOKEN": token, "NUTANIX_PASSWORD": conn["password"], "IMAGE_ADMIN_USERNAME": admin_user,
           "IMAGE_ADMIN_PASSWORD": admin_password}
    start_job("nutanix-setup", ["/bin/bash", "-c", script], env, cwd=clone)
    save_settings(NUTANIX_ENDPOINT=conn["host"], NUTANIX_PORT=str(conn["port"]),
                  NUTANIX_INSECURE="true" if conn["insecure"] else "false", NUTANIX_USERNAME=conn["username"],
                  NUTANIX_CLUSTER=cluster, NUTANIX_SUBNET=subnet, NUTANIX_STORAGE_CONTAINER=container or None,
                  NUTANIX_ISO_CHOICES=json.dumps(chosen, separators=(",", ":")))
    return {"ok": True, "message": f"Checking Prism Central and writing environment '{slug}': follow it in Activity "
                                   "(the first time builds the runner image, a few minutes)."}


def cmd_nutanix_remove(_):
    s = settings()
    token, repo = need_token(s), s["BENCHMARKLE_REPO"]
    slug, name = need_environment(s), s.get("BENCHMARKLE_NAME", "")
    if any(job_status(j)["state"] == "running" for j in ("nutanix-setup", "nutanix-remove")):
        raise Fail("A Nutanix setup or removal is already running: follow it in Activity.")
    need_tools("docker", "gh")
    clone = fresh_clone(s, "nutanix")
    if not os.path.exists(os.path.join(clone, "scripts", "nutanix", "Setup.ps1")):
        raise Fail(f"benchmarkle {s['BENCHMARKLE_REF']} has no scripts/nutanix/Setup.ps1 to remove the settings with.")
    script = "\n".join([
        f"{RUNNER_CMD} image || exit 1",
        "echo '==> scripts/nutanix/Setup.ps1 -Teardown: removes the Nutanix settings of the environment'",
        shlex.join(runner_container_args(clone) + ["-Name", name, "-Repo", repo, "-Teardown", "-NonInteractive"]) + " || exit 1",
        f"rm -f {shlex.quote(NUTANIX_CHECKS)}",
    ])
    env = {"GH_TOKEN": token, "NUTANIX_PASSWORD": "", "IMAGE_ADMIN_USERNAME": "", "IMAGE_ADMIN_PASSWORD": ""}
    start_job("nutanix-remove", ["/bin/bash", "-c", script], env, cwd=clone)
    return {"ok": True, "message": f"Removing the Nutanix settings of '{slug}': follow it in Activity. The runner, images, "
                                   "VMs and Terraform state are left alone."}


def cmd_runner_setup(_):
    """Build the runner image (once) and register the runner for the person's environment, then start it."""
    s = settings()
    token, repo, slug = need_token(s), s["BENCHMARKLE_REPO"], need_environment(s)
    if any(job_status(j)["state"] == "running" for j in ("runner-setup", "runner-remove")):
        raise Fail("The runner is already being set up or removed: follow it in Activity.")
    need_tools("docker")
    reg = runner_token(s, token, "registration")
    script = "\n".join([
        "echo '==> Runner image (built once, a few minutes)'",
        f"{RUNNER_CMD} image || exit 1",
        f"echo '==> Registering go-euc-{slug} with {repo} (labels self-hosted, benchmarkle, benchmarkle-{slug})'",
        f"printf '%s\\n' \"$RUNNER_TOKEN\" | {RUNNER_CMD} register {shlex.quote(repo)} {shlex.quote(slug)} || exit 1",
        "echo '==> The runner is running; GitHub shows it online within a minute.'",
    ])
    start_job("runner-setup", ["/bin/bash", "-c", script], {"RUNNER_TOKEN": reg})
    return {"ok": True, "message": f"Setting up the runner go-euc-{slug}: follow it in Activity (the first time builds the "
                                   "runner image, a few minutes)."}


def cmd_runner_remove(_):
    s = settings()
    token = need_token(s)
    if any(job_status(j)["state"] == "running" for j in ("runner-setup", "runner-remove")):
        raise Fail("The runner is already being set up or removed: follow it in Activity.")
    local = runner_local()
    if not local.get("registered") and local.get("container", "none") == "none":
        raise Fail("There's no runner on this appliance.")
    remove_token = runner_token(s, token, "remove") if local.get("registered") else ""
    script = "\n".join(["echo '==> Stopping and unregistering the runner'",
                         f"printf '%s\\n' \"$RUNNER_TOKEN\" | {RUNNER_CMD} unregister"])
    start_job("runner-remove", ["/bin/bash", "-c", script], {"RUNNER_TOKEN": remove_token})
    return {"ok": True, "message": "Removing the runner: follow it in Activity. Its Terraform state folder is kept."}


def is_research_path(path):
    """A research file path (research/*.json), not one of the schemas (research/config.<cloud>.schema.json)."""
    return bool(CONFIG_PATH_RE.match(path or "")) and not SCHEMA_FILE_RE.match(path or "")


def cloud_of(cfg):
    """research.cloud of a research file: "aws", or "azure" when missing (benchmarkle's Get-ResearchCloud); another
    value is returned as is (blocking_problems reports it)."""
    research = cfg.get("research") if isinstance(cfg, dict) else None
    cloud = research.get("cloud") if isinstance(research, dict) else None
    return "azure" if cloud is None else cloud


def research_files(s, token):
    repo, ref = s["BENCHMARKLE_REPO"], s["BENCHMARKLE_REF"]
    code, listing = github("GET", f"/repos/{repo}/contents/research?ref={urllib.parse.quote(ref)}", token)
    if code != 200 or not isinstance(listing, list):
        raise Fail(f"could not list research files in {repo} ({code}).")

    def entry(path):
        code, raw = github("GET", f"/repos/{repo}/contents/{path}?ref={urllib.parse.quote(ref)}", token, raw=True)
        item = {"config": path, "title": path, "cloud": "azure", "scenarios": 0, "vms": 0}
        try:
            cfg = raw if isinstance(raw, dict) else json.loads(raw)  # http() already parses JSON bodies
            cloud = cloud_of(cfg)
            defaults = cfg.get("defaults", {})
            builtin = BUILTIN_DEFAULTS.get(cloud, BUILTIN_DEFAULTS["azure"])["vm_count"]
            item.update(id=cfg["research"].get("id", ""), title=cfg["research"].get("title", path),
                        description=cfg["research"].get("description", ""), cloud=str(cloud),
                        scenarios=len(cfg.get("scenarios", [])),
                        vms=sum(int(sc.get("vm_count", defaults.get("vm_count", builtin))) for sc in cfg.get("scenarios", [])))
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
        return item

    paths = [item.get("path", "") for item in listing if is_research_path(item.get("path", ""))]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(entry, paths))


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
    files = research_files(s, token)
    if config not in {f["config"] for f in files}:
        raise Fail(f"{config} isn't in the repository.")
    validate_only = bool(data.get("validate_only"))
    analyse = bool(data.get("analyse", True))
    if not validate_only:
        cloud = next((f.get("cloud", "azure") for f in files if f["config"] == config), "azure")
        if cloud not in CLOUDS + ("nutanix",):
            raise Fail(f"{config} has research.cloud '{cloud}': the appliance runs Azure, AWS, Google Cloud and Nutanix CE research.")
        missing = environment_missing(s, token, slug)
        if missing is None:
            raise Fail(f"could not read the variables and secrets of environment '{slug}' on GitHub.")
        if missing["environment"]:
            raise Fail(f"Environment '{slug}' lacks {', '.join(missing['environment'])}: "
                       "run Setup > GitHub access > Set up environment again. Validate only works without them.")
        if cloud == "nutanix":
            need_available(s, "nutanix")
            if missing["nutanix"]:
                raise Fail(f"{config} is a Nutanix CE research and environment '{slug}' has no Nutanix settings yet "
                           f"({', '.join(missing['nutanix'])}): finish On-Prem Providers > Nutanix CE first. "
                           "Validate only works without them.")
            runner = runner_status(s)
            if not runner["registered"] or not runner["matches_environment"]:
                raise Fail(f"Nutanix CE research runs on this appliance's self-hosted runner: start it for '{slug}' under "
                           "Setup > GitHub access > Self-hosted runner first. Validate only works without it.")
            if not runner["github"] or runner["github"].get("status") != "online":
                raise Fail(f"The self-hosted runner {runner['name']} is offline, so the research would wait in GitHub's "
                           "queue: start it again under Setup > GitHub access > Self-hosted runner.")
        elif missing[cloud]:
            how = ("sign in, pick the subscription, Run Setup.ps1" if cloud == "azure"
                   else "sign in, Run Setup.ps1")
            raise Fail(f"{config} is an {CLOUD_LABELS[cloud]} research and environment '{slug}' has no {CLOUD_LABELS[cloud]} "
                       f"settings yet ({', '.join(missing[cloud])}): finish Cloud Providers > {CLOUD_NAMES[cloud]} ({how}) first. "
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
    """Templates from docs/<cloud>/test-scenario-catalogue.md: the base file, then for every "### n.n Title <status>"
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
                    if key in ("obux", "aws") and isinstance(value, dict):  # nested blocks merge per key
                        merged["defaults"][key] = {**(merged["defaults"].get(key) or {}), **value}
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
                 if is_research_path(f.get("filename")) and f.get("status") != "removed"]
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


def read_schema(s, token, cloud, with_code=False):
    """(schema, error) of research/config.<cloud>.schema.json; with_code adds GitHub's status (404: the ref doesn't
    have this cloud)."""
    code, raw = github("GET", f"/repos/{s['BENCHMARKLE_REPO']}/contents/{schema_path(cloud)}?ref={urllib.parse.quote(s['BENCHMARKLE_REF'])}",
                       token, raw=True)
    result = (None, f"could not read {schema_path(cloud)} ({code}).")
    if code == 200:
        try:
            result = (raw if isinstance(raw, dict) else json.loads(raw), "")
        except ValueError:
            result = (None, f"{schema_path(cloud)} isn't valid JSON.")
    return result + (code,) if with_code else result


def read_catalogue(s, token, cloud):
    """(catalogue, error) of docs/<cloud>/test-scenario-catalogue.md."""
    text = repo_text(s, token, catalogue_path(cloud))
    if text is None:
        return None, f"{catalogue_path(cloud)} isn't in the repository."
    try:
        return parse_catalogue(text), ""
    except (ValueError, KeyError, TypeError) as err:
        return None, f"could not read the catalogue ({err}); start blank or from an existing file."


def claude_state():
    key = read_env(CREDENTIALS_FILE).get("SAVED_ANTHROPIC_API_KEY", "")
    sdk = os.path.exists(CLAUDE_HELPER) and subprocess.run([CLAUDE_PYTHON, "-c", "import anthropic"], capture_output=True).returncode == 0 \
        if os.path.exists(CLAUDE_PYTHON) else False
    return {"available": bool(key) and sdk, "key": bool(key), "sdk": sdk}


def cmd_builder_context(_):
    s = settings()
    token = need_token(s)
    repo, ref = s["BENCHMARKLE_REPO"], s["BENCHMARKLE_REF"]
    blob = f"https://github.com/{repo}/blob/{urllib.parse.quote(ref)}"
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=10) as pool:
        jobs = {("schema", c): pool.submit(read_schema, s, token, c, True) for c in CLOUDS}
        jobs.update({("catalogue", c): pool.submit(read_catalogue, s, token, c) for c in CLOUDS})
        jobs[("account", "azure")] = pool.submit(azure_account)
        jobs[("account", "aws")] = pool.submit(aws_account)
        jobs[("account", "gcp")] = pool.submit(gcp_account)
        jobs["gcp_regions"] = pool.submit(gcp_regions, s)
        jobs["research"] = pool.submit(research_files, s, token)
        jobs["prs"] = pool.submit(my_research_prs, s, token)
        jobs["missing"] = pool.submit(missing_or_all, s)
        jobs["claude"] = pool.submit(claude_state)
        done = {k: f.result() for k, f in jobs.items()}
    clouds = {}
    for cloud in CLOUDS:
        schema, schema_error, code = done[("schema", cloud)]
        catalogue, catalogue_error = done[("catalogue", cloud)]
        available = code != 404  # the configured ref has no research/config.<cloud>.schema.json: not offered
        if not available:
            schema_error, catalogue, catalogue_error = "", None, ""
        account = done[("account", cloud)]
        if account and cloud == "azure":
            account = {k: account[k] for k in ("user", "subscription", "subscription_id")}
        if cloud == "azure":
            regions = azure_locations() if account else []
        elif cloud == "aws":
            regions = aws_regions()
        else:
            regions = done["gcp_regions"]
        clouds[cloud] = {
            "label": CLOUD_LABELS[cloud], "available": available,
            "unavailable_reason": "" if available else f"benchmarkle {ref} has no {CLOUD_LABELS[cloud]} support yet",
            "schema": schema, "schema_error": schema_error,
            "catalogue": catalogue, "catalogue_error": catalogue_error,
            "builtin_defaults": BUILTIN_DEFAULTS[cloud],
            "docs": {"readme": f"{blob}/docs/{cloud}/README.md", "catalogue": f"{blob}/{catalogue_path(cloud)}",
                     "limits": f"{blob}/docs/{cloud}/framework-limits.md"},
            "account": account, "regions": regions,
            "ready": not done["missing"][cloud], "missing": done["missing"][cloud],
        }
    return {"ok": True, "repo": repo, "ref": ref, "login": s.get("GITHUB_LOGIN", ""),
            "environment": s.get("BENCHMARKLE_ENV", ""), "clouds": clouds,
            "shared_docs": {"index": f"{blob}/docs/README.md", "designing": f"{blob}/docs/designing-a-research.md",
                            "limits": f"{blob}/docs/framework-limits.md"},
            "research": done["research"], "prs": done["prs"], "default_execution": DEFAULT_EXECUTION,
            "influx_placeholder": INFLUX_PLACEHOLDER, "claude": done["claude"],
            "environment_missing": done["missing"]["environment"],
            # Before multi-cloud (Azure only): kept for a Research Builder page that doesn't read "clouds" yet.
            "schema": clouds["azure"]["schema"], "schema_error": clouds["azure"]["schema_error"],
            "catalogue": clouds["azure"]["catalogue"], "catalogue_error": clouds["azure"]["catalogue_error"],
            "builtin_defaults": BUILTIN_DEFAULTS["azure"], "azure": clouds["azure"]["account"],
            "locations": clouds["azure"]["regions"],
            "docs": {"designing-a-research": f"{blob}/docs/designing-a-research.md",
                     "test-scenario-catalogue": f"{blob}/{catalogue_path('azure')}",
                     "framework-limits": f"{blob}/docs/framework-limits.md"}}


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
    """Ask Claude to design a research from a description, using benchmarkle's own guides for the cloud; then check
    the result with the builder's rules and let Claude repair it once if needed."""
    s = settings()
    token = need_token(s)
    key = read_env(CREDENTIALS_FILE).get("SAVED_ANTHROPIC_API_KEY", "")
    if not key:
        raise Fail("Save an Anthropic API key first (Setup > Anthropic API key).")
    if not os.path.exists(CLAUDE_PYTHON):
        raise Fail("The Anthropic SDK isn't installed yet: run Maintenance > Run Full Appliance Update.")
    cloud = str(data.get("cloud") or "azure")
    if cloud not in CLOUDS:
        raise Fail("Pick Azure, AWS or GCP.")
    need_available(s, cloud)
    prompt = str(data.get("prompt", "")).strip()
    if len(prompt) < 10:
        raise Fail("Describe what you want to test (a sentence or two).")
    if len(prompt) > 8000:
        raise Fail("The description is too long (8000 characters at most).")
    current = data.get("current") if isinstance(data.get("current"), dict) else None
    docs = {}
    for path in guide_paths(cloud):
        text = repo_text(s, token, path)
        if text is None:
            raise Fail(f"could not read {path} from the repository.")
        docs[path] = text
    schema = json.loads(docs[schema_path(cloud)])
    if cloud == "azure":
        regions = [l.get("display") for l in azure_locations()]
        account = (azure_account() or {}).get("subscription") or ""
    elif cloud == "aws":
        regions = [f"{r['name']} ({r['display']})" for r in aws_regions()]
        account = (aws_account() or {}).get("account_id") or ""
    else:
        regions = [f"{r['name']} ({r['display']})" for r in gcp_regions(s)]
        account = gcp_project(s) or ""
    context = {"cloud": cloud, "existing_ids": [r.get("id") for r in research_files(s, token) if r.get("id")],
               "locations": regions, "account": account}
    out = run_claude({"mode": "design", "cloud": cloud, "prompt": prompt, "docs": docs, "context": context, "current": current}, key)
    usage = [out.get("usage") or {}]

    def check(cfg):
        found = blocking_problems(cfg, schema)
        if cloud_of(cfg) != cloud:
            found.append(f"research.cloud must be {cloud if cloud != 'azure' else 'azure (or left out)'}")
        return found

    problems = check(out["research"])
    if out["research"].get("research", {}).get("id") in context["existing_ids"]:
        problems.append(f"research.id {out['research']['research']['id']} is already used")
    repaired = False
    if problems:
        fixed = run_claude({"mode": "repair", "cloud": cloud, "prompt": prompt, "docs": docs, "context": context,
                            "current": out["research"], "problems": problems}, key)
        usage.append(fixed.get("usage") or {})
        fixed_problems = check(fixed["research"])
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
    if not is_research_path(path):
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
    """The merged settings of every scenario (benchmarkle's Merge-ScenarioSetting): the cloud's built-in defaults,
    then "defaults", then the scenario; nested blocks (obux, and aws on AWS) merge per key."""
    out = []
    cloud = cloud_of(cfg)
    cloud = cloud if cloud in CLOUDS else "azure"
    builtin, nested = BUILTIN_DEFAULTS[cloud], NESTED[cloud]
    defaults = cfg.get("defaults") if isinstance(cfg.get("defaults"), dict) else {}
    for sc in cfg.get("scenarios") or []:
        if not isinstance(sc, dict):
            continue
        eff = {**{k: v for k, v in builtin.items() if k not in nested},
               **{k: v for k, v in defaults.items() if k != "name" and k not in nested},
               **{k: v for k, v in sc.items() if k not in nested}}
        for key in nested:
            eff[key] = {**builtin[key], **(defaults.get(key) if isinstance(defaults.get(key), dict) else {}),
                        **(sc.get(key) if isinstance(sc.get(key), dict) else {})}
        out.append(eff)
    return out


def aws_volume_problems(sc):
    """benchmarkle's Test-ScenarioSetting rules for the merged AWS root volume of one scenario."""
    a = sc.get("aws") or {}
    kind = a.get("root_volume_type")
    has_iops, has_tp = a.get("root_volume_iops") is not None, a.get("root_volume_throughput") is not None
    where, found = f"scenario {sc.get('name')}", []
    if kind in ("io1", "io2") and not has_iops:
        found.append(f"{where}: aws.root_volume_iops is required for root_volume_type {kind}")
    if kind == "gp2" and has_iops:
        found.append(f"{where}: aws.root_volume_iops is not allowed with root_volume_type gp2 (set IOPS per scenario, not in defaults, to compare volume types)")
    if kind != "gp3" and has_tp:
        found.append(f"{where}: aws.root_volume_throughput is only allowed with root_volume_type gp3 (not {kind})")
    return found


def gcp_disk_problems(sc):
    """benchmarkle's Test-ScenarioSetting rules for the merged GCP boot disk and zone of one scenario."""
    g = sc.get("gcp") or {}
    kind = g.get("boot_disk_type")
    has_iops, has_tp = g.get("boot_disk_iops") is not None, g.get("boot_disk_throughput") is not None
    where, found = f"scenario {sc.get('name')}", []
    if kind == "pd-extreme" and not has_iops:
        found.append(f"{where}: gcp.boot_disk_iops is required for boot_disk_type pd-extreme")
    if kind in ("pd-balanced", "pd-ssd", "pd-standard") and has_iops:
        found.append(f"{where}: gcp.boot_disk_iops is not allowed with boot_disk_type {kind} (set IOPS per scenario, not in defaults, to compare disk types)")
    if kind != "hyperdisk-balanced" and has_tp:
        found.append(f"{where}: gcp.boot_disk_throughput is only allowed with boot_disk_type hyperdisk-balanced (not {kind})")
    zone = g.get("zone")
    if isinstance(zone, str) and zone and not zone.startswith(f"{sc.get('location')}-"):
        found.append(f"{where}: gcp.zone {zone} is not a zone of location {sc.get('location')}")
    return found


def blocking_problems(cfg, schema):
    """What stops a research from being submitted: the cloud's schema, then the rules across merged settings."""
    if not isinstance(cfg, dict):
        return ["the research must be a JSON object"]
    problems = schema_errors(schema, cfg) if schema else []
    cloud = cloud_of(cfg)
    if cloud not in CLOUDS:
        problems.append(f"research.cloud must be aws or gcp, or left out for Azure (not {cloud})")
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
        if cloud == "aws":
            problems += aws_volume_problems(sc)
            continue
        if cloud == "gcp":
            problems += gcp_disk_problems(sc)
            continue
        if sc.get("os_disk_placement", "None") != "None" and (sc.get("os_disk_type") != "Standard_LRS" or sc.get("os_disk_caching") != "ReadOnly"):
            problems.append(f"scenario {sc.get('name')}: an ephemeral OS disk needs os_disk_type Standard_LRS and os_disk_caching ReadOnly")
        if sc.get("os_disk_type") == "PremiumV2_LRS":
            problems.append(f"scenario {sc.get('name')}: PremiumV2_LRS can't be an OS disk")
    text = json.dumps(cfg)
    if re.search(r"github_pat_|ghp_[A-Za-z0-9]{20}|sk-ant-|-----BEGIN|AKIA[0-9A-Z]{16}|\"private_key\"", text):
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


def azure_check(cfg):
    """Read-only Azure checks for the builder: image SKUs, VM sizes (restrictions, vCPUs, local disks) and quota."""
    s = settings()
    if not os.path.exists("/usr/bin/az"):
        raise Fail("The Azure CLI isn't installed yet: run Maintenance > Run Full Appliance Update.")
    r = az("account", "show", "-o", "json", timeout=30)
    if r.returncode != 0:
        raise Fail("Not signed in to Azure: sign in under Cloud Providers > Azure first.")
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
    return {"ok": True, "cloud": "azure", "account": account.get("name"), "subscription": account.get("name"),
            "subscription_id": account.get("id"), "results": results,
            "sizes": {f"{k[0]}|{k[1]}": v for k, v in sizes.items()}}


def check_cached(key, ttl, fetch):
    """fetch() -> (value, error), kept for ttl seconds in the state directory when it succeeded."""
    folder = os.path.join(STATE_DIR, "check-cache")
    path = os.path.join(folder, re.sub(r"[^A-Za-z0-9._-]", "_", key)[:200] + ".json")
    try:
        if time.time() - os.path.getmtime(path) < ttl:
            return json.load(open(path, encoding="utf-8")), None
    except (OSError, ValueError):
        pass
    value, err = fetch()
    if not err:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(value, fh)
    return value, err


def aws_check(cfg):
    """Read-only AWS checks for the builder, per region: the AMI filter resolves (newest match), the instance types are
    offered (vCPUs, memory, architecture, EBS limits), the On-Demand Standard vCPU quota fits the largest scenario,
    and the root volume settings are within EBS's limits."""
    if not aws_bin():
        raise Fail("The AWS CLI isn't installed yet: run Maintenance > Run Full Appliance Update.")
    account = aws_account()
    if not account:
        raise Fail("Not signed in to AWS (or the sign-in expired): sign in under Cloud Providers > AWS first.")
    acct = account["account_id"]
    scenarios = effective_scenarios(cfg)
    regions = sorted({str(sc.get("location", "")) for sc in scenarios})
    bad = [r for r in regions if not AWS_REGION_RE.match(r)]
    if bad:
        raise Fail(f"{', '.join(bad)} isn't an AWS region name (such as eu-central-1).")
    results, jobs = [], {}

    def ami(region, owner, name):
        return check_cached(f"ami-{acct}-{region}-{owner}-{name}", 6 * 3600, lambda: aws_json(
            "ec2", "describe-images", "--region", region, "--owners", owner, "--filters", f"Name=name,Values={name}",
            "--query", "sort_by(Images,&CreationDate)[-1].{name:Name,id:ImageId,arch:Architecture,created:CreationDate}",
            timeout=90))

    def types(region, names):
        def fetch():
            offered, err = aws_json("ec2", "describe-instance-type-offerings", "--region", region, "--location-type", "region",
                                    "--filters", f"Name=instance-type,Values={','.join(names)}",
                                    "--query", "InstanceTypeOfferings[].InstanceType", timeout=60)
            if err:
                return None, err
            info, err = aws_json("ec2", "describe-instance-types", "--region", region,
                                 "--filters", f"Name=instance-type,Values={','.join(names)}",
                                 "--query", "InstanceTypes[].{name:InstanceType,vcpus:VCpuInfo.DefaultVCpus,"
                                            "memory_mib:MemoryInfo.SizeInMiB,arch:ProcessorInfo.SupportedArchitectures,"
                                            "ebs:EbsInfo.EbsOptimizedInfo}", timeout=60)
            if err:
                return None, err
            return {"offered": sorted(offered or []), "info": {i["name"]: i for i in info or []}}, None
        return check_cached(f"types-{acct}-{region}-{'_'.join(sorted(names))}", 86400, fetch)

    def quota(region):
        return check_cached(f"quota-{acct}-{region}-{AWS_STANDARD_QUOTA}", 600, lambda: aws_json(
            "service-quotas", "get-service-quota", "--region", region, "--service-code", "ec2",
            "--quota-code", AWS_STANDARD_QUOTA, "--query", "Quota.Value", timeout=60))

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as pool:
        for region in regions:
            here = [sc for sc in scenarios if sc["location"] == region]
            for sc in here:
                a = sc["aws"]
                key = ("ami", region, str(a.get("ami_owner")), str(a.get("ami_name")))
                if key not in jobs:
                    jobs[key] = pool.submit(ami, *key[1:])
            jobs[("types", region)] = pool.submit(types, region, sorted({str(sc["vm_size"]) for sc in here}))
            jobs[("quota", region)] = pool.submit(quota, region)
        done = {k: f.result() for k, f in jobs.items()}

    amis = {}
    for (kind, region, *rest), (value, err) in done.items():
        if kind != "ami":
            continue
        owner, name = rest
        label = f"AMI {name} (owner {owner}) in {region}"
        if err:
            results.append({"level": "fail", "text": f"{label}: could not look it up ({err[:160]})"})
        elif not value or not value.get("name"):
            results.append({"level": "fail", "text": f"{label}: no image matches (deprecated AMIs don't count; check the name and the owner)"})
        else:
            amis[(region, owner, name)] = value
            results.append({"level": "ok", "text": f"{label}: newest match {value['name']} ({value.get('arch')})"})

    sizes = {}
    for region in regions:
        value, err = done[("types", region)]
        here = [sc for sc in scenarios if sc["location"] == region]
        for name in sorted({str(sc["vm_size"]) for sc in here}):
            if err:
                results.append({"level": "warn", "text": f"{name} in {region}: could not check ({err[:160]})"})
                continue
            info = value["info"].get(name)
            if name not in value["offered"] or not info:
                results.append({"level": "fail", "text": f"{name} in {region}: not offered in this region"})
                continue
            ebs = info.get("ebs") or {}
            sizes[(region, name.lower())] = {
                "name": name, "vcpus": int(info.get("vcpus") or 0), "memory_gib": round((info.get("memory_mib") or 0) / 1024, 1),
                "arch": info.get("arch") or [], "ebs_baseline_iops": ebs.get("BaselineIops"), "ebs_max_iops": ebs.get("MaximumIops"),
                "ebs_baseline_mbps": ebs.get("BaselineThroughputInMBps"), "ebs_max_mbps": ebs.get("MaximumThroughputInMBps")}
            s_ = sizes[(region, name.lower())]
            results.append({"level": "ok", "text": f"{name} in {region}: offered, {s_['vcpus']} vCPUs, {s_['memory_gib']:g} GiB"})
        for sc in here:
            a, info = sc["aws"], sizes.get((region, str(sc["vm_size"]).lower()))
            image = amis.get((region, str(a.get("ami_owner")), str(a.get("ami_name"))))
            if info and image and image.get("arch") and info["arch"] and image["arch"] not in info["arch"]:
                results.append({"level": "fail", "text": f"scenario {sc.get('name')}: the AMI is {image['arch']}, {sc['vm_size']} runs "
                                                         f"{'/'.join(info['arch'])} (Windows needs x86_64)"})

    # quota: scenarios run one at a time, so the largest scenario per region must fit
    for region in regions:
        need, other = 0, set()
        for sc in scenarios:
            info = sizes.get((region, str(sc["vm_size"]).lower()))
            if sc["location"] != region or not info:
                continue
            family = str(sc["vm_size"]).split(".")[0]
            if AWS_STANDARD_FAMILY_RE.match(family):
                need = max(need, info["vcpus"] * int(sc["vm_count"]))
            else:
                other.add(family)
        for family in sorted(other):
            results.append({"level": "warn", "text": f"quota for {family} in {region}: not checked (only the On-Demand Standard "
                                                     "A, C, D, H, I, M, R, T, Z quota is); check it in the Service Quotas console"})
        if not need:
            continue
        limit, err = done[("quota", region)]
        if err or limit is None:
            results.append({"level": "warn", "text": f"vCPU quota in {region}: could not read ({(err or 'no value')[:160]})"})
            continue
        limit = int(float(limit))
        results.append({"level": "ok" if need <= limit else "fail",
                        "text": f"On-Demand Standard vCPU quota in {region}: largest scenario needs {need} of {limit} "
                                "(instances already running there count against it)"})

    # root volume: EBS limits (AWS checks them only at deploy time) and the instance type's EBS limits
    fine = {}
    for sc in scenarios:
        a, where = sc["aws"], f"scenario {sc.get('name')}"
        kind, size = a.get("root_volume_type"), sc.get("os_disk_size_gb")
        limits = EBS_LIMITS.get(kind)
        iops = a.get("root_volume_iops")
        tp = a.get("root_volume_throughput")
        if kind == "gp3":
            iops, tp = iops or 3000, tp or 125
        if not limits or not isinstance(iops, int) or not isinstance(size, int):
            continue
        lo, hi = limits["iops"]
        text = f"{where}: {kind} {size} GiB, {iops} IOPS" + (f", {tp} MB/s" if kind == "gp3" else "")
        if not lo <= iops <= hi:
            results.append({"level": "fail", "text": f"{text}: {kind} allows {lo}-{hi} IOPS"})
        elif iops > limits["per_gib"] * size:
            results.append({"level": "fail", "text": f"{text}: {kind} allows at most {limits['per_gib']} IOPS per GiB "
                                                     f"({limits['per_gib'] * size} for {size} GiB): raise os_disk_size_gb"})
        elif kind == "gp3" and isinstance(tp, int) and not limits["throughput"][0] <= tp <= limits["throughput"][1]:
            results.append({"level": "fail", "text": f"{text}: gp3 allows {limits['throughput'][0]}-{limits['throughput'][1]} MB/s"})
        elif kind == "gp3" and isinstance(tp, int) and tp > iops * limits["mbps_per_iops"]:
            results.append({"level": "fail", "text": f"{text}: gp3 allows at most 0.25 MB/s per IOPS ({int(iops * 0.25)} MB/s "
                                                     f"at {iops} IOPS)"})
        else:
            info = sizes.get((sc["location"], str(sc["vm_size"]).lower())) or {}
            caps = [f"{info['ebs_baseline_iops']} IOPS" if info.get("ebs_baseline_iops") and iops > info["ebs_baseline_iops"] else "",
                    f"{info['ebs_baseline_mbps']:g} MB/s" if info.get("ebs_baseline_mbps") and kind == "gp3" and tp > info["ebs_baseline_mbps"] else ""]
            caps = [c for c in caps if c]
            if caps:
                results.append({"level": "warn", "text": f"{text}: above the EBS baseline of {sc['vm_size']} ({', '.join(caps)}; it bursts "
                                                         "above it for 30 minutes at most), so the instance may cap the volume"})
            else:
                fine.setdefault(text.split(": ", 1)[1], []).append(str(sc.get("name")))
    for volume, names in fine.items():
        results.append({"level": "ok", "text": f"scenario{'s' if len(names) > 1 else ''} {', '.join(names)}: {volume}: within EBS limits"})
    return {"ok": True, "cloud": "aws", "account": acct, "arn": account.get("arn"), "results": results,
            "sizes": {f"{k[0]}|{k[1]}": v for k, v in sizes.items()}}


def gcp_check(cfg):
    """Read-only Google Cloud checks for the builder, per region: the image (family or pinned name) resolves and fits
    the boot disk, the machine types are offered in an UP zone of the region (vCPUs, memory, architecture), the
    regional CPU quotas (total and the series') fit the largest scenario, and the boot disk type suits the series."""
    if not gcloud_bin():
        raise Fail("The Google Cloud CLI isn't installed yet: run Maintenance > Run Full Appliance Update.")
    account = gcp_account()
    if not account:
        raise Fail("Not signed in to Google Cloud (or the sign-in expired): sign in under Cloud Providers > Google Cloud first.")
    s = settings()
    project = gcp_project(s, account)
    scenarios = effective_scenarios(cfg)
    regions = sorted({str(sc.get("location", "")) for sc in scenarios})
    bad = [r for r in regions if not GCP_REGION_RE.match(r)]
    if bad:
        raise Fail(f"{', '.join(bad)} isn't a GCP region name (such as europe-west4).")
    results, jobs, user = [], {}, account["account"]
    if not project:
        results.append({"level": "warn", "text": "machine types, zones and quota not checked: no GCP project yet "
                                                 "(Cloud Providers > Google Cloud creates it, or set one with gcloud)"})

    def image(img_project, family, name):
        args = (["compute", "images", "describe", name] if name else ["compute", "images", "describe-from-family", family])
        return check_cached(f"gcp-image-{user}-{img_project}-{name or 'family-' + family}", 6 * 3600, lambda: gcloud_json(
            *args, "--project", img_project, "--format=json(name,architecture,diskSizeGb,status)", timeout=90))

    def machine_types(region, names):
        plain = [n for n in names if "-custom-" not in n]
        if not plain:
            return {}, None
        return check_cached(f"gcp-types-{project}-{region}-{'_'.join(plain)}", 86400, lambda: gcloud_json(
            "compute", "machine-types", "list", "--project", project,
            f"--filter=zone~^{region}- AND name=({' '.join(plain)})",
            "--format=json(name,zone,guestCpus,memoryMb,architecture)", timeout=120))

    def zones(region):
        return check_cached(f"gcp-zones-{project}-{region}", 3600, lambda: gcloud_json(
            "compute", "zones", "list", "--project", project, f"--filter=name~^{region}- AND status=UP",
            "--format=json(name)", timeout=60))

    def quotas(region):
        return check_cached(f"gcp-quota-{project}-{region}", 600, lambda: gcloud_json(
            "compute", "regions", "describe", region, "--project", project, "--format=json(quotas)", timeout=60))

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=6) as pool:
        for sc in scenarios:
            g = sc["gcp"]
            key = ("image", str(g.get("image_project")), str(g.get("image_family")), str(g.get("image") or ""))
            if key not in jobs:
                jobs[key] = pool.submit(image, *key[1:])
        if project:
            for region in regions:
                here = [sc for sc in scenarios if sc["location"] == region]
                jobs[("types", region)] = pool.submit(machine_types, region, sorted({str(sc["vm_size"]) for sc in here}))
                jobs[("zones", region)] = pool.submit(zones, region)
                jobs[("quota", region)] = pool.submit(quotas, region)
        done = {k: f.result() for k, f in jobs.items()}

    images = {}
    for key, (value, err) in done.items():
        if key[0] != "image":
            continue
        _, img_project, family, name = key
        label = f"image {name} (project {img_project})" if name else f"image family {family} (project {img_project})"
        if err:
            results.append({"level": "fail", "text": f"{label}: not found ({err[:160]})"})
            continue
        images[key[1:]] = value or {}
        arch = (value or {}).get("architecture") or "X86_64"
        results.append({"level": "ok" if arch == "X86_64" else "fail",
                        "text": f"{label}: {'newest ' if not name else ''}{(value or {}).get('name')} ({arch}, {(value or {}).get('diskSizeGb')} GB)"})
    for sc in scenarios:
        g = sc["gcp"]
        img = images.get((str(g.get("image_project")), str(g.get("image_family")), str(g.get("image") or "")))
        try:
            need_gb = int((img or {}).get("diskSizeGb") or 0)
        except (TypeError, ValueError):
            need_gb = 0
        if need_gb and isinstance(sc.get("os_disk_size_gb"), int) and sc["os_disk_size_gb"] < need_gb:
            results.append({"level": "fail", "text": f"scenario {sc.get('name')}: os_disk_size_gb {sc['os_disk_size_gb']} is smaller "
                                                     f"than the image ({need_gb} GB)"})

    sizes = {}
    for region in (regions if project else []):
        here = [sc for sc in scenarios if sc["location"] == region]
        up, zerr = done[("zones", region)]
        up = {z.get("name") for z in up or []}
        value, err = done[("types", region)]
        offered = {}
        for item in (value or []):
            zone = str(item.get("zone", "")).rsplit("/", 1)[-1]
            entry = offered.setdefault(item["name"], {"name": item["name"], "vcpus": int(item.get("guestCpus") or 0),
                                                      "memory_gib": round((item.get("memoryMb") or 0) / 1024, 1),
                                                      "arch": [item.get("architecture") or "X86_64"], "zones": []})
            if not up or zone in up:
                entry["zones"].append(zone)
        for name in sorted({str(sc["vm_size"]) for sc in here}):
            if "-custom-" in name:
                m = re.match(r"^([a-z0-9]+)-custom-(\d+)-(\d+)", name)
                if m:
                    sizes[(region, name)] = {"name": name, "vcpus": int(m.group(2)), "memory_gib": round(int(m.group(3)) / 1024, 1),
                                             "arch": ["X86_64"], "zones": []}
                results.append({"level": "warn", "text": f"{name} in {region}: custom machine type, availability not checked"})
                continue
            if err:
                results.append({"level": "warn", "text": f"{name} in {region}: could not check ({err[:160]})"})
                continue
            info = offered.get(name)
            if not info or not info["zones"]:
                results.append({"level": "fail", "text": f"{name} in {region}: not offered in an UP zone of this region"})
                continue
            sizes[(region, name)] = info
            arm = info["arch"][0] == "ARM64"
            results.append({"level": "fail" if arm else "ok",
                            "text": f"{name} in {region}: {'Arm64, no Windows' if arm else 'offered'}, {info['vcpus']} vCPUs, "
                                    f"{info['memory_gib']:g} GB (zones {', '.join(sorted(info['zones']))})"})
        for sc in here:
            zone = sc["gcp"].get("zone")
            info = sizes.get((region, str(sc["vm_size"])))
            if zone and info and info["zones"] and zone not in info["zones"]:
                results.append({"level": "fail", "text": f"scenario {sc.get('name')}: {sc['vm_size']} isn't offered in zone {zone} "
                                                         f"(or the zone isn't UP); it is in {', '.join(sorted(info['zones']))}"})
        # quota: scenarios run one at a time, so the largest scenario must fit
        qvalue, qerr = done[("quota", region)]
        if qerr:
            results.append({"level": "warn", "text": f"quota in {region}: could not read ({qerr[:160]})"})
            continue
        q = {x.get("metric"): x for x in (qvalue or {}).get("quotas") or []}
        needs = {}
        for sc in here:
            info = sizes.get((region, str(sc["vm_size"])))
            if not info:
                continue
            n = int(sc["vm_count"])
            series = str(sc["vm_size"]).split("-")[0].upper()
            for metric, amount in (("CPUS", info["vcpus"] * n), (f"{series}_CPUS", info["vcpus"] * n), ("IN_USE_ADDRESSES", n)):
                needs[metric] = max(needs.get(metric, 0), amount)
            disk = {"pd-balanced": "SSD_TOTAL_GB", "pd-ssd": "SSD_TOTAL_GB", "pd-standard": "DISKS_TOTAL_GB"}.get(sc["gcp"].get("boot_disk_type"))
            if disk and isinstance(sc.get("os_disk_size_gb"), int):
                needs[disk] = max(needs.get(disk, 0), sc["os_disk_size_gb"] * n)
        for metric, need in needs.items():
            if metric not in q:
                continue
            free = int(float(q[metric].get("limit") or 0) - float(q[metric].get("usage") or 0))
            results.append({"level": "ok" if need <= free else "fail",
                            "text": f"quota {metric} in {region}: largest scenario needs {need}, {free} of {int(float(q[metric].get('limit') or 0))} free"})

    # boot disk: machine series support, and provisioned performance (Google checks the exact limits at deploy time)
    fine = {}
    for sc in scenarios:
        g, where = sc["gcp"], f"scenario {sc.get('name')}"
        kind, series = g.get("boot_disk_type"), str(sc["vm_size"]).split("-")[0]
        text = f"{kind} {sc.get('os_disk_size_gb')} GB" + (f", {g['boot_disk_iops']} IOPS" if g.get("boot_disk_iops") else "") \
            + (f", {g['boot_disk_throughput']} MB/s" if g.get("boot_disk_throughput") else "")
        if series in GCP_HYPERDISK_ONLY and not str(kind).startswith("hyperdisk"):
            results.append({"level": "fail", "text": f"{where}: {series.upper()} machine types support Hyperdisk only, not {kind}"})
        elif series in GCP_PD_ONLY and str(kind).startswith("hyperdisk"):
            results.append({"level": "fail", "text": f"{where}: {series.upper()} machine types support pd-* boot disks only, not {kind}"})
        elif kind == "pd-extreme" and isinstance(sc.get("os_disk_size_gb"), int) and sc["os_disk_size_gb"] < 500:
            results.append({"level": "warn", "text": f"{where}: {text}: pd-extreme disks are usually 500 GB or larger; Google checks it at deploy time"})
        elif kind == "hyperdisk-balanced" and isinstance(g.get("boot_disk_iops"), int) and isinstance(sc.get("os_disk_size_gb"), int) \
                and g["boot_disk_iops"] > 500 * sc["os_disk_size_gb"]:
            results.append({"level": "warn", "text": f"{where}: {text}: more than 500 IOPS per GB; Google checks the limits at deploy time"})
        else:
            fine.setdefault(text, []).append(str(sc.get("name")))
    for disk, names in fine.items():
        results.append({"level": "ok", "text": f"scenario{'s' if len(names) > 1 else ''} {', '.join(names)}: {disk}: no boot disk problem found"})
    return {"ok": True, "cloud": "gcp", "account": user, "project": project, "results": results,
            "sizes": {f"{k[0]}|{k[1]}": v for k, v in sizes.items()}}


def cmd_cloud_check(data):
    """Read-only checks of a research in its own cloud (research.cloud)."""
    cfg = data.get("file")
    if not isinstance(cfg, dict):
        raise Fail("No research to check.")
    cloud = cloud_of(cfg)
    if cloud == "aws":
        return aws_check(cfg)
    if cloud == "azure":
        return azure_check(cfg)
    if cloud == "gcp":
        need_available(settings(), "gcp")
        return gcp_check(cfg)
    raise Fail(f"research.cloud '{cloud}' isn't a cloud the appliance can check (azure, aws or gcp).")


def cmd_submit_research(data):
    """Branch, commit and pull request for a research file from the builder; then validate it on the branch."""
    s = settings()
    token = need_token(s)
    repo, login = s["BENCHMARKLE_REPO"], s.get("GITHUB_LOGIN", "")
    cfg, mode = data.get("file"), str(data.get("mode", "new"))
    if not isinstance(cfg, dict) or mode not in ("new", "edit", "update"):
        raise Fail("Nothing to submit.")
    cloud = cloud_of(cfg)
    schema, schema_error = read_schema(s, token, cloud if cloud in CLOUDS else "azure")
    if schema_error:
        raise Fail(schema_error)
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
            note = " Validation skipped: set up your environment first (Setup > GitHub access > Set up environment)."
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
    "cloud-check": cmd_cloud_check, "azure-check": cmd_cloud_check, "submit-research": cmd_submit_research, "pr-status": cmd_pr_status, "claude-research": cmd_claude_research,
    "research-prs": cmd_research_prs,
    "aws-login": cmd_aws_login, "aws-login-code": cmd_aws_login_code, "aws-cancel": cmd_aws_cancel,
    "aws-regions": cmd_aws_regions, "aws-setup": cmd_aws_setup,
    "gcp-login": cmd_gcp_login, "gcp-login-code": cmd_gcp_login_code, "gcp-cancel": cmd_gcp_cancel,
    "gcp-regions": cmd_gcp_regions, "gcp-billing": cmd_gcp_billing, "gcp-setup": cmd_gcp_setup,
    "nutanix-discover": cmd_nutanix_discover, "nutanix-setup": cmd_nutanix_setup, "nutanix-remove": cmd_nutanix_remove,
    "runner-setup": cmd_runner_setup, "runner-remove": cmd_runner_remove,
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
