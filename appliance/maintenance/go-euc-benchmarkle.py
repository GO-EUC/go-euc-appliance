#!/usr/bin/env python3
"""GO-EUC appliance <-> GO-EUC/benchmarkle (the landing page's Testing section).

    go-euc-benchmarkle <command>            JSON in on stdin (secrets only ever arrive this way), JSON out

Commands:
    status                    tools, GitHub access, Claude token, environment, Azure, AWS and GCP sign-in and jobs
    set-github-token          {"token"}     check and store a GitHub token (root-only)
    clear-github-token
    set-claude-token          {"token", "member"}
                                            check and store a token from `claude setup-token` (the person's Claude Team
                                            seat; credentials.env only); member: the GO-EUC account that saved it
    clear-claude-token
    setup-environment         {"name", "obux_email"}
                                            InfluxDB bucket and token, then the person's GitHub environment
                                            with INFLUXDB_TOKEN, INFLUX_URL, INFLUX_ORG, OBUX_EMAIL, S3_*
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
    cloud-signout             {"cloud"}     remove the appliance's sign-in to azure, aws or gcp (Google's is revoked)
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
    onprem-keep-shared        {"removed", "dry_run"}
                                            run by the Nutanix, vSphere and Proxmox VE removals after their teardown:
                                            while another on-prem platform is set up, put back the shared settings
                                            (TF_STATE_DIR, IMAGE_ADMIN_USERNAME/PASSWORD, the ONPREM_ENVIRONMENTS entry)
    runner-setup                            build the runner image (once) and register this appliance's self-hosted
                                            runner go-euc-<environment> (labels benchmarkle, benchmarkle-<environment>)
    runner-remove                           stop and unregister the runner (the Terraform state folder is kept)
    research-list                           research files in the repository (with their cloud)
    run-research              {"config" or "file", "validate_only", "analyse"}
                                            start the Research workflow in the person's environment: "config" is a file in
                                            the repository (research/x.json), "file" a whole research as an object, checked
                                            like submit-research and sent along without a commit or pull request
    runs                                    recent Research runs of the person's environment
    run-progress              {"id"}        one of those runs, job by job (status and current step)
    builder-context                         Research Builder: per cloud schema, catalogue, defaults, account and
                                            regions; research files, your open PRs
    research-file             {"path", "branch"}   one research file (from the configured ref, or a research/* branch)
    cloud-check               {"file"}      read-only checks of a research in its cloud (Azure: images, VM sizes,
                                            quota, ephemeral disks; AWS: AMI, instance types, vCPU quota, volume;
                                            GCP: image, machine types and zones, CPU/IP/disk quota, boot disk;
                                            Nutanix, with "username"/"password" of a check account the first time:
                                            cluster, subnet, memory, threads, container, images and ISO links)
    azure-check               {"file"}      alias of cloud-check
    submit-research           {"file", "mode": new|edit|update, "path", "branch", "pr_title", "pr_body", "validate"}
                                            branch + commit + pull request, then a validate-only run on the branch
    pr-status                 {"number"}    review state of a research pull request (waiting, approved, changes, merged)
    research-prs                            your research pull requests (open, or closed in the last 30 days)
    claude-research           {"prompt", "cloud", "current"}   Claude designs a research from a description, with
                                            the guides of that cloud: Claude Code as an agent on the saved Claude seat
                                            (go-euc-claude-agent.py)
    claude-progress                         the agent's steps for the design that runs now (or ran last)
    check-research            {"file"}      the builder's checks of a research file (schema and rules) and a summary (title,
                                            cloud, scenarios, VMs), no cloud calls

Runs as root (the landing page's API backend runs as root). Settings: /etc/go-euc/benchmarkle.env.
"""

import base64
import glob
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
MAX_INPUT_CHARS = 65535  # what GitHub accepts for all inputs of a workflow_dispatch together
CLOUDS = ("azure", "aws", "gcp")
CLOUD_LABELS = {"azure": "Azure", "aws": "AWS", "gcp": "GCP", "nutanix": "Nutanix", "vsphere": "vSphere", "proxmox": "Proxmox VE"}
CLOUD_NAMES = {"azure": "Azure", "aws": "AWS", "gcp": "Google Cloud", "nutanix": "Nutanix CE", "vsphere": "VMware vSphere",
               "proxmox": "Proxmox VE"}  # in sentences and Setup card titles
# What a research can run on: the clouds plus the on-prem hypervisors (the Research Builder and Ask Claude)
RESEARCH_CLOUDS = ("azure", "aws", "gcp", "nutanix", "vsphere", "proxmox")
# On-prem hypervisors: their jobs run on this appliance's self-hosted runner
ONPREM = ("nutanix", "vsphere", "proxmox")
# What a real run needs in the environment (benchmarkle main): step 1 writes ENV_VARS and ENV_SECRETS (both clouds),
# scripts/<cloud>/Setup.ps1 writes AZURE_VARS, AWS_VARS or GCP_VARS (a run of a research needs the variables of its
# cloud; AWS_RESEARCH_REGIONS is optional).
ENV_VARS = ("INFLUX_URL", "INFLUX_ORG", "OBUX_EMAIL")  # OBUX quits within seconds without an email
ENV_SECRETS = ("INFLUXDB_TOKEN",)
# Also written by step 1, for uploads to the appliance's S3 storage: the variables S3_ENDPOINT, S3_BUCKET and S3_REGION, the
# secrets S3_ACCESS_KEY and S3_SECRET_KEY. Not in the lists above: a run doesn't need them.
S3_CMD = "/usr/local/bin/go-euc-s3.py"
AZURE_VARS = ("AZURE_CLIENT_ID", "AZURE_TENANT_ID", "AZURE_SUBSCRIPTION_ID", "TF_STATE_RG", "TF_STATE_STORAGE", "TF_STATE_CONTAINER")
AWS_VARS = ("AWS_ROLE_ARN", "AWS_REGION", "TF_STATE_BUCKET")
GCP_VARS = ("GCP_PROJECT_ID", "GCP_WORKLOAD_IDENTITY_PROVIDER", "GCP_SERVICE_ACCOUNT", "GCP_STATE_BUCKET")
# Nutanix CE (on-prem): what scripts/nutanix/Setup.ps1 writes that a real run needs (the ISO variables: at least one
# OS ISO, checked by Setup itself; the storage container is optional)
NUTANIX_VARS = ("NUTANIX_ENDPOINT", "NUTANIX_PORT", "NUTANIX_INSECURE", "NUTANIX_USERNAME", "NUTANIX_CLUSTER",
                "NUTANIX_SUBNET", "NUTANIX_VIRTIO_ISO", "TF_STATE_DIR")
NUTANIX_SECRETS = ("NUTANIX_PASSWORD", "IMAGE_ADMIN_USERNAME", "IMAGE_ADMIN_PASSWORD")
# VMware vSphere (on-prem): what scripts/vsphere/Setup.ps1 writes that a real run needs (at least one OS ISO, checked by
# Setup itself; VSPHERE_FOLDER has a default)
VSPHERE_VARS = ("VSPHERE_SERVER", "VSPHERE_INSECURE", "VSPHERE_USER", "VSPHERE_DATACENTER", "VSPHERE_HOST",
                "VSPHERE_DATASTORE", "VSPHERE_NETWORK", "TF_STATE_DIR")
VSPHERE_SECRETS = ("VSPHERE_PASSWORD", "IMAGE_ADMIN_USERNAME", "IMAGE_ADMIN_PASSWORD")
# Proxmox VE (on-prem): what scripts/proxmox/Setup.ps1 writes that a real run needs (at least one OS ISO, checked by
# Setup itself; PROXMOX_VLAN is optional)
PROXMOX_VARS = ("PROXMOX_ENDPOINT", "PROXMOX_INSECURE", "PROXMOX_API_TOKEN_ID", "PROXMOX_NODE", "PROXMOX_STORAGE",
                "PROXMOX_ISO_STORAGE", "PROXMOX_BRIDGE", "PROXMOX_VIRTIO_ISO", "TF_STATE_DIR")
PROXMOX_SECRETS = ("PROXMOX_API_TOKEN", "IMAGE_ADMIN_USERNAME", "IMAGE_ADMIN_PASSWORD")
CLOUD_VARS = {"azure": AZURE_VARS, "aws": AWS_VARS, "gcp": GCP_VARS, "nutanix": NUTANIX_VARS + NUTANIX_SECRETS,
              "vsphere": VSPHERE_VARS + VSPHERE_SECRETS, "proxmox": PROXMOX_VARS + PROXMOX_SECRETS}
CLOUD_LABELS_ALL = {"nutanix": "Nutanix", "vsphere": "vSphere", "proxmox": "Proxmox VE"}  # hypervisors next to CLOUDS, for the availability check
RUNNER_CMD = "/usr/local/bin/go-euc-runner.sh"
RUNNER_IMAGE = "go-euc/benchmarkle-runner:latest"
TF_STATE_DIR = "/var/lib/go-euc/tfstate"
ISO_CMD = "/usr/local/bin/go-euc-iso.py"
APPLIANCE_LOGIN_FILE = "/opt/influx-grafana/appliance-login.env"  # APPLIANCE_LOGIN_USER / _PASSWORD (first boot)
NUTANIX_CHECKS = os.path.join(STATE_DIR, "nutanix-checks.json")
VSPHERE_CHECKS = os.path.join(STATE_DIR, "vsphere-checks.json")
PROXMOX_CHECKS = os.path.join(STATE_DIR, "proxmox-checks.json")
# Proxmox VE: the setup's root login is used once (Setup.ps1 -CreateToken makes benchmarkle@pve!benchmarkle, whose secret
# only GitHub keeps). With the same login the appliance makes its own read-only token (PVEAuditor) for monitoring and
# the Research Builder's check, and keeps that one.
PROXMOX_MONITOR_USER = "goeuc-monitor@pve"
PROXMOX_MONITOR_TOKEN = "appliance"
PROXMOX_CHECK_TOKEN_ID_KEY = "SAVED_PROXMOX_CHECK_TOKEN_ID"
PROXMOX_CHECK_TOKEN_KEY = "SAVED_PROXMOX_CHECK_TOKEN"
# Monitoring: an on-prem setup also starts the hypervisor's Telegraf collector (go-euc-collector.sh), with the setup
# account, unless the collector is already on. The same account becomes the Research Builder's check account.
COLLECTOR_CMD = "/usr/local/bin/go-euc-collector.sh"
# The Research Builder's vSphere check signs in with its own vCenter account (read-only is enough), root-only in
# CREDENTIALS_FILE; the setup's account password is a GitHub secret only.
VSPHERE_CHECK_USER_KEY = "SAVED_VSPHERE_CHECK_USER"
VSPHERE_CHECK_PASSWORD_KEY = "SAVED_VSPHERE_CHECK_PASSWORD"
VSPHERE_NAME_RE = re.compile(r"^[^\x00-\x1f\[\]/]{1,80}$")  # datacenter, host, datastore, port group and folder names
# The Research Builder's Nutanix check signs in with its own Prism Central account, root-only in CREDENTIALS_FILE: GitHub
# secrets can't be read back, and the appliance never keeps the setup's admin password. A read-only account (Prism Viewer)
# is enough and recommended (docs/security.md). Saved by the first check that works, removed by Remove.
PRISM_CHECK_USER_KEY = "SAVED_NUTANIX_CHECK_USER"
PRISM_CHECK_PASSWORD_KEY = "SAVED_NUTANIX_CHECK_PASSWORD"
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
        "vsphere-setup": "goeuc-benchmarkle-vsphere-setup", "vsphere-remove": "goeuc-benchmarkle-vsphere-remove",
        "proxmox-setup": "goeuc-benchmarkle-proxmox-setup", "proxmox-remove": "goeuc-benchmarkle-proxmox-remove",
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
CLAUDE_AGENT = "/usr/local/bin/go-euc-claude-agent.py"
CLAUDE_TOKEN_KEY = "SAVED_CLAUDE_CODE_OAUTH_TOKEN"  # credentials.env, never config.txt
CLAUDE_MEMBER_KEY = "SAVED_CLAUDE_MEMBER"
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
    # No location: a research without one runs on the environment's NUTANIX_CLUSTER
    "nutanix": {
        "vm_count": 1, "vm_size": "4vcpu-16gb", "image_sku": "windows-server-2025", "os_disk_size_gb": 128,
        "nutanix": {"cores_per_socket": 1}, "obux": {"email": "", "timeout_minutes": 60},
    },
    # $ProxmoxDefaults; no location (PROXMOX_NODE) and no storage (PROXMOX_STORAGE): the environment's
    "proxmox": {
        "vm_count": 1, "vm_size": "4vcpu-16gb", "image_sku": "windows-server-2025", "os_disk_size_gb": 128,
        "proxmox": {"clone": "linked", "disk_cache": "none", "disk_aio": "io_uring", "disk_iothread": True, "disk_discard": True,
                    "disk_ssd": True, "cpu_type": "x86-64-v2-AES", "numa": False, "cpu_limit": 0, "cpu_units": 100},
        "obux": {"email": "", "timeout_minutes": 60},
    },
    # $VsphereDefaults; no location (VSPHERE_HOST) and no datastore (VSPHERE_DATASTORE): the environment's
    "vsphere": {
        "vm_count": 1, "vm_size": "4vcpu-16gb", "image_sku": "windows-server-2025", "os_disk_size_gb": 128,
        "vsphere": {"clone": "linked", "disk_provisioning": "thin", "disk_iops_limit": 0, "cpu_reservation_mhz": 0,
                    "cpu_limit_mhz": -1, "cpu_shares": "normal", "memory_reservation": False, "latency_sensitivity": "normal"},
        "obux": {"email": "", "timeout_minutes": 60},
    },
}
NESTED = {"azure": ("obux",), "aws": ("obux", "aws"), "gcp": ("obux", "gcp"), "nutanix": ("obux", "nutanix"),
          "vsphere": ("obux", "vsphere"), "proxmox": ("obux", "proxmox")}
NUTANIX_SIZE_RE = re.compile(r"^([1-9][0-9]?)vcpu-([1-9][0-9]{0,2})gb$")  # benchmarkle's NutanixVmSizePattern
# Image prefix (the OS) -> the appliance's ISO slot, its NUTANIX_ISO_* variable and the smallest OS disk (the image's
# disk_size_gb in packer/nutanix/<prefix>/variables.pkr.hcl)
NUTANIX_OS = {
    "windows-server-2022": ("windows_server_2022", "NUTANIX_ISO_WS2022", 40),
    "windows-server-2025": ("windows_server_2025", "NUTANIX_ISO_WS2025", 40),
    "windows-desktop-11": ("windows_11", "NUTANIX_ISO_WIN11", 64),
}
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
    need_tools("az")  # status checks for az first; an action gets it installed now
    return subprocess.run(["az", *args], capture_output=True, text=True, timeout=timeout, env=env)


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
    need_tools("aws")  # status checks for it first; an action gets it installed now
    exe = aws_bin()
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
    need_tools("gcloud")  # status checks for it first; an action gets it installed now
    exe = gcloud_bin()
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


def github_pages(path, key, token):
    """Every item of a paged GitHub list (body[key]); None if GitHub refuses. Environment variables come 30 a page at
    most, and an environment set up for every cloud and Nutanix has more than 30."""
    items, page = [], 1
    while True:
        code, body = github("GET", f"{path}?per_page=30&page={page}", token)
        if code != 200 or not isinstance(body, dict):
            return None
        batch = body.get(key) or []
        items += batch
        if len(batch) < 30 or len(items) >= int(body.get("total_count") or 0) or page >= 10:
            return items
        page += 1


def environment_missing(s, token, slug):
    """What a real run needs that the environment lacks: {"environment": [...], "azure": [...], "aws": [...]}, or None
    if GitHub can't tell. AWS_RESEARCH_REGIONS is optional, so not listed. OBUX_EMAIL is required: OBUX started with
    an empty /email: quits within seconds and writes nothing, on any InfluxDB."""
    base = f"/repos/{s['BENCHMARKLE_REPO']}/environments/{slug}"
    variables, secrets = github_pages(f"{base}/variables", "variables", token), github_pages(f"{base}/secrets", "secrets", token)
    if variables is None or secrets is None:
        return None
    values = {v.get("name"): v.get("value") for v in variables if v.get("value")}
    present = set(values) | {v.get("name") for v in secrets}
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


def workflow_features(s, token, ref):
    """What the Research workflow of a benchmarkle ref can do: config_json (it takes a whole research as input) and
    self_hosted (every job, validate only too, runs on the environment's self-hosted runner). None: GitHub can't tell."""
    text = repo_text(s, token, f".github/workflows/{WORKFLOW}", ref) if token else None
    if text is None:
        return {"config_json": None, "self_hosted": None}
    text = text.replace("\r\n", "\n")
    plan = re.search(r"^  plan:\n(.*?)(?=^  \S|\Z)", text, re.S | re.M)
    runs_on = re.search(r"^    runs-on:(.*(?:\n     .*)*)", plan.group(1), re.M) if plan else None
    return {"config_json": bool(re.search(r"^      config_json:", text, re.M)),
            "self_hosted": bool(runs_on and "self-hosted" in runs_on.group(1))}


def workflow_status(s, token):
    """workflow_features of the configured ref for the pages, kept for 10 minutes (starting a run reads it live)."""
    cache = os.path.join(STATE_DIR, "workflow-" + re.sub(r"[^A-Za-z0-9._-]", "_", f"{s['BENCHMARKLE_REPO']}-{s['BENCHMARKLE_REF']}") + ".json")
    try:
        if time.time() - os.path.getmtime(cache) < 600:
            return json.load(open(cache, encoding="utf-8"))
    except (OSError, ValueError):
        pass
    found = workflow_features(s, token, s["BENCHMARKLE_REF"])
    if None not in found.values():
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        with open(cache, "w", encoding="utf-8") as fh:
            json.dump(found, fh)
    return found


PLATFORM_NAMES = {"proxmox": "Proxmox VE", "hyperv": "Hyper-V", "xcpng": "XCP-ng"}  # for the update notice


def unsupported_platforms(s, token):
    """Platforms benchmarkle's configured ref has (research/config.<x>.schema.json) that this appliance doesn't know:
    a sign that the appliance needs an update. Kept for 10 minutes; [] without a token or when GitHub can't tell."""
    if not token:
        return []
    cache = os.path.join(STATE_DIR, "platforms-" + re.sub(r"[^A-Za-z0-9._-]", "_", f"{s['BENCHMARKLE_REPO']}-{s['BENCHMARKLE_REF']}") + ".json")
    try:
        if time.time() - os.path.getmtime(cache) < 600:
            return json.load(open(cache, encoding="utf-8"))
    except (OSError, ValueError):
        pass
    code, listing = github("GET", f"/repos/{s['BENCHMARKLE_REPO']}/contents/research?ref={urllib.parse.quote(s['BENCHMARKLE_REF'])}", token)
    if code != 200 or not isinstance(listing, list):
        return []
    names = sorted({m.group(1) for item in listing for m in [re.match(r"^config\.([a-z0-9_-]+)\.schema\.json$", item.get("name", ""))] if m})
    found = [{"id": n, "name": PLATFORM_NAMES.get(n, n)} for n in names if n not in RESEARCH_CLOUDS]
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
        f_unsupported = pool.submit(unsupported_platforms, s, s.get("GITHUB_TOKEN"))
        f_workflow = pool.submit(workflow_status, s, s.get("GITHUB_TOKEN"))
        pub, tools, account, aws_acct, missing = f_pub.result(), f_tools.result(), f_az.result(), f_aws.result(), f_missing.result()
        gcp_acct, avail = f_gcp.result(), f_avail.result()
        nutanix = nutanix_status(s, missing, avail)
        vsphere = vsphere_status(s, missing, avail)
        proxmox = proxmox_status(s, missing, avail)
        runner = runner_status(s)
    retire_anthropic_key()
    cred = read_env(CREDENTIALS_FILE)
    seat = cred.get(CLAUDE_TOKEN_KEY, "")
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
        "claude": {"configured": bool(seat), "hint": f"...{seat[-4:]}" if len(seat) > 8 else "",
                   "member": cred.get(CLAUDE_MEMBER_KEY, ""), "installed": os.access("/opt/go-euc/claude/bin/claude", os.X_OK)},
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
        # Platforms benchmarkle has that this appliance doesn't know: the landing page asks for an appliance update
        "unsupported_platforms": f_unsupported.result(),
        "vsphere": vsphere,
        "proxmox": proxmox,
        "runner": runner,
        # What benchmarkle's Research workflow can do on the configured ref (workflow_features)
        "workflow": f_workflow.result(),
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


def retire_anthropic_key():
    """Earlier releases kept an Anthropic API key (Setup > 4) for Ask Claude and the analysis: Claude Code on the
    member's GO-EUC Team seat replaced it. Forget a saved key once, here and in config.txt. A copy in a GitHub
    environment stays until the person removes it there."""
    if "SAVED_ANTHROPIC_API_KEY" in read_env(CREDENTIALS_FILE):
        upsert_env(CREDENTIALS_FILE, {"SAVED_ANTHROPIC_API_KEY": None})
        config_txt_section("Anthropic", None)


def agent(command, data=None, timeout=120):
    """go-euc-claude-agent.py; the token only travels on stdin."""
    try:
        r = subprocess.run([CLAUDE_AGENT, command], input=json.dumps(data or {}), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Fail("Claude took too long to answer: try again, or ask for a smaller research.")
    except OSError as err:
        raise Fail(f"The Claude agent isn't on the appliance yet ({err}): run Maintenance > Run Full Appliance Update.")
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise Fail(f"The Claude agent failed: {(r.stderr or r.stdout).strip()[-300:]}")
    if not out.get("ok"):
        raise Fail(out.get("message") or "The Claude agent failed.")
    return out


def cmd_set_claude_token(data):
    token = str(data.get("token", "")).strip()
    member = str(data.get("member", "")).strip()
    if not re.fullmatch(r"sk-ant-oat[A-Za-z0-9_-]{20,300}", token):
        raise Fail("That doesn't look like a token from `claude setup-token` (sk-ant-oat...).")
    out = agent("check-token", {"token": token}, timeout=300)
    upsert_env(CREDENTIALS_FILE, {CLAUDE_TOKEN_KEY: token, CLAUDE_MEMBER_KEY: member or None})
    return {"ok": True, "message": f"Claude token saved and checked (Claude Code {out.get('version') or 'installed'})."
                                    " The Research Builder's Ask Claude now runs as an agent on this seat."}


def cmd_clear_claude_token(_):
    upsert_env(CREDENTIALS_FILE, {CLAUDE_TOKEN_KEY: None, CLAUDE_MEMBER_KEY: None})
    return {"ok": True, "message": "Claude token removed from the appliance. Revoke it in your Claude account settings too."}


def set_secret(repo, slug, name, value):
    need_tools("gh")
    try:
        r = subprocess.run(["gh", "secret", "set", name, "--env", slug, "--repo", repo], input=value,
                           capture_output=True, text=True, env=gh_env(), timeout=60)
    except FileNotFoundError:
        raise Fail("The GitHub CLI isn't on the appliance: run Maintenance > Run Full Appliance Update.")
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
    perms = [{"action": action, "resource": {"type": "buckets", "id": ids[b], "orgID": org["id"]}}
             for b in BUCKETS for action in ("read", "write")]
    stale = None
    if token_id and token and s.get("INFLUX_TOKEN_ENV") == slug:
        code, auth, _ = influx("GET", f"/api/v2/authorizations/{token_id}")
        if code == 200 and auth.get("status") == "active":
            # Reused only while it still reads and writes every bucket as it is now (a bucket made again has a new id).
            have = {(p.get("action"), (p.get("resource") or {}).get("id")) for p in auth.get("permissions", [])}
            if all((p["action"], p["resource"]["id"]) in have for p in perms):
                return org["name"], token, created, False
            stale = token_id
    code, auth, _ = influx("POST", "/api/v2/authorizations",
                           {"orgID": org["id"], "description": f"benchmarkle {slug} (read/write Tests, Performance, OBUX)",
                            "permissions": perms})
    if code not in (200, 201):
        raise Fail(f"could not create the InfluxDB token ({code}).")
    save_settings(INFLUX_TOKEN_ID=auth["id"], INFLUX_TOKEN=auth["token"], INFLUX_TOKEN_ENV=slug)
    if stale:  # the appliance's own earlier token for this environment, replaced in GitHub right after this
        influx("DELETE", f"/api/v2/authorizations/{stale}")
    return org["name"], auth["token"], created, True


def s3_upload_key(slug):
    """The environment's own access key for the S3 storage: (key, "") or (None, why not)."""
    try:
        r = subprocess.run([S3_CMD, "upload-key", f"benchmarkle {slug}"], capture_output=True, text=True, timeout=120)
        out = json.loads(r.stdout or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as err:
        return None, str(err)
    return (out, "") if out.get("ok") else (None, out.get("message") or r.stderr.strip()[-200:])


def cmd_setup_environment(data):
    name = " ".join(str(data.get("name", "")).split())
    slug = slugify(name)
    if not name or not SLUG_RE.match(slug):
        raise Fail("Enter your full name (letters, digits and spaces; it becomes the environment name, max 30 characters).")
    email = str(data.get("obux_email", "")).strip()
    if not email:  # OBUX started without one quits within seconds and writes nothing
        raise Fail("Enter the OBUX contact email: OBUX doesn't run without one (it quits within seconds).")
    if not EMAIL_RE.match(email):
        raise Fail("The OBUX email address isn't valid.")
    s = settings()
    token, repo = need_token(s), s["BENCHMARKLE_REPO"]
    need_tools("gh")  # the secrets; installed now if it's missing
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
    variables = {"INFLUX_URL": pub["PUBLIC_BASE"], "INFLUX_ORG": org, "OBUX_EMAIL": email}
    for var, value in variables.items():
        set_variable(repo, slug, token, var, value)
        steps.append(f"variable {var} = {value}")
    s3, why = s3_upload_key(slug)
    if s3:
        set_secret(repo, slug, "S3_ACCESS_KEY", s3["access_key"])
        set_secret(repo, slug, "S3_SECRET_KEY", s3["secret_key"])
        steps.append(("created" if s3["new"] else "reused") + f" the S3 access key for this environment (read/write bucket {s3['bucket']})")
        steps.append("secrets S3_ACCESS_KEY and S3_SECRET_KEY set")
        for var, value in {"S3_ENDPOINT": pub["PUBLIC_BASE"], "S3_BUCKET": s3["bucket"], "S3_REGION": s3["region"]}.items():
            set_variable(repo, slug, token, var, value)
            steps.append(f"variable {var} = {value}")
    else:  # research runs don't need it
        steps.append(f"note: no S3 settings, the S3 storage doesn't answer ({why}). Run Set up environment again once it does")
    local = runner_local()
    if local.get("registered") and (local.get("runner") or {}).get("environment") == slug:
        set_variable(repo, slug, token, RUNNER_VARIABLE, "true")
        steps.append(f"variable {RUNNER_VARIABLE} = true (the analysis runs on this appliance's runner)")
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
    need_tools("az")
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
    need_tools("gh")
    target = os.path.join(STATE_DIR, f"repo-{cloud}")
    subprocess.run(["rm", "-rf", "--one-file-system", target, CLONE_DIR], capture_output=True)
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    clone = subprocess.run(["gh", "repo", "clone", s["BENCHMARKLE_REPO"], target, "--", "--depth", "1",
                            "--branch", s["BENCHMARKLE_REF"], "-q"], capture_output=True, text=True, env=gh_env(), timeout=120)
    if clone.returncode != 0:
        raise Fail(f"could not download {s['BENCHMARKLE_REPO']}: {clone.stderr.strip()[:200]}")
    return target


TOOL_NAMES = {"pwsh": "PowerShell", "az": "the Azure CLI", "gh": "the GitHub CLI", "gcloud": "the Google Cloud CLI",
              "aws": "the AWS CLI", "claude": "Claude Code"}
INSTALL_TOOLS = "/usr/local/bin/go-euc-install-test-tools.sh"
INSTALL_UNIT = "goeuc-install-test-tools"  # one install at a time, in its own unit: a slow apt run is never cut off
INSTALL_WAIT = 230  # seconds an action waits for it (the page's request times out after 300)


def tool_present(tool):
    if tool == "aws":
        return bool(aws_bin())
    if tool == "claude":
        return os.access("/opt/go-euc/claude/bin/claude", os.X_OK)
    return bool(shutil.which(tool))


def unit_active(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def need_tools(*tools):
    """The tools an action needs. A missing one (first boot or an update couldn't install it) is installed now, with
    go-euc-install-test-tools.sh --only; the action goes on when that's done within INSTALL_WAIT."""
    missing = [t for t in tools if not tool_present(t)]
    if not missing:
        return
    if "docker" in missing:
        raise Fail("Docker isn't available on the appliance: run Maintenance > Run Full Appliance Update.")
    names = " and ".join(TOOL_NAMES.get(t, t) for t in missing)
    log = os.path.join(STATE_DIR, "install-tools.log")
    deadline, started = time.time() + INSTALL_WAIT, False
    while True:
        if unit_active(INSTALL_UNIT):  # ours, or another action's install: wait for it
            if time.time() > deadline:
                raise Fail(f"Installing {names} on the appliance takes a little longer (once): try again in a minute.")
            time.sleep(2)
            continue
        missing = [t for t in tools if not tool_present(t)]
        if not missing or started:
            break
        os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
        subprocess.run(["systemctl", "reset-failed", INSTALL_UNIT], capture_output=True)
        r = subprocess.run(["systemd-run", "--unit", INSTALL_UNIT, "--collect", "--quiet", "/bin/bash", "-c",
                            f"{shlex.quote(INSTALL_TOOLS)} --only {shlex.join(missing)} >{shlex.quote(log)} 2>&1"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            raise Fail(f"{names[0].upper() + names[1:]} isn't installed, and installing it didn't start: {r.stderr.strip()[:200]}")
        started = True
        time.sleep(1)
    missing = [t for t in tools if not tool_present(t)]
    if missing:
        try:
            tail = " ".join(l.strip() for l in open(log, encoding="utf-8").read().splitlines()[-4:] if l.strip())[-300:]
        except OSError:
            tail = ""
        names = " and ".join(TOOL_NAMES.get(t, t) for t in missing)
        raise Fail(f"Could not install {names} on the appliance{': ' + tail if tail else ''}. Check that it reaches the "
                   "internet (Microsoft, GitHub and Google's package servers), or run Maintenance > Run Full Appliance Update.")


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


def cmd_cloud_signout(data):
    """Removes the appliance's sign-in to a cloud. The sign-ins are only needed for Setup.ps1 and the Research Builder's
    read-only checks, so signing out after setup leaves nothing on the appliance an attacker could use in that cloud."""
    cloud = str(data.get("cloud", ""))
    jobs = {"azure": ("azure-login", "azure-setup"), "aws": ("aws-login", "aws-setup"), "gcp": ("gcp-login", "gcp-setup")}
    if cloud not in jobs:
        raise Fail("Pick Azure, AWS or Google Cloud.")
    if any(job_status(j)["state"] == "running" for j in jobs[cloud]):
        raise Fail(f"A {CLOUD_NAMES[cloud]} sign-in or setup is running: wait for it, or Cancel it first.")
    if cloud == "azure":
        az("logout", timeout=60)
        az("account", "clear", timeout=60)
        for name in ("msal_token_cache.json", "msal_token_cache.bin", "msal_http_cache.bin", "service_principal_entries.json"):
            try:
                os.remove(os.path.join(AZURE_CONFIG_DIR, name))
            except OSError:
                pass
        for cache in glob.glob(os.path.join(STATE_DIR, "vm-sizes-*.json")) + [os.path.join(STATE_DIR, "locations.json")]:
            try:
                os.remove(cache)
            except OSError:
                pass
        left = azure_account()
    elif cloud == "aws":
        if aws_bin():
            aws("logout", timeout=60)
        for sub in ("login", "cli"):  # the sign-in session and the credentials cached from it
            shutil.rmtree(os.path.join(AWS_DIR, ".aws", sub, "cache"), ignore_errors=True)
        left = aws_account()
    else:
        if gcloud_bin():
            gcloud("auth", "revoke", "--all", "--quiet", timeout=60)  # also revokes the tokens at Google
            gcloud("auth", "application-default", "revoke", "--quiet", timeout=60)
        left = gcp_account()
    if left:
        raise Fail(f"The appliance is still signed in to {CLOUD_NAMES[cloud]}: try again, or see the job log.")
    return {"ok": True, "message": f"Signed out of {CLOUD_NAMES[cloud]}: the appliance keeps no {CLOUD_NAMES[cloud]} "
                                   "sign-in now. Sign in again for Setup.ps1 or the Research Builder's check."}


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
        raise Fail("Enter the Prism Central password.")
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
    if code == 403 and path != "/users/me":
        raise Fail(f"Prism Central didn't let {conn['username']} read {path} (HTTP 403): the account needs at least the "
                   "Prism Viewer role.")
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


def prism_clusters(conn):
    """(Prism Element clusters, Prism Central entries) registered to Prism Central: [{name, uuid, version}]."""
    clusters, pcs = [], []
    for e in prism_list(conn, "cluster"):
        services = dig(e, "status.resources.config.service_list") or []
        item = {"name": str(dig(e, "spec.name", "status.name") or ""), "uuid": str(dig(e, "metadata.uuid") or ""),
                "version": str(dig(e, "status.resources.config.build.version") or ""),
                "address": str(dig(e, "spec.resources.network.external_ip", "status.resources.network.external_ip") or "")}
        (pcs if "PRISM_CENTRAL" in services else clusters).append(item)
    return clusters, pcs


def prism_subnets(conn, clusters):
    """Subnets with their cluster; "ambiguous" when the name is on its cluster more than once (Setup.ps1 refuses it)."""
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
    for sn in subnets:
        sn["ambiguous"] = sum(1 for o in subnets if o["name"] == sn["name"] and o["cluster_uuid"] == sn["cluster_uuid"]) > 1
    return subnets


def prism_containers(conn):
    containers = []
    for row in prism_groups(conn, "storage_container", ["container_name", "cluster", "cluster_name",
                                                        "storage.free_bytes", "storage.user_free_bytes"]):
        free = to_int(row.get("storage.free_bytes"))
        containers.append({"name": str(row.get("container_name") or ""), "uuid": row["entity_id"],
                           "cluster_uuid": str(row.get("cluster") or ""), "cluster_name": str(row.get("cluster_name") or ""),
                           "free_bytes": free if free is not None else to_int(row.get("storage.user_free_bytes"))})
    return containers


def prism_capacity(conn, clusters):
    """Adds free_memory_bytes, threads and hosts to each cluster (None when Prism Central doesn't tell)."""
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


def cmd_nutanix_discover(data):
    conn = prism_conn(data)
    user = prism(conn, "GET", "/users/me")
    clusters, pcs = prism_clusters(conn)
    if not pcs:
        raise Fail(f"{conn['host']} answers like Prism Element, not Prism Central: enter Prism Central's address "
                   f"(benchmarkle needs Prism Central, {PC_PROVEN} recommended).")
    if not clusters:
        raise Fail("Prism Central has no Prism Element cluster registered: register the CE cluster first.")
    subnets = prism_subnets(conn, clusters)
    containers, notes = [], []
    try:
        containers = prism_containers(conn)
    except Fail as err:
        notes.append(f"Storage containers couldn't be listed ({err}); the cluster's default container is used.")
    try:  # capacity per cluster, for information (Test-Environment.ps1 checks it per research)
        prism_capacity(conn, clusters)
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


def runner_container_args(clone, script="scripts/nutanix/Setup.ps1", secrets=("NUTANIX_PASSWORD",), mounts=()):
    """docker run for a one-off container of the runner image: the clone read-only, the state folder, as the runner
    user. Secrets are named only (-e NAME): their values come from the job's environment, never the command line."""
    args = ["docker", "run", "--rm", "--user", "1001", "-v", f"{clone}:/src:ro", "-v", f"{TF_STATE_DIR}:{TF_STATE_DIR}",
            "-w", "/src", "-e", "GH_TOKEN", "-e", "GH_PROMPT_DISABLED=1", "-e", "NO_COLOR=1"]
    for name in tuple(secrets) + ("IMAGE_ADMIN_USERNAME", "IMAGE_ADMIN_PASSWORD"):
        args += ["-e", name]
    for host_path, container_path in mounts:
        args += ["-v", f"{host_path}:{container_path}:ro"]
    return args + [RUNNER_IMAGE, "pwsh", "-NoProfile", "-NonInteractive", "-File", script]


def collector_setup(kind, url, username, password, insecure, token_reissued=False):
    """Saves the hypervisor's collector settings (as the Monitoring card does) unless the collector is already on, and
    returns the job lines that start it ([] when it is kept). The collector runs all the time, so the account is kept
    root-only in /etc/go-euc/collector-<kind>.env.
    token_reissued: the setup has just made `username` (a token) again, so its old secret no longer works. A collector
    that is already on with that token at the same address then gets the new secret and is applied again."""
    path = f"/etc/go-euc/collector-{kind}.env"
    current = read_env(path)
    if current.get("COLLECTOR_ENABLED") == "true" and current.get("COLLECTOR_URL"):
        same_url = current["COLLECTOR_URL"].strip().rstrip("/").lower() == url.strip().rstrip("/").lower()
        if token_reissued and current.get("COLLECTOR_USERNAME") == username:
            if same_url and os.path.exists(COLLECTOR_CMD):
                upsert_env(path, {"COLLECTOR_PASSWORD": password})
                return [f"echo {shlex.quote(f'==> Monitoring: the {kind} collector uses the appliance token, which was just made again: restarting it with the new secret')}",
                        f"{COLLECTOR_CMD} {kind} apply --no-wait || echo {shlex.quote('Monitoring: the collector did not start: see Monitoring on the card')}"]
            return [f"echo {shlex.quote(f'==> Monitoring: the {kind} collector watches ' + current['COLLECTOR_URL'] + ' with the appliance token; if that is this cluster under another address, save it again on the Monitoring card (the token was just made again)')}"]
        return [f"echo '==> Monitoring: the {kind} collector is already on ({current.get('COLLECTOR_URL')}): kept as it is'"]
    if not url or not os.path.exists(COLLECTOR_CMD):
        return []
    upsert_env(path, {"COLLECTOR_URL": url, "COLLECTOR_USERNAME": username, "COLLECTOR_PASSWORD": password,
                      "COLLECTOR_INSECURE_SKIP_VERIFY": "true" if insecure else "false", "COLLECTOR_ENABLED": "true"})
    who = "the read-only token" if kind == "proxmox" else "the setup account"
    return [f"echo {shlex.quote(f'==> Monitoring: starting the {kind} collector ({url}) with {who}')}",
            f"{COLLECTOR_CMD} {kind} apply --no-wait || echo {shlex.quote('Monitoring: the collector did not start: see Monitoring on the card')}"]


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
    try:  # the cluster's virtual IP: the collector talks to Prism Element, not Prism Central
        pe = next((c.get("address") for c in prism_clusters(conn)[0] if c["name"] == cluster), "")
    except Fail:
        pe = ""
    monitor = collector_setup("nutanix", f"https://{pe}:9440" if pe else "", conn["username"], conn["password"], conn["insecure"])
    upsert_env(CREDENTIALS_FILE, {PRISM_CHECK_USER_KEY: conn["username"], PRISM_CHECK_PASSWORD_KEY: conn["password"]})
    args = ["-Name", name, "-Repo", repo, "-NonInteractive", "-Json", "-Endpoint", conn["host"], "-Port", str(conn["port"]),
            "-Insecure", "true" if conn["insecure"] else "false", "-Username", conn["username"], "-Cluster", cluster,
            "-Subnet", subnet, "-StorageContainer", container, "-StateDir", TF_STATE_DIR]
    for param, value in values.items():
        args += [f"-{param}", value]
    checks = shlex.quote(NUTANIX_CHECKS)
    script = "\n".join([
        f"rm -f {checks}",
        *monitor,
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
        onprem_keep_shared_step("nutanix"),
        f"rm -f {shlex.quote(NUTANIX_CHECKS)}",
    ])
    env = {"GH_TOKEN": token, "NUTANIX_PASSWORD": "", "IMAGE_ADMIN_USERNAME": "", "IMAGE_ADMIN_PASSWORD": ""}
    start_job("nutanix-remove", ["/bin/bash", "-c", script], env, cwd=clone)
    upsert_env(CREDENTIALS_FILE, {PRISM_CHECK_USER_KEY: None, PRISM_CHECK_PASSWORD_KEY: None})
    return {"ok": True, "message": f"Removing the Nutanix settings of '{slug}': follow it in Activity. The runner, images, "
                                   "VMs and Terraform state are left alone."}


# ----------------------------------------------------------------------------- VMware vSphere (on-prem)

VSPHERE_ISOS = {"ws2022": ("windows_server_2022", "IsoWs2022"), "ws2025": ("windows_server_2025", "IsoWs2025"),
                "win11": ("windows_11", "IsoWin11")}
DATASTORE_PATH_RE = re.compile(r"^\[[^\[\]]{1,80}\] [^\x00-\x1f]{1,250}\.iso$", re.I)


def vcenter_conn(data, password_required=True):
    raw = str(data.get("server", "")).strip()
    m = re.match(r"^(?:https?://)?\[?([^/\]\s:]+)\]?(?::(\d{1,5}))?/?$", raw)
    if not m or not PRISM_HOST_RE.match(m.group(1)):
        raise Fail("Enter vCenter's address: a host name or IP, optionally https://host (no path).")
    port = int(m.group(2) or 443)
    user = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    if not user or not PRISM_NAME_RE.match(user):
        raise Fail("Enter the vCenter user, for example benchmarkle@vsphere.local.")
    if password_required and not password:
        raise Fail("Enter the vCenter password.")
    return {"host": m.group(1), "port": port, "server": m.group(1) if port == 443 else f"{m.group(1)}:{port}",
            "username": user, "password": password, "insecure": bool(data.get("insecure", True))}


def vcenter_call(conn, method, path, token=None, timeout=30):
    """One vCenter REST call (/api, vCenter 7.0 Update 2 or newer)."""
    url = f"https://{conn['host']}:{conn['port']}/api{path}"
    headers = {"Accept": "application/json"}
    if token:
        headers["vmware-api-session-id"] = token
    else:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{conn['username']}:{conn['password']}".encode()).decode()
    try:
        return http(method, url, headers, None, timeout, verify=not conn["insecure"])
    except Fail as err:
        text = str(err)
        if "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text:
            raise Fail("vCenter's certificate isn't trusted by the appliance: tick 'Self-signed certificate' (the default "
                       "after installation).")
        raise Fail(f"Can't reach vCenter at {conn['host']}:{conn['port']} ({text.split(': ', 1)[-1]}). Check the address "
                   "and that the appliance can reach it.")


def vcenter_session(conn):
    code, body = vcenter_call(conn, "POST", "/session")
    if code == 401:
        raise Fail(f"vCenter refused the login for {conn['username']}: check the user name (with its domain, for example "
                   "benchmarkle@vsphere.local) and the password.")
    if code == 404:
        raise Fail(f"{conn['host']} has no vCenter REST API (/api): enter vCenter Server 7.0 Update 2 or newer, not an ESXi host.")
    if isinstance(body, bytes):  # the session id is a JSON string ("..."), which http() leaves as bytes
        try:
            body = json.loads(body)
        except ValueError:
            body = None
    if code not in (200, 201) or not isinstance(body, str) or not body:
        raise Fail(f"vCenter answered HTTP {code} to the login.")
    return body


def vcenter_get(conn, token, path):
    code, body = vcenter_call(conn, "GET", path, token)
    if code == 403:
        raise Fail(f"vCenter didn't let {conn['username']} read {path} (HTTP 403): the account needs at least read access.")
    if code != 200:
        raise Fail(f"vCenter answered HTTP {code} on {path}.")
    return body


def vsphere_inventory(conn):
    """Datacenters with their connected hosts (each with the datastores and port groups it has) and VM folders."""
    token = vcenter_session(conn)
    try:
        version = ""
        code, ver = vcenter_call(conn, "GET", "/appliance/system/version", token)
        if code == 200 and isinstance(ver, dict):
            version = f"{ver.get('product', 'vCenter')} {ver.get('version', '')}".strip()
        dcs = []
        for dc in vcenter_get(conn, token, "/vcenter/datacenter") or []:
            dcid = dc.get("datacenter")
            hosts = []
            for host in vcenter_get(conn, token, f"/vcenter/host?datacenters={dcid}") or []:
                hid = host.get("host")
                stores = vcenter_get(conn, token, f"/vcenter/datastore?hosts={hid}") or []
                nets = vcenter_get(conn, token, f"/vcenter/network?hosts={hid}") or []
                hosts.append({"name": host.get("name", ""), "state": host.get("connection_state", ""),
                              "power": host.get("power_state", ""),
                              "datastores": sorted(({"name": d.get("name", ""), "type": d.get("type", ""),
                                                     "free_bytes": d.get("free_space"), "capacity_bytes": d.get("capacity")}
                                                    for d in stores), key=lambda d: d["name"].lower()),
                              "networks": sorted({n.get("name", "") for n in nets if n.get("type") in
                                                  ("STANDARD_PORTGROUP", "DISTRIBUTED_PORTGROUP")} - {""}, key=str.lower)})
            folders = sorted({f.get("name", "") for f in vcenter_get(conn, token, f"/vcenter/folder?type=VIRTUAL_MACHINE&datacenters={dcid}") or []}
                             - {"", "vm", "vCLS", "Discovered virtual machine", "research"}, key=str.lower)
            dcs.append({"name": dc.get("name", ""), "hosts": sorted(hosts, key=lambda h: h["name"].lower()), "folders": folders})
        return version, dcs
    finally:
        vcenter_call(conn, "DELETE", "/session", token)


def cmd_vsphere_discover(data):
    conn = vcenter_conn(data)
    version, dcs = vsphere_inventory(conn)
    if not dcs:
        raise Fail("vCenter has no datacenter the account can see.")
    if not any(h for dc in dcs for h in dc["hosts"]):
        raise Fail("vCenter has no ESXi host the account can see.")
    s = settings()
    creds = read_env(APPLIANCE_LOGIN_FILE)
    return {"ok": True, "server": conn["server"], "user": conn["username"], "version": version, "datacenters": dcs,
            "appliance_isos": appliance_isos(), "image_admin": creds.get("APPLIANCE_LOGIN_USER", ""),
            "environment": s.get("BENCHMARKLE_ENV", ""), "saved": vsphere_saved(s)}


def vsphere_saved(s):
    try:
        isos = json.loads(s.get("VSPHERE_ISO_CHOICES") or "{}")
    except ValueError:
        isos = {}
    try:
        inventory = json.loads(s.get("VSPHERE_INVENTORY") or "[]")
    except ValueError:
        inventory = []
    return {"server": s.get("VSPHERE_SERVER", ""), "insecure": s.get("VSPHERE_INSECURE", "true") == "true",
            "username": s.get("VSPHERE_USER", ""), "datacenter": s.get("VSPHERE_DATACENTER", ""),
            "host": s.get("VSPHERE_HOST", ""), "datastore": s.get("VSPHERE_DATASTORE", ""),
            "network": s.get("VSPHERE_NETWORK", ""), "folder": s.get("VSPHERE_FOLDER", ""), "isos": isos,
            "inventory": inventory}


def vsphere_iso_values(data, isos):
    """Setup.ps1's ISO values from the wizard's choices: the appliance's versioned URL (Packer downloads it on the
    runner), a datastore path ([datastore] dir/file.iso), or ''."""
    chosen, values = {}, {}
    for key, (slot, param) in VSPHERE_ISOS.items():
        pick = (data.get("isos") or {}).get(key) or {}
        kind = str(pick.get("kind", "none"))
        if kind == "appliance":
            iso = isos.get(slot) or {}
            if not iso.get("present") or not iso.get("url"):
                raise Fail(f"{iso.get('label') or slot} isn't on the appliance yet: add it under Installation ISOs, or pick another source.")
            values[param] = iso["url"]
        elif kind == "datastore":
            path = str(pick.get("path", "")).strip()
            if not DATASTORE_PATH_RE.match(path):
                raise Fail("A datastore path looks like [datastore1] iso/windows_server_2025.iso.")
            values[param] = path
        else:
            kind, values[param] = "none", ""
        chosen[key] = {"kind": kind, "path": str(pick.get("path", "")).strip() if kind == "datastore" else ""}
    if not any(values.values()):
        raise Fail("Pick at least one Windows ISO (Server 2022, Server 2025 or Windows 11).")
    return values, chosen


def vsphere_status(s, missing, avail):
    checks = read_json_file(VSPHERE_CHECKS)
    return {"available": avail["vsphere"][0], "unavailable_reason": avail["vsphere"][1],
            "ready": not missing["vsphere"], "missing": missing["vsphere"],
            "values": {k: v for k, v in missing["values"].items() if k.startswith("VSPHERE_") or k == "TF_STATE_DIR"},
            "setup": job_status("vsphere-setup"), "remove": job_status("vsphere-remove"),
            "checks": checks if isinstance(checks, list) else None, "saved": vsphere_saved(s)}


def cmd_vsphere_setup(data):
    s = settings()
    token, repo = need_token(s), s["BENCHMARKLE_REPO"]
    slug, name = need_environment(s), s.get("BENCHMARKLE_NAME", "")
    need_available(s, "vsphere")
    if any(job_status(j)["state"] == "running" for j in ("vsphere-setup", "vsphere-remove")):
        raise Fail("A vSphere setup or removal is already running: follow it in Activity.")
    conn = vcenter_conn(data)
    picks = {k: str(data.get(k, "")).strip() for k in ("datacenter", "host", "datastore", "network", "folder")}
    picks["folder"] = picks["folder"] or "benchmarkle"
    if not all(VSPHERE_NAME_RE.match(v) for v in picks.values()):
        raise Fail("Pick the datacenter, host, datastore and port group (and a folder name without / or brackets).")
    values, chosen = vsphere_iso_values(data, appliance_isos())
    login = read_env(APPLIANCE_LOGIN_FILE)
    admin_user, admin_password = login.get("APPLIANCE_LOGIN_USER", ""), login.get("APPLIANCE_LOGIN_PASSWORD", "")
    if not admin_user or not admin_password:
        raise Fail("The appliance's login (the images' failsafe admin) can't be read from its credentials file.")
    _version, inventory = vsphere_inventory(conn)  # also checks the login before the setup job starts
    monitor = collector_setup("vsphere", f"https://{conn['server']}/sdk", conn["username"], conn["password"], conn["insecure"])
    upsert_env(CREDENTIALS_FILE, {VSPHERE_CHECK_USER_KEY: conn["username"], VSPHERE_CHECK_PASSWORD_KEY: conn["password"]})
    need_tools("docker", "gh")
    clone = fresh_clone(s, "vsphere")
    if not os.path.exists(os.path.join(clone, "scripts", "vsphere", "Setup.ps1")):
        raise Fail(f"benchmarkle {s['BENCHMARKLE_REF']} has no scripts/vsphere/Setup.ps1 yet.")
    args = ["-Name", name, "-Repo", repo, "-NonInteractive", "-Json", "-Server", conn["server"],
            "-Insecure", "true" if conn["insecure"] else "false", "-User", conn["username"],
            "-Datacenter", picks["datacenter"], "-EsxiHost", picks["host"], "-Datastore", picks["datastore"],
            "-Network", picks["network"], "-Folder", picks["folder"], "-StateDir", TF_STATE_DIR]
    for param, value in values.items():
        if value:
            args += [f"-{param}", value]
    checks = shlex.quote(VSPHERE_CHECKS)
    script = "\n".join([
        f"rm -f {checks}",
        *monitor,
        "echo '==> Runner image (built once, a few minutes)'",
        f"{RUNNER_CMD} image || exit 1",
        "echo " + shlex.quote("==> scripts/vsphere/Setup.ps1: checks vCenter, the account's privileges, the ISOs and the "
                              "runner tools; writes GitHub only when all pass"),
        f"{shlex.join(runner_container_args(clone, 'scripts/vsphere/Setup.ps1', ('VSPHERE_PASSWORD',)) + args)} >{checks}",
        "rc=$?",
        "if [ $rc -ne 0 ]; then echo \"Setup.ps1 stopped (exit code $rc): nothing was written to GitHub. See the checks in the wizard.\"; exit $rc; fi",
        "echo '==> Done: VMware vSphere is set up for this environment.'",
    ])
    env = {"GH_TOKEN": token, "VSPHERE_PASSWORD": conn["password"], "IMAGE_ADMIN_USERNAME": admin_user,
           "IMAGE_ADMIN_PASSWORD": admin_password}
    start_job("vsphere-setup", ["/bin/bash", "-c", script], env, cwd=clone)
    dc = next((d for d in inventory if d["name"] == picks["datacenter"]), {"hosts": []})
    hosts = [{"name": h["name"], "datastores": [d["name"] for d in h["datastores"]], "networks": h["networks"]}
             for h in dc["hosts"] if h["state"] == "CONNECTED"]
    save_settings(VSPHERE_SERVER=conn["server"], VSPHERE_INSECURE="true" if conn["insecure"] else "false",
                  VSPHERE_USER=conn["username"], VSPHERE_DATACENTER=picks["datacenter"], VSPHERE_HOST=picks["host"],
                  VSPHERE_DATASTORE=picks["datastore"], VSPHERE_NETWORK=picks["network"], VSPHERE_FOLDER=picks["folder"],
                  VSPHERE_ISO_CHOICES=json.dumps(chosen, separators=(",", ":")),
                  VSPHERE_INVENTORY=json.dumps(hosts, separators=(",", ":")))
    return {"ok": True, "message": f"Checking vCenter and writing environment '{slug}': follow it in Activity "
                                   "(the first time builds the runner image, a few minutes)."}


def cmd_vsphere_remove(_):
    s = settings()
    token, repo = need_token(s), s["BENCHMARKLE_REPO"]
    slug, name = need_environment(s), s.get("BENCHMARKLE_NAME", "")
    if any(job_status(j)["state"] == "running" for j in ("vsphere-setup", "vsphere-remove")):
        raise Fail("A vSphere setup or removal is already running: follow it in Activity.")
    need_tools("docker", "gh")
    clone = fresh_clone(s, "vsphere")
    if not os.path.exists(os.path.join(clone, "scripts", "vsphere", "Setup.ps1")):
        raise Fail(f"benchmarkle {s['BENCHMARKLE_REF']} has no scripts/vsphere/Setup.ps1 to remove the settings with.")
    script = "\n".join([
        f"{RUNNER_CMD} image || exit 1",
        "echo '==> scripts/vsphere/Setup.ps1 -Teardown: removes the vSphere settings of the environment'",
        shlex.join(runner_container_args(clone, "scripts/vsphere/Setup.ps1", ("VSPHERE_PASSWORD",))
                   + ["-Name", name, "-Repo", repo, "-Teardown", "-NonInteractive"]) + " || exit 1",
        onprem_keep_shared_step("vsphere"),
        f"rm -f {shlex.quote(VSPHERE_CHECKS)}",
    ])
    env = {"GH_TOKEN": token, "VSPHERE_PASSWORD": "", "IMAGE_ADMIN_USERNAME": "", "IMAGE_ADMIN_PASSWORD": ""}
    start_job("vsphere-remove", ["/bin/bash", "-c", script], env, cwd=clone)
    upsert_env(CREDENTIALS_FILE, {VSPHERE_CHECK_USER_KEY: None, VSPHERE_CHECK_PASSWORD_KEY: None})
    return {"ok": True, "message": f"Removing the vSphere settings of '{slug}': follow it in Activity. The runner, templates, "
                                   "VMs, folder, tags and Terraform state are left alone."}


# ----------------------------------------------------------------------------- Proxmox VE (on-prem)

PROXMOX_ISOS = {"ws2022": ("windows_server_2022", "IsoWs2022"), "ws2025": ("windows_server_2025", "IsoWs2025"),
                "win11": ("windows_11", "IsoWin11")}
PVE_FEDORA_VIRTIO = "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso"  # Setup.ps1's default
PVE_VOLUME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,63}:iso/[A-Za-z0-9._ -]{1,200}\.iso$", re.I)
PVE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def proxmox_conn(data, password_required=True):
    raw = str(data.get("endpoint", "")).strip()
    m = re.match(r"^(?:https?://)?\[?([^/\]\s:]+)\]?(?::(\d{1,5}))?/?$", raw)
    if not m or not PRISM_HOST_RE.match(m.group(1)):
        raise Fail("Enter a Proxmox VE node's address: a host name or IP, optionally https://host:8006.")
    port = int(m.group(2) or 8006)
    user = str(data.get("username", "") or "root@pam").strip()
    if "@" not in user:
        user += "@pam"
    password = str(data.get("password", ""))
    if not re.match(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+$", user):
        raise Fail("The user looks like root@pam.")
    if password_required and not password:
        raise Fail("Enter the root password (used once, never stored).")
    return {"host": m.group(1), "port": port, "endpoint": f"https://{m.group(1)}:{port}", "username": user,
            "password": password, "insecure": bool(data.get("insecure", True)), "ticket": "", "csrf": ""}


def pve(conn, method, path, form=None, timeout=30):
    """One Proxmox VE API call (/api2/json) with the login ticket; form-encoded parameters. Returns data."""
    url = f"{conn['endpoint']}/api2/json{path}"
    body = urllib.parse.urlencode(form).encode() if form is not None else None
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if conn.get("ticket"):
        headers["Cookie"] = f"PVEAuthCookie={conn['ticket']}"
        if method != "GET":
            headers["CSRFPreventionToken"] = conn["csrf"]
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    ctx = ssl._create_unverified_context() if conn["insecure"] else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return (json.loads(resp.read() or b"{}") or {}).get("data")
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")[:200]
        if err.code == 401 and path == "/access/ticket":
            raise Fail(f"Proxmox VE refused the login for {conn['username']}: check the user (root@pam) and the password.")
        raise Fail(f"Proxmox VE answered HTTP {err.code} on {path}: {detail or err.reason}")
    except (urllib.error.URLError, OSError) as err:
        text = str(getattr(err, "reason", err))
        if "CERTIFICATE_VERIFY_FAILED" in text or "certificate verify failed" in text:
            raise Fail("Proxmox VE's certificate isn't trusted by the appliance: tick 'Self-signed certificate' (the default).")
        raise Fail(f"Can't reach Proxmox VE at {conn['host']}:{conn['port']} ({text}). Check the address and that the appliance can reach it.")


def pve_login(conn):
    data = pve(conn, "POST", "/access/ticket", {"username": conn["username"], "password": conn["password"]})
    if not isinstance(data, dict) or not data.get("ticket"):
        raise Fail("Proxmox VE didn't return a login ticket.")
    conn["ticket"], conn["csrf"] = data["ticket"], data.get("CSRFPreventionToken", "")
    return conn


def proxmox_inventory(conn):
    """Cluster, version, the online nodes with their storages and bridges, and the CPU types."""
    pve_login(conn)
    version = (pve(conn, "GET", "/version") or {}).get("version", "")
    cluster = next((x.get("name") for x in pve(conn, "GET", "/cluster/status") or [] if x.get("type") == "cluster"), "")
    nodes = []
    for n in sorted(pve(conn, "GET", "/nodes") or [], key=lambda x: x.get("node", "")):
        node = {"name": n.get("node", ""), "status": n.get("status", ""), "cpus": n.get("maxcpu"),
                "memory_bytes": n.get("maxmem"), "free_memory_bytes": (n.get("maxmem") or 0) - (n.get("mem") or 0),
                "storages": [], "bridges": []}
        if node["status"] == "online":
            for st in pve(conn, "GET", f"/nodes/{node['name']}/storage?enabled=1") or []:
                content = set(str(st.get("content", "")).split(","))
                node["storages"].append({"name": st.get("storage", ""), "type": st.get("type", ""), "shared": bool(st.get("shared")),
                                         "images": "images" in content, "iso": "iso" in content, "free_bytes": st.get("avail")})
            node["bridges"] = sorted(x.get("iface", "") for x in pve(conn, "GET", f"/nodes/{node['name']}/network?type=any_bridge") or [])
        nodes.append(node)
    first = next((n["name"] for n in nodes if n["status"] == "online"), "")
    cpus = sorted({c.get("name", "") for c in (pve(conn, "GET", f"/nodes/{first}/capabilities/qemu/cpu") or [])} - {""}) if first else []
    return {"version": version, "cluster": cluster, "nodes": nodes, "cpu_types": cpus}


def cmd_proxmox_discover(data):
    conn = proxmox_conn(data)
    inv = proxmox_inventory(conn)
    if not any(n["status"] == "online" for n in inv["nodes"]):
        raise Fail("Proxmox VE has no online node.")
    s = settings()
    creds = read_env(APPLIANCE_LOGIN_FILE)
    return {"ok": True, "endpoint": conn["endpoint"], "user": conn["username"], **inv, "appliance_isos": appliance_isos(),
            "image_admin": creds.get("APPLIANCE_LOGIN_USER", ""), "environment": s.get("BENCHMARKLE_ENV", ""),
            "saved": proxmox_saved(s)}


def proxmox_monitor_token(conn):
    """The appliance's own read-only token (PVEAuditor on /) for monitoring and the Builder's check, made with the root
    login: (token id, secret). Proxmox shows a secret once, so an existing token is made again."""
    user, token = PROXMOX_MONITOR_USER, PROXMOX_MONITOR_TOKEN
    users = {u.get("userid") for u in pve(conn, "GET", "/access/users") or []}
    if user not in users:
        pve(conn, "POST", "/access/users", {"userid": user, "comment": "GO-EUC appliance: monitoring and checks (read-only)"})
    pve(conn, "PUT", "/access/acl", {"path": "/", "roles": "PVEAuditor", "users": user, "propagate": 1})
    try:
        pve(conn, "DELETE", f"/access/users/{urllib.parse.quote(user)}/token/{token}")
    except Fail:
        pass
    made = pve(conn, "POST", f"/access/users/{urllib.parse.quote(user)}/token/{token}",
               {"privsep": 0, "comment": "GO-EUC appliance (read-only)"}) or {}
    if not made.get("value"):
        raise Fail("Proxmox VE didn't return the monitoring token.")
    return made.get("full-tokenid") or f"{user}!{token}", made["value"]


def proxmox_saved(s):
    try:
        isos = json.loads(s.get("PROXMOX_ISO_CHOICES") or "{}")
    except ValueError:
        isos = {}
    try:
        inventory = json.loads(s.get("PROXMOX_INVENTORY") or "{}")
    except ValueError:
        inventory = {}
    return {"endpoint": s.get("PROXMOX_ENDPOINT", ""), "insecure": s.get("PROXMOX_INSECURE", "true") == "true",
            "username": s.get("PROXMOX_ROOT_USER", "root@pam"), "node": s.get("PROXMOX_NODE", ""),
            "storage": s.get("PROXMOX_STORAGE", ""), "iso_storage": s.get("PROXMOX_ISO_STORAGE", ""),
            "bridge": s.get("PROXMOX_BRIDGE", ""), "vlan": s.get("PROXMOX_VLAN", ""), "isos": isos, "inventory": inventory}


def proxmox_iso_values(data, isos):
    """Setup.ps1's ISO values: the appliance's versioned URL (the node downloads it), a volume id (local:iso/x.iso), or
    '' (none: Setup.ps1 then deletes the variable). VirtIO: Fedora's stable virtio-win (Setup's default, passed
    explicitly so an older value in the environment doesn't win) or the same choices."""
    chosen, values = {}, {}
    picks = dict(PROXMOX_ISOS, virtio=("", "VirtioIso"))
    for key, (slot, param) in picks.items():
        pick = (data.get("isos") or {}).get(key) or {}
        kind = str(pick.get("kind", "fedora" if key == "virtio" else "none"))
        if kind == "appliance" and slot:
            iso = isos.get(slot) or {}
            if not iso.get("present") or not iso.get("url"):
                raise Fail(f"{iso.get('label') or slot} isn't on the appliance yet: add it under Installation ISOs, or pick another source.")
            values[param] = iso["url"]
        elif kind == "volume":
            vol = str(pick.get("path", "")).strip()
            if not PVE_VOLUME_RE.match(vol):
                raise Fail("A Proxmox VE volume id looks like local:iso/windows_server_2025.iso.")
            values[param] = vol
        else:
            kind, values[param] = ("fedora", PVE_FEDORA_VIRTIO) if key == "virtio" else ("none", "")
        chosen[key] = {"kind": kind, "path": str(pick.get("path", "")).strip() if kind == "volume" else ""}
    if not (values["IsoWs2022"] or values["IsoWs2025"] or values["IsoWin11"]):
        raise Fail("Pick at least one Windows ISO (Server 2022, Server 2025 or Windows 11).")
    return values, chosen


def proxmox_status(s, missing, avail):
    checks = read_json_file(PROXMOX_CHECKS)
    return {"available": avail["proxmox"][0], "unavailable_reason": avail["proxmox"][1],
            "ready": not missing["proxmox"], "missing": missing["proxmox"],
            "values": {k: v for k, v in missing["values"].items() if k.startswith("PROXMOX_") or k == "TF_STATE_DIR"},
            "setup": job_status("proxmox-setup"), "remove": job_status("proxmox-remove"),
            "checks": checks if isinstance(checks, list) else None, "saved": proxmox_saved(s)}


def cmd_proxmox_setup(data):
    s = settings()
    token, repo = need_token(s), s["BENCHMARKLE_REPO"]
    slug, name = need_environment(s), s.get("BENCHMARKLE_NAME", "")
    need_available(s, "proxmox")
    if any(job_status(j)["state"] == "running" for j in ("proxmox-setup", "proxmox-remove")):
        raise Fail("A Proxmox VE setup or removal is already running: follow it in Activity.")
    conn = proxmox_conn(data)
    picks = {k: str(data.get(k, "")).strip() for k in ("node", "storage", "iso_storage", "bridge")}
    if not all(PVE_NAME_RE.match(v) for v in picks.values()):
        raise Fail("Pick the node, the storage for VM disks, the storage for ISOs and the bridge.")
    vlan = str(data.get("vlan", "") or "").strip()
    if vlan and not (vlan.isdigit() and 1 <= int(vlan) <= 4094):
        raise Fail("A VLAN tag is 1-4094, or empty for none.")
    values, chosen = proxmox_iso_values(data, appliance_isos())
    login = read_env(APPLIANCE_LOGIN_FILE)
    admin_user, admin_password = login.get("APPLIANCE_LOGIN_USER", ""), login.get("APPLIANCE_LOGIN_PASSWORD", "")
    if not admin_user or not admin_password:
        raise Fail("The appliance's login (the images' failsafe admin) can't be read from its credentials file.")
    inventory = proxmox_inventory(conn)  # also checks the root login before the setup job starts
    # The appliance's own read-only token: monitoring (the collector) and the Builder's check
    monitor_id, monitor_secret = proxmox_monitor_token(conn)
    monitor = collector_setup("proxmox", conn["endpoint"], monitor_id, monitor_secret, conn["insecure"], token_reissued=True)
    upsert_env(CREDENTIALS_FILE, {PROXMOX_CHECK_TOKEN_ID_KEY: monitor_id, PROXMOX_CHECK_TOKEN_KEY: monitor_secret})
    need_tools("docker", "gh")
    clone = fresh_clone(s, "proxmox")
    if not os.path.exists(os.path.join(clone, "scripts", "proxmox", "Setup.ps1")):
        raise Fail(f"benchmarkle {s['BENCHMARKLE_REF']} has no scripts/proxmox/Setup.ps1 yet.")
    args = ["-Name", name, "-Repo", repo, "-NonInteractive", "-Json", "-CreateToken", "-RootUsername", conn["username"],
            "-Endpoint", conn["endpoint"], "-Insecure", "true" if conn["insecure"] else "false",
            "-Node", picks["node"], "-Storage", picks["storage"], "-IsoStorage", picks["iso_storage"],
            "-Bridge", picks["bridge"], "-Vlan", vlan, "-StateDir", TF_STATE_DIR]
    # Proxmox VE shows a token's secret only when it is made: when the environment lacks it (a first setup, or after
    # Remove, which leaves the token in Proxmox VE), Setup.ps1 must make benchmarkle's token anew; otherwise it keeps it.
    if "PROXMOX_API_TOKEN" in missing_or_all(s)["proxmox"]:
        args.append("-RotateToken")
    for param, value in values.items():  # every ISO, also an empty one: a parameter wins over the environment's value
        args += [f"-{param}", value]
    checks = shlex.quote(PROXMOX_CHECKS)
    script = "\n".join([
        f"rm -f {checks}",
        *monitor,
        "echo '==> Runner image (built once, a few minutes)'",
        f"{RUNNER_CMD} image || exit 1",
        "echo " + shlex.quote("==> scripts/proxmox/Setup.ps1: makes the benchmarkle@pve token, checks the nodes, storages, "
                              "bridge and runner tools, downloads the ISOs to the node (several minutes); writes GitHub "
                              "only when all pass"),
        f"{shlex.join(runner_container_args(clone, 'scripts/proxmox/Setup.ps1', ('PROXMOX_ROOT_PASSWORD',)) + args)} >{checks}",
        "rc=$?",
        "if [ $rc -ne 0 ]; then echo \"Setup.ps1 stopped (exit code $rc): nothing was written to GitHub. See the checks in the wizard.\"; exit $rc; fi",
        "echo '==> Done: Proxmox VE is set up for this environment.'",
    ])
    env = {"GH_TOKEN": token, "PROXMOX_ROOT_PASSWORD": conn["password"], "IMAGE_ADMIN_USERNAME": admin_user,
           "IMAGE_ADMIN_PASSWORD": admin_password}
    start_job("proxmox-setup", ["/bin/bash", "-c", script], env, cwd=clone)
    nodes = {n["name"]: {"storages": [{"name": x["name"], "type": x["type"]} for x in n["storages"] if x["images"]], "bridges": n["bridges"]}
             for n in inventory["nodes"] if n["status"] == "online"}
    save_settings(PROXMOX_ENDPOINT=conn["endpoint"], PROXMOX_INSECURE="true" if conn["insecure"] else "false",
                  PROXMOX_ROOT_USER=conn["username"], PROXMOX_NODE=picks["node"], PROXMOX_STORAGE=picks["storage"],
                  PROXMOX_ISO_STORAGE=picks["iso_storage"], PROXMOX_BRIDGE=picks["bridge"], PROXMOX_VLAN=vlan or None,
                  PROXMOX_ISO_CHOICES=json.dumps(chosen, separators=(",", ":")),
                  PROXMOX_INVENTORY=json.dumps({"nodes": nodes, "cpu_types": inventory["cpu_types"]}, separators=(",", ":")))
    return {"ok": True, "message": f"Checking Proxmox VE and writing environment '{slug}': follow it in Activity "
                                   "(downloading the ISOs to the node takes several minutes)."}


def cmd_proxmox_remove(_):
    s = settings()
    token, repo = need_token(s), s["BENCHMARKLE_REPO"]
    slug, name = need_environment(s), s.get("BENCHMARKLE_NAME", "")
    if any(job_status(j)["state"] == "running" for j in ("proxmox-setup", "proxmox-remove")):
        raise Fail("A Proxmox VE setup or removal is already running: follow it in Activity.")
    need_tools("docker", "gh")
    clone = fresh_clone(s, "proxmox")
    if not os.path.exists(os.path.join(clone, "scripts", "proxmox", "Setup.ps1")):
        raise Fail(f"benchmarkle {s['BENCHMARKLE_REF']} has no scripts/proxmox/Setup.ps1 to remove the settings with.")
    script = "\n".join([
        f"{RUNNER_CMD} image || exit 1",
        "echo '==> scripts/proxmox/Setup.ps1 -Teardown: removes the Proxmox VE settings of the environment'",
        shlex.join(runner_container_args(clone, "scripts/proxmox/Setup.ps1", ("PROXMOX_ROOT_PASSWORD",))
                   + ["-Name", name, "-Repo", repo, "-Teardown", "-NonInteractive"]) + " || exit 1",
        onprem_keep_shared_step("proxmox"),
        f"rm -f {shlex.quote(PROXMOX_CHECKS)}",
    ])
    env = {"GH_TOKEN": token, "PROXMOX_ROOT_PASSWORD": "", "IMAGE_ADMIN_USERNAME": "", "IMAGE_ADMIN_PASSWORD": ""}
    start_job("proxmox-remove", ["/bin/bash", "-c", script], env, cwd=clone)
    upsert_env(CREDENTIALS_FILE, {PROXMOX_CHECK_TOKEN_ID_KEY: None, PROXMOX_CHECK_TOKEN_KEY: None})
    return {"ok": True, "message": f"Removing the Proxmox VE settings of '{slug}': follow it in Activity. The runner, templates, "
                                   "VMs, tokens, monitoring and Terraform state are left alone."}


# ----------------------------------------------------------------------------- shared on-prem settings

# One variable per on-prem platform that says it is set up (the markers benchmarkle's own teardowns look for).
ONPREM_MARKERS = {"nutanix": "NUTANIX_ENDPOINT", "vsphere": "VSPHERE_SERVER", "proxmox": "PROXMOX_ENDPOINT"}
ONPREM_LIST_VARIABLE = "ONPREM_ENVIRONMENTS"  # repository variable, comma-separated environment slugs


def onprem_keep_shared_step(platform):
    """The line a Remove job runs after a successful Setup.ps1 -Teardown (see cmd_onprem_keep_shared)."""
    return (f"echo {shlex.quote(json.dumps({'removed': platform}))} | "
            f"{shlex.quote(sys.executable)} {shlex.quote(os.path.realpath(__file__))} onprem-keep-shared >/dev/null || exit 1")


def cmd_onprem_keep_shared(data):
    """Safety net after an on-prem teardown. The platforms share TF_STATE_DIR, IMAGE_ADMIN_USERNAME/PASSWORD and the
    environment's entry in ONPREM_ENVIRONMENTS; benchmarkle's teardowns keep them while another on-prem platform is set
    up, but treat an environment whose variables can't be read as empty and remove them. When another platform is still
    set up, put back whatever is missing: the image admin is this appliance's login and TF_STATE_DIR its runner's state
    folder (what every setup here writes). Only this environment's entry is added to ONPREM_ENVIRONMENTS."""
    removed = str(data.get("removed") or "")
    dry_run = bool(data.get("dry_run"))
    s = settings()
    token, repo, slug = need_token(s), s["BENCHMARKLE_REPO"], need_environment(s)

    def say(line):
        print(line, file=sys.stderr, flush=True)  # the Remove job's log (Activity); stdout carries the JSON result

    base = f"/repos/{repo}/environments/{urllib.parse.quote(slug)}"
    variables = github_pages(f"{base}/variables", "variables", token)
    secrets = github_pages(f"{base}/secrets", "secrets", token)
    if variables is None or secrets is None:
        raise Fail("GitHub didn't list the environment's settings, so the shared on-prem settings were not checked. "
                   "If another on-prem platform stops working, run its setup again.")
    have_vars = {v.get("name") for v in variables}
    have_secrets = {v.get("name") for v in secrets}
    others = [p for p, marker in ONPREM_MARKERS.items() if p != removed and marker in have_vars]
    if not others:
        say("==> Shared on-prem settings: no other on-prem platform is set up, nothing to keep")
        return {"ok": True, "message": "No other on-prem platform is set up: nothing to keep.", "restored": []}
    labels = " and ".join(CLOUD_LABELS_ALL.get(p, p) for p in others)

    missing = []
    if "TF_STATE_DIR" not in have_vars:
        missing.append(("variable", "TF_STATE_DIR", TF_STATE_DIR))
    login = read_env(APPLIANCE_LOGIN_FILE)
    for name, key in (("IMAGE_ADMIN_USERNAME", "APPLIANCE_LOGIN_USER"), ("IMAGE_ADMIN_PASSWORD", "APPLIANCE_LOGIN_PASSWORD")):
        if name not in have_secrets:
            if not login.get(key):
                raise Fail(f"{name} is missing and the appliance login isn't readable: run the {labels} setup again.")
            missing.append(("secret", name, login[key]))
    code, body = github("GET", f"/repos/{repo}/actions/variables/{ONPREM_LIST_VARIABLE}", token)
    if code not in (200, 404):
        raise Fail(f"could not read the repository variable {ONPREM_LIST_VARIABLE} ({code})")
    entries = [e.strip() for e in str((body or {}).get("value", "") if code == 200 else "").split(",") if e.strip()]
    if slug not in entries:
        missing.append(("list", ONPREM_LIST_VARIABLE, ",".join(entries + [slug])))

    if not missing:
        say(f"==> Shared on-prem settings: all still in place ({labels} still set up)")
        return {"ok": True, "message": f"Shared on-prem settings are in place ({labels} still set up).", "restored": []}
    names = [name for _, name, _ in missing]
    if dry_run:
        return {"ok": True, "message": f"Would put back: {', '.join(names)}.", "restored": names, "dry_run": True}
    for kind, name, value in missing:
        if kind == "variable":
            set_variable(repo, slug, token, name, value)
        elif kind == "secret":
            set_secret(repo, slug, name, value)
        else:
            path = f"/repos/{repo}/actions/variables"
            if code == 200:
                status, _ = github("PATCH", f"{path}/{name}", token, {"name": name, "value": value})
            else:
                status, _ = github("POST", path, token, {"name": name, "value": value})
            if status not in (200, 201, 204):
                raise Fail(f"could not add '{slug}' to {name} ({status})")
    say(f"==> Shared on-prem settings: put back {', '.join(names)} ({labels} still set up; the teardown had removed them)")
    return {"ok": True, "message": f"Put back {', '.join(names)}: {labels} still set up.", "restored": names}


# The environment variable that sends benchmarkle's analysis to this runner (analysis.yml, job runner): a workflow
# can't ask GitHub which runners exist.
RUNNER_VARIABLE = "SELF_HOSTED_RUNNER"


def cmd_runner_setup(_):
    """Build the runner image (once) and register the runner for the person's environment, then start it."""
    s = settings()
    token, repo, slug = need_token(s), s["BENCHMARKLE_REPO"], need_environment(s)
    if any(job_status(j)["state"] == "running" for j in ("runner-setup", "runner-remove")):
        raise Fail("The runner is already being set up or removed: follow it in Activity.")
    need_tools("docker", "gh")
    reg = runner_token(s, token, "registration")
    script = "\n".join([
        "echo '==> Runner image (built once, a few minutes)'",
        f"{RUNNER_CMD} image || exit 1",
        f"echo '==> Registering go-euc-{slug} with {repo} (labels self-hosted, benchmarkle, benchmarkle-{slug})'",
        f"printf '%s\\n' \"$RUNNER_TOKEN\" | {RUNNER_CMD} register {shlex.quote(repo)} {shlex.quote(slug)} || exit 1",
        f"gh variable set {RUNNER_VARIABLE} --env {shlex.quote(slug)} --repo {shlex.quote(repo)} --body true"
        f" || echo 'note: could not set the variable {RUNNER_VARIABLE}: analyses keep running on GitHub'",
        "echo '==> The runner is running; GitHub shows it online within a minute.'",
    ])
    env = gh_env()
    start_job("runner-setup", ["/bin/bash", "-c", script],
              {"RUNNER_TOKEN": reg, **{k: env[k] for k in ("GH_TOKEN", "GH_CONFIG_DIR", "GH_PROMPT_DISABLED")}})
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
    slug = (local.get("runner") or {}).get("environment")
    if slug:  # before the runner goes, or an analysis started now would wait for a runner that is gone
        try:
            set_variable(s["BENCHMARKLE_REPO"], slug, token, RUNNER_VARIABLE, "false")
        except Fail:
            pass  # the environment is gone from GitHub: nothing starts there any more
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


def research_summary(cfg):
    """Title, cloud, scenarios and VMs of a research file, for the lists and the confirmation of a run."""
    item = {"title": "", "cloud": "azure", "scenarios": 0, "vms": 0}
    try:
        cloud = cloud_of(cfg)
        defaults = cfg.get("defaults", {})
        builtin = BUILTIN_DEFAULTS.get(cloud, BUILTIN_DEFAULTS["azure"])["vm_count"]
        item.update(id=cfg["research"].get("id", ""), title=cfg["research"].get("title", ""),
                    description=cfg["research"].get("description", ""), cloud=str(cloud),
                    scenarios=len(cfg.get("scenarios", [])),
                    vms=sum(int(sc.get("vm_count", defaults.get("vm_count", builtin))) for sc in cfg.get("scenarios", [])))
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return item


def research_files(s, token):
    repo, ref = s["BENCHMARKLE_REPO"], s["BENCHMARKLE_REF"]
    code, listing = github("GET", f"/repos/{repo}/contents/research?ref={urllib.parse.quote(ref)}", token)
    if code != 200 or not isinstance(listing, list):
        raise Fail(f"could not list research files in {repo} ({code}).")

    def entry(path):
        code, raw = github("GET", f"/repos/{repo}/contents/{path}?ref={urllib.parse.quote(ref)}", token, raw=True)
        try:
            cfg = raw if isinstance(raw, dict) else json.loads(raw)  # http() already parses JSON bodies
        except (ValueError, TypeError):
            cfg = None
        item = research_summary(cfg)
        return {"config": path, **item, "title": item["title"] or path}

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
    return [run_entry(r) for r in runs[:limit]]


def run_entry(r):
    return {"id": r["id"], "title": r.get("display_title"), "status": r.get("status"), "conclusion": r.get("conclusion"),
            "created": r.get("created_at"), "url": r.get("html_url")}


def dispatch_research(s, token, ref, slug, validate_only, analyse, config=None, cfg=None):
    """Start the Research workflow on a branch, for a file in the repository (config) or a whole research (cfg, an
    object), and return its run (or None if it doesn't show up within 30 s)."""
    inputs = {"environment": slug, "validate_only": str(validate_only).lower(), "analyse": str(analyse).lower()}
    too_large = ("The research is too large to run directly: GitHub accepts at most {:,} characters. Open a pull request "
                 "with it instead (Research Builder), and run the file once it's merged.").format(MAX_INPUT_CHARS)
    if cfg is None:
        inputs["config"], marker = config, config
    else:
        marker = "pasted JSON"  # benchmarkle's run title: it names no file or research id
        try:
            inputs["config_json"] = json.dumps(cfg, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        except ValueError:
            raise Fail("The research isn't valid JSON: it has a number that JSON doesn't know (NaN or Infinity).")
        if sum(len(k) + len(v) for k, v in inputs.items()) > MAX_INPUT_CHARS:
            raise Fail(too_large)
    # The runs from before, for the search below: every pasted run has the same title, so an older one looks the same
    try:
        before = {r["id"] for r in recent_runs(s, token, slug, limit=50)}
    except Fail:
        before = None
    started = time.time()
    code, body = github("POST", f"/repos/{s['BENCHMARKLE_REPO']}/actions/workflows/{WORKFLOW}/dispatches", token,
                        {"ref": ref, "inputs": inputs, "return_run_details": True})
    if code not in (200, 204):
        msg = str(body.get("message", "")) if isinstance(body, dict) else ""
        if cfg is not None and code == 422 and re.search(r"unexpected inputs|required input", msg, re.I):
            raise Fail(f"benchmarkle '{ref}' (BENCHMARKLE_REF) can't run a research without a file in the repository yet: its "
                       "Research workflow has no config_json input. Open a pull request with it instead.")
        if cfg is not None and code in (413, 422) and re.search(r"too (large|long|big)|exceed|maximum", msg, re.I):
            raise Fail(too_large)
        raise Fail(f"GitHub didn't start the workflow ({code}) {msg[:300]}".strip())
    # From here on the run exists: a failing look-up must not read as "not started", or it gets started twice
    if isinstance(body, dict) and body.get("workflow_run_id"):
        run_id = body["workflow_run_id"]
        try:
            rcode, r = github("GET", f"/repos/{s['BENCHMARKLE_REPO']}/actions/runs/{run_id}", token)
        except Fail:
            rcode, r = 0, None
        if rcode == 200 and isinstance(r, dict) and r.get("id") == run_id:
            return run_entry(r)
        return {"id": run_id, "title": f"Research {marker} ({slug}) run id {run_id}", "status": "queued", "conclusion": None,
                "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "url": body.get("html_url")}
    if before is None:
        return None
    for _ in range(10):
        time.sleep(3)
        try:
            runs = recent_runs(s, token, slug, limit=5)
        except Fail:
            continue
        for r in runs:
            created = datetime.strptime(r["created"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            if r["id"] not in before and marker in (r["title"] or "") and created >= started - 10:
                return r
    return None


def check_runner(s, slug, what, self_hosted):
    """Refuse a run whose jobs would wait in GitHub's queue: they need this appliance's runner, online."""
    where = "under Setup > GitHub access > Self-hosted runner"
    also = "Validate only needs it too." if self_hosted else "Validate only works without it."
    runner = runner_status(s)
    if not runner["registered"] or not runner["matches_environment"]:
        raise Fail(f"{what} runs on this appliance's self-hosted runner: start it for '{slug}' {where} first. {also}")
    if not runner["github"] or runner["github"].get("status") != "online":
        raise Fail(f"The self-hosted runner {runner['name']} is offline, so the run would wait in GitHub's queue: "
                   f"start it again {where}. {also}")


def check_run(s, token, slug, cloud, what, validate_only, self_hosted):
    """What a run needs before it is started; what: the file's path or the research's title. Validate only needs
    nothing but the runner, and that only when benchmarkle runs every job on it (self_hosted)."""
    if not validate_only:
        if cloud not in RESEARCH_CLOUDS:
            raise Fail(f"{what} has research.cloud '{cloud}': the appliance runs Azure, AWS, Google Cloud, Nutanix CE, "
                       "VMware vSphere and Proxmox VE research.")
        missing = environment_missing(s, token, slug)
        if missing is None:
            raise Fail(f"could not read the variables and secrets of environment '{slug}' on GitHub.")
        if missing["environment"]:
            raise Fail(f"Environment '{slug}' lacks {', '.join(missing['environment'])}: "
                       "run Setup > GitHub access > Set up environment again. Validate only works without them.")
        if cloud in ONPREM:
            need_available(s, cloud)
            if missing[cloud]:
                raise Fail(f"{what} is a {CLOUD_NAMES[cloud]} research and environment '{slug}' has no {CLOUD_LABELS[cloud]} "
                           f"settings yet ({', '.join(missing[cloud])}): finish On-Prem Providers > {CLOUD_NAMES[cloud]} first. "
                           "Validate only works without them.")
        elif missing[cloud]:
            how = ("sign in, pick the subscription, Run Setup.ps1" if cloud == "azure"
                   else "sign in, Run Setup.ps1")
            raise Fail(f"{what} is an {CLOUD_LABELS[cloud]} research and environment '{slug}' has no {CLOUD_LABELS[cloud]} "
                       f"settings yet ({', '.join(missing[cloud])}): finish Cloud Providers > {CLOUD_NAMES[cloud]} ({how}) first. "
                       "Validate only works without them.")
    if self_hosted:
        check_runner(s, slug, "Every benchmarkle job", True)
    elif cloud in ONPREM and not validate_only:
        check_runner(s, slug, f"{CLOUD_NAMES[cloud]} research", False)


def cmd_run_research(data):
    s = settings()
    config, cfg = str(data.get("config") or ""), data.get("file")
    if bool(config) == (cfg is not None):
        raise Fail("Send either a research file of the repository (config) or a whole research (file), not both." if config
                   else "Pick a research file, or send a whole research.")
    token, slug = need_token(s), need_environment(s)
    validate_only = bool(data.get("validate_only"))
    analyse = bool(data.get("analyse", True))
    if cfg is None:
        if not CONFIG_PATH_RE.match(config):
            raise Fail("Pick a research file.")
        files = research_files(s, token)
        if config not in {f["config"] for f in files}:
            raise Fail(f"{config} isn't in the repository.")
        cloud, what = next((f.get("cloud", "azure") for f in files if f["config"] == config), "azure"), config
    else:
        need_ready(s, token, cfg)
        cloud, what = cloud_of(cfg), f"“{cfg['research']['title']}”"
    features = workflow_features(s, token, s["BENCHMARKLE_REF"])
    check_run(s, token, slug, cloud, what, validate_only, features["self_hosted"])
    run = dispatch_research(s, token, s["BENCHMARKLE_REF"], slug, validate_only, analyse, config or None, cfg)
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
                    if key in ("obux", "aws", "gcp", "nutanix", "vsphere", "proxmox") and isinstance(value, dict):  # nested blocks merge per key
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
    cred = read_env(CREDENTIALS_FILE)
    seat = cred.get(CLAUDE_TOKEN_KEY, "")
    installed = os.access(CLAUDE_AGENT, os.X_OK) and os.access("/opt/go-euc/claude/bin/claude", os.X_OK)
    return {"available": bool(seat) and installed, "seat": bool(seat), "agent": installed, "member": cred.get(CLAUDE_MEMBER_KEY, "")}


def builder_prism_account(saved):
    """The Prism Central the appliance set Nutanix up with (On-Prem Providers > Nutanix CE), or None; check_user is the
    saved account of the Nutanix check ("" when it has to ask for one)."""
    if not saved["endpoint"] or not saved["username"]:
        return None
    creds = read_env(CREDENTIALS_FILE)
    check_user = creds.get(PRISM_CHECK_USER_KEY, "") if creds.get(PRISM_CHECK_PASSWORD_KEY) else ""
    return {"endpoint": saved["endpoint"], "username": saved["username"], "cluster": saved["cluster"],
            "subnet": saved["subnet"], "storage_container": saved["storage_container"], "check_user": check_user}


def builder_vcenter_account(saved):
    """The vCenter the appliance set vSphere up with (On-Prem Providers > VMware vSphere), or None; check_user is the
    saved account of the Builder's vSphere check ("" when it has to ask for one)."""
    if not saved["server"] or not saved["username"]:
        return None
    creds = read_env(CREDENTIALS_FILE)
    check_user = creds.get(VSPHERE_CHECK_USER_KEY, "") if creds.get(VSPHERE_CHECK_PASSWORD_KEY) else ""
    return {"endpoint": saved["server"], "username": saved["username"], "datacenter": saved["datacenter"],
            "host": saved["host"], "datastore": saved["datastore"], "network": saved["network"],
            "folder": saved["folder"] or "benchmarkle", "check_user": check_user}


def builder_proxmox_account(saved):
    """The Proxmox VE the appliance set up (On-Prem Providers > Proxmox VE), or None; check_user is the appliance's
    read-only token (made by the setup) that the Builder's check uses."""
    if not saved["endpoint"]:
        return None
    creds = read_env(CREDENTIALS_FILE)
    check = creds.get(PROXMOX_CHECK_TOKEN_ID_KEY, "") if creds.get(PROXMOX_CHECK_TOKEN_KEY) else ""
    return {"endpoint": saved["endpoint"], "username": saved["username"], "node": saved["node"], "storage": saved["storage"],
            "bridge": saved["bridge"], "check_user": check}


def cmd_builder_context(_):
    s = settings()
    token = need_token(s)
    repo, ref = s["BENCHMARKLE_REPO"], s["BENCHMARKLE_REF"]
    blob = f"https://github.com/{repo}/blob/{urllib.parse.quote(ref)}"
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=10) as pool:
        jobs = {("schema", c): pool.submit(read_schema, s, token, c, True) for c in RESEARCH_CLOUDS}
        jobs.update({("catalogue", c): pool.submit(read_catalogue, s, token, c) for c in RESEARCH_CLOUDS})
        jobs[("account", "azure")] = pool.submit(azure_account)
        jobs[("account", "aws")] = pool.submit(aws_account)
        jobs[("account", "gcp")] = pool.submit(gcp_account)
        jobs["gcp_regions"] = pool.submit(gcp_regions, s)
        jobs["runner"] = pool.submit(runner_status, s)
        jobs["research"] = pool.submit(research_files, s, token)
        jobs["prs"] = pool.submit(my_research_prs, s, token)
        jobs["missing"] = pool.submit(missing_or_all, s)
        jobs["claude"] = pool.submit(claude_state)
        jobs["workflow"] = pool.submit(workflow_status, s, token)
        done = {k: f.result() for k, f in jobs.items()}
    clouds = {}
    saved = nutanix_saved(s)
    done[("account", "nutanix")] = builder_prism_account(saved)
    vsaved = vsphere_saved(s)
    done[("account", "vsphere")] = builder_vcenter_account(vsaved)
    psaved = proxmox_saved(s)
    done[("account", "proxmox")] = builder_proxmox_account(psaved)
    for cloud in RESEARCH_CLOUDS:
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
        elif cloud == "nutanix":  # the clusters the appliance knows: the environment's (NUTANIX_CLUSTER)
            regions = [{"name": saved["cluster"], "display": "the environment's cluster", "geo": "Clusters"}] if saved["cluster"] else []
        elif cloud == "proxmox":  # the nodes the setup saw, with their storages; the node CPU types
            nodes = (psaved["inventory"] or {}).get("nodes") or {}
            regions = [{"name": n, "display": "the environment's node" if n == psaved["node"] else "", "geo": "Nodes",
                        "storages": v.get("storages", []), "cpu_types": (psaved["inventory"] or {}).get("cpu_types", [])}
                       for n, v in sorted(nodes.items())]
        elif cloud == "vsphere":  # the hosts the setup saw, with their datastores and port groups
            regions = [{"name": h["name"], "display": "the environment's host" if h["name"] == vsaved["host"] else "",
                        "geo": "Hosts", "datastores": h.get("datastores", []), "networks": h.get("networks", [])}
                       for h in vsaved["inventory"]]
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
    runner = done["runner"]
    for cloud in RESEARCH_CLOUDS if done["workflow"]["self_hosted"] else ONPREM:  # the clouds whose jobs run on it
        clouds[cloud]["runner"] = {"name": runner["name"], "registered": runner["registered"] and runner["matches_environment"],
                                   "online": bool(runner["github"] and runner["github"].get("status") == "online")}
    return {"ok": True, "repo": repo, "ref": ref, "login": s.get("GITHUB_LOGIN", ""),
            "environment": s.get("BENCHMARKLE_ENV", ""), "clouds": clouds,
            "shared_docs": {"index": f"{blob}/docs/README.md", "designing": f"{blob}/docs/designing-a-research.md",
                            "limits": f"{blob}/docs/framework-limits.md"},
            "research": done["research"], "prs": done["prs"], "default_execution": DEFAULT_EXECUTION,
            "influx_placeholder": INFLUX_PLACEHOLDER, "claude": done["claude"],
            "environment_missing": done["missing"]["environment"], "workflow": done["workflow"],
            # Before multi-cloud (Azure only): kept for a Research Builder page that doesn't read "clouds" yet.
            "schema": clouds["azure"]["schema"], "schema_error": clouds["azure"]["schema_error"],
            "catalogue": clouds["azure"]["catalogue"], "catalogue_error": clouds["azure"]["catalogue_error"],
            "builtin_defaults": BUILTIN_DEFAULTS["azure"], "azure": clouds["azure"]["account"],
            "locations": clouds["azure"]["regions"],
            "docs": {"designing-a-research": f"{blob}/docs/designing-a-research.md",
                     "test-scenario-catalogue": f"{blob}/{catalogue_path('azure')}",
                     "framework-limits": f"{blob}/docs/framework-limits.md"}}


def cmd_claude_research(data):
    """Claude Code designs a research from a description on the member's Claude seat, using benchmarkle's own guides
    for the cloud and checking its design with the builder's rules (check_research); the result is checked again here."""
    s = settings()
    token = need_token(s)
    state = claude_state()
    seat = read_env(CREDENTIALS_FILE).get(CLAUDE_TOKEN_KEY, "")
    if not seat:
        raise Fail("Save a Claude token first (Setup > 4 Claude).")
    need_tools("claude")
    cloud = str(data.get("cloud") or "azure")
    if cloud not in RESEARCH_CLOUDS:
        raise Fail("Pick Azure, AWS, GCP, Nutanix, vSphere or Proxmox VE.")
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
    elif cloud == "proxmox":  # the nodes the setup saw; the research leaves location out to use PROXMOX_NODE
        psaved = proxmox_saved(s)
        nodes = (psaved["inventory"] or {}).get("nodes") or {}
        stores = lambda v: ", ".join(x if isinstance(x, str) else f"{x.get('name')} {x.get('type')}" for x in v.get("storages", []))
        regions = [f"{n} (storages: {stores(v)})" + (" (the environment's PROXMOX_NODE)" if n == psaved["node"] else "")
                   for n, v in sorted(nodes.items())]
        account = ""
    elif cloud == "vsphere":  # the hosts the setup saw; the research leaves location out to use VSPHERE_HOST
        vsaved = vsphere_saved(s)
        regions = [f"{h['name']} (datastores: {', '.join(h.get('datastores', []))})" + (" (the environment's VSPHERE_HOST)" if h["name"] == vsaved["host"] else "")
                   for h in vsaved["inventory"]]
        account = ""
    elif cloud == "nutanix":  # the environment's cluster; the research leaves location out to use it
        saved = nutanix_saved(s)
        regions = [f"{saved['cluster']} (the environment's NUTANIX_CLUSTER)"] if saved["cluster"] else []
        account = ""  # the Prism Central address doesn't help the design
    else:
        regions = [f"{r['name']} ({r['display']})" for r in gcp_regions(s)]
        account = gcp_project(s) or ""
    context = {"cloud": cloud, "existing_ids": [r.get("id") for r in research_files(s, token) if r.get("id")],
               "locations": regions, "account": account}
    request = {"mode": "design", "cloud": cloud, "prompt": prompt, "docs": docs, "context": context, "current": current}
    out = agent("design", {**request, "token": seat}, timeout=1000)

    def check(cfg):
        found = blocking_problems(cfg, schema)
        if cloud_of(cfg) != cloud:
            found.append(f"research.cloud must be {cloud if cloud != 'azure' else 'azure (or left out)'}")
        return found

    problems = check(out["research"])
    if out["research"].get("research", {}).get("id") in context["existing_ids"]:
        problems.append(f"research.id {out['research']['research']['id']} is already used")
    return {"ok": True, "research": out["research"], "explanation": out.get("explanation", ""), "caveats": out.get("caveats", []),
            "problems": problems, "usage": [out.get("usage") or {}], "steps": out.get("steps") or [],
            "message": "Claude designed the research." + (f" {len(problems)} problem(s) left to fix in the builder." if problems else "")}


def cmd_claude_progress(_):
    if not os.access(CLAUDE_AGENT, os.X_OK):
        return {"ok": True, "running": False, "steps": []}
    return agent("progress", timeout=30)


def research_problems(cfg, schema):
    """blocking_problems for a file that can be anything (pasted by hand): a wrong shape is a problem, not a crash."""
    try:
        return blocking_problems(cfg, schema)
    except (AttributeError, KeyError, TypeError, ValueError):
        return (schema_errors(schema, cfg) if schema else []) or ["it doesn't have the format of a research file"]


def need_ready(s, token, cfg):
    """Refuse a research that isn't ready to submit or run: its cloud's schema and the builder's rules."""
    if not isinstance(cfg, dict):
        raise Fail("The research must be a JSON object, like a file in the repository's research folder.")
    cloud = cloud_of(cfg)
    schema, schema_error = read_schema(s, token, cloud if cloud in RESEARCH_CLOUDS else "azure")
    if schema_error:
        raise Fail(schema_error)
    problems = research_problems(cfg, schema)
    if problems:
        raise Fail("The research isn't ready: " + "; ".join(problems[:5]))


def cmd_check_research(data):
    """The builder's checks of a research file, for the appliance's MCP tools: the cloud's schema and the rules."""
    s = settings()
    token = need_token(s)
    cfg = data.get("file")
    if isinstance(cfg, str):
        try:
            cfg = json.loads(cfg)
        except ValueError as err:
            return {"ok": True, "passes": False, "problems": [f"not valid JSON: {err}"]}
    if not isinstance(cfg, dict):
        raise Fail("Send the research file as a JSON object in \"file\".")
    cloud = cloud_of(cfg)
    schema = read_schema(s, token, cloud)[0] if cloud in RESEARCH_CLOUDS else None
    problems = research_problems(cfg, schema)
    return {"ok": True, "cloud": cloud, "passes": not problems, "problems": problems, "summary": research_summary(cfg)}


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
    then "defaults", then the scenario; nested blocks (obux, and aws, gcp or nutanix) merge per key."""
    out = []
    cloud = cloud_of(cfg)
    cloud = cloud if cloud in RESEARCH_CLOUDS else "azure"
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


def nutanix_shape_problems(sc, block="nutanix"):
    """benchmarkle's Test-ScenarioSetting rules for the merged VM shape of one on-prem scenario (the cores_per_socket of
    the nutanix or vsphere block)."""
    where, found = f"scenario {sc.get('name')}", []
    m = NUTANIX_SIZE_RE.match(str(sc.get("vm_size") or ""))
    if not m:
        return found  # the schema reports the pattern
    vcpus, memory = int(m.group(1)), int(m.group(2))
    cores = (sc.get(block) or {}).get("cores_per_socket", 1)
    if isinstance(cores, int) and cores > 0 and vcpus % cores:
        found.append(f"{where}: the {vcpus} vCPUs of {sc['vm_size']} aren't divisible by {block}.cores_per_socket {cores}")
    if str(sc.get("image_sku") or "").startswith("windows-desktop-11"):
        disk = sc.get("os_disk_size_gb")
        if vcpus < 2 or memory < 4 or (isinstance(disk, int) and disk < 64):
            found.append(f"{where}: windows-desktop-11 needs at least 2 vCPUs, 4 GB memory and a 64 GB OS disk")
    return found


def vsphere_problems(sc):
    """benchmarkle's Test-ScenarioSetting rules for one merged vSphere scenario."""
    found, where, v = nutanix_shape_problems(sc, "vsphere"), f"scenario {sc.get('name')}", sc.get("vsphere") or {}
    if v.get("disk_provisioning", "thin") != "thin" and v.get("clone", "linked") != "full":
        found.append(f"{where}: vsphere.disk_provisioning {v.get('disk_provisioning')} needs vsphere.clone full (a linked clone is a thin delta disk)")
    if v.get("latency_sensitivity") == "high" and not v.get("memory_reservation"):
        found.append(f"{where}: vsphere.latency_sensitivity high needs vsphere.memory_reservation true")
    limit, reservation = v.get("cpu_limit_mhz", -1), v.get("cpu_reservation_mhz", 0)
    if isinstance(limit, int) and isinstance(reservation, int) and limit >= 0 and reservation > limit:
        found.append(f"{where}: vsphere.cpu_reservation_mhz {reservation} is above vsphere.cpu_limit_mhz {limit}")
    return found


def proxmox_problems(sc):
    """benchmarkle's Test-ScenarioSetting rules for one merged Proxmox VE scenario."""
    found, where, p = nutanix_shape_problems(sc, "proxmox"), f"scenario {sc.get('name')}", sc.get("proxmox") or {}
    m = NUTANIX_SIZE_RE.match(str(sc.get("vm_size") or ""))
    if m:
        vcpus, memory = int(m.group(1)), int(m.group(2))
        balloon = p.get("balloon_min_gb")
        if isinstance(balloon, int) and balloon >= memory:
            found.append(f"{where}: proxmox.balloon_min_gb {balloon} must be below the {memory} GB memory of vm_size {sc['vm_size']}")
        limit = p.get("cpu_limit", 0)
        if isinstance(limit, (int, float)) and limit > vcpus:
            found.append(f"{where}: proxmox.cpu_limit {limit} is above the {vcpus} vCPUs of vm_size {sc['vm_size']}")
    return found


def blocking_problems(cfg, schema):
    """What stops a research from being submitted: the cloud's schema, then the rules across merged settings."""
    if not isinstance(cfg, dict):
        return ["the research must be a JSON object"]
    problems = schema_errors(schema, cfg) if schema else []
    cloud = cloud_of(cfg)
    if cloud not in RESEARCH_CLOUDS:
        problems.append(f"research.cloud must be aws, gcp, nutanix, vsphere or proxmox, or left out for Azure (not {cloud})")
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
        if cloud == "nutanix":
            problems += nutanix_shape_problems(sc)
            continue
        if cloud == "vsphere":
            problems += vsphere_problems(sc)
            continue
        if cloud == "proxmox":
            problems += proxmox_problems(sc)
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
    need_tools("az")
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
    need_tools("aws")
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
    need_tools("gcloud")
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


def nutanix_check(cfg, username, password):
    """Read-only Prism Central checks for the builder, with the Prism Central the appliance set Nutanix up with (the
    check account typed in, else the saved one; a typed one that works is saved): the
    cluster and the environment's subnet exist, the largest scenario's memory fits the cluster (AHV doesn't overcommit
    memory) and its vCPUs the host threads, the disks fit the storage container, and every image exists in Prism or can
    be built (the environment has its ISO, and an ISO on this appliance is still at that link)."""
    s = settings()
    saved = nutanix_saved(s)
    if not saved["endpoint"] or not saved["username"]:
        raise Fail("Set up Nutanix CE first (On-Prem Providers > Nutanix CE): the check uses its Prism Central.")
    creds = read_env(CREDENTIALS_FILE)
    stored_user, stored = creds.get(PRISM_CHECK_USER_KEY, ""), creds.get(PRISM_CHECK_PASSWORD_KEY, "")
    typed = bool(password)
    if not typed and not stored:
        raise Fail("Enter a Prism Central account for the check once (a read-only Prism Viewer account is enough): "
                   "the appliance keeps it, root-only, for later checks.")
    conn = prism_conn({"endpoint": saved["endpoint"], "port": saved["port"],
                       "username": (username or saved["username"]) if typed else stored_user,
                       "password": password if typed else stored, "insecure": saved["insecure"]})
    try:
        prism(conn, "GET", "/users/me")
    except Fail as err:
        if not typed and "refused the login" in str(err):
            raise Fail(f"Prism Central refused the saved check account {stored_user} (password changed?): enter the "
                       "account again, and it is saved again.")
        raise
    if typed:
        upsert_env(CREDENTIALS_FILE, {PRISM_CHECK_USER_KEY: conn["username"], PRISM_CHECK_PASSWORD_KEY: password})
    results = []

    def add(level, text):
        results.append({"level": level, "text": text})

    values = missing_or_all(s).get("values") or {}
    env_cluster = values.get("NUTANIX_CLUSTER") or saved["cluster"]
    subnet = values.get("NUTANIX_SUBNET") or saved["subnet"]
    container = values.get("NUTANIX_STORAGE_CONTAINER") or saved["storage_container"]
    clusters, pcs = prism_clusters(conn)
    version = pcs[0]["version"] if pcs else ""
    if pc_version_note(version) != "ok":
        add("warn", f"Prism Central {version or '(version unknown)'}: benchmarkle's Terraform provider and Packer plugin are pinned to {PC_PROVEN} (v3 API)")
    try:
        prism_capacity(conn, clusters)
    except Fail as err:
        add("warn", f"Prism Central didn't give the cluster capacity ({err}): memory and vCPUs not checked")
    by_name = {c["name"]: c for c in clusters}
    subnets = prism_subnets(conn, clusters)
    try:
        containers = prism_containers(conn)
    except Fail:
        containers = []

    gib = 2 ** 30
    shapes = []  # (scenario, cluster name, vCPUs, memory GB)
    for sc in effective_scenarios(cfg):
        m = NUTANIX_SIZE_RE.match(str(sc.get("vm_size") or ""))
        if m:
            shapes.append((sc, sc.get("location") or env_cluster, int(m.group(1)), int(m.group(2))))
    for name in sorted({cl or "" for _, cl, _, _ in shapes}):
        on = [x for x in shapes if (x[1] or "") == name]
        if not name:
            add("fail", f"{', '.join(x[0]['name'] for x in on)}: no cluster: set location, or NUTANIX_CLUSTER in your environment")
            continue
        c = by_name.get(name)
        if not c:
            add("fail", f"Cluster {name} isn't registered to Prism Central {conn['host']} (it has {', '.join(sorted(by_name)) or 'none'}): "
                        "terraform plan fails")
            continue
        add("ok", f"Cluster {name} is registered to Prism Central")
        if subnet:
            found = [x for x in subnets if x["name"] == subnet and x["cluster_uuid"] == c["uuid"]]
            if not found:
                add("fail", f"The environment's subnet {subnet} isn't on cluster {name}: the VMs get no network (terraform plan fails)")
            elif found[0]["ambiguous"]:
                add("fail", f"Subnet {subnet} is on cluster {name} more than once: Terraform can't tell which to use")
            else:
                add("ok", f"Subnet {subnet} is on cluster {name}")
        need_mem = max(x[0]["vm_count"] * x[3] for x in on)
        worst = max(on, key=lambda x: x[0]["vm_count"] * x[3])[0]["name"]
        free = c.get("free_memory_bytes")
        if free is not None:
            free_gb = free / gib
            if need_mem > free_gb:
                add("fail", f"{worst} needs {need_mem} GB memory at once on {name}, which has {free_gb:.0f} GB free: the VMs fail to "
                            "power on (AHV doesn't overcommit memory). Fewer VMs or less memory")
            elif need_mem > 0.8 * free_gb:
                add("warn", f"{worst} needs {need_mem} GB of the {free_gb:.0f} GB free on {name}: other VMs starting meanwhile can stop it")
            else:
                add("ok", f"Memory: the largest scenario needs {need_mem} GB, {name} has {free_gb:.0f} GB free")
        threads = c.get("threads")
        need_cpu = max(x[0]["vm_count"] * x[2] for x in on)
        if threads:
            if need_cpu > threads:
                add("warn", f"Up to {need_cpu} vCPUs at once on {threads} host threads of {name}: AHV overcommits, so the VMs "
                            "measure the contention (a vCPU scaling research mostly measures the node)")
            else:
                add("ok", f"vCPUs: the largest scenario runs {need_cpu} vCPUs on {threads} host threads")
        if container:
            box = next((x for x in containers if x["name"] == container and x["cluster_uuid"] == c["uuid"]), None)
            disk = max(x[0]["vm_count"] * int(x[0].get("os_disk_size_gb") or 0) for x in on)
            if not box:
                add("fail", f"The environment's storage container {container} isn't on cluster {name}")
            elif box["free_bytes"] is not None and disk > box["free_bytes"] / gib:
                add("warn", f"Disks of the largest scenario: {disk} GB, container {container} has {box['free_bytes'] / gib:.0f} GB free. "
                            "Clones are thin, but Windows Update and OBUX fill them")

    images = {str(dig(e, "spec.name", "status.name") or ""): e for e in prism_list(conn, "image")
              if dig(e, "spec.resources.image_type", "status.resources.image_type") == "DISK_IMAGE"}
    isos = appliance_isos()

    def iso_link(var, slot, what):
        """The environment's ISO link for a build: set, and when it is this appliance's ISO, still the current one."""
        link = values.get(var)
        if not link:
            add("fail", f"{what}: {var} isn't set in your environment, so it can't be built. Get the ISO under On-Prem "
                        "Providers > Installation ISOs, then run the Nutanix CE setup again")
            return
        here = isos.get(slot) or {}
        if link.endswith(f"/{slot}.iso") and ":8090/" in link:
            if not here.get("present"):
                add("fail", f"{what}: {var} points at this appliance, which has no {slot}.iso any more (On-Prem Providers > Installation ISOs)")
            elif here.get("url") and link.rsplit("/", 2)[-2] != here["url"].rsplit("/", 2)[-2]:
                add("fail", f"{what}: {var} points at an older version of this appliance's {slot}.iso, which answers 404 now. "
                            "Run the Nutanix CE setup again to update the link")

    builds = False
    for sku in sorted({str(sc.get("image_sku") or "") for sc, _, _, _ in shapes} - {""}):
        prefix = next((p for p in NUTANIX_OS if sku == p or sku.startswith(p + "-")), None)
        if not prefix:
            continue  # the schema reports it
        slot, var, min_disk = NUTANIX_OS[prefix]
        image = images.get(sku)
        if image:
            size = to_int(dig(image, "status.resources.size_bytes", "spec.resources.size_bytes"))
            smallest = min(int(sc.get("os_disk_size_gb") or 0) for sc, _, _, _ in shapes if sc.get("image_sku") == sku)
            if size and smallest * gib < size:
                add("fail", f"Image {sku} has a {-(-size // gib)} GB disk: an OS disk of {smallest} GB is smaller (terraform apply fails)")
            else:
                add("ok", f"Image {sku} is in Prism: used as it is")
            continue
        builds = True
        add("info", f"Image {sku} isn't in Prism yet: the Research workflow builds it first (1-3 hours, up to 6), on your runner. "
                    "Build it ahead with Actions > Image to keep it out of the research")
        iso_link(var, slot, f"Image {sku}")
    if builds:
        iso_link("NUTANIX_VIRTIO_ISO", "nutanix_virtio", "The VirtIO drivers for the image build")
    return {"ok": True, "cloud": "nutanix", "account": f"Prism Central {conn['host']}", "results": results, "sizes": {}}


def vsphere_check(cfg, username, password):
    """The Research Builder's vSphere check: benchmarkle's own scripts/vsphere/Test-Environment.ps1 -Json -Config, in
    the runner image, with the environment's VSPHERE_* values and the check account (typed in, else the saved one; a
    typed one that logs in is saved). The setup account's privileges, the image admin and the runner's tools are the
    setup's business, so those checks are left out: the rest (hosts, datastores, port group, clone, templates, capacity,
    storage, ISOs) is about the research."""
    s = settings()
    saved = vsphere_saved(s)
    if not saved["server"]:
        raise Fail("Set up VMware vSphere first (On-Prem Providers > VMware vSphere): the check uses its vCenter.")
    creds = read_env(CREDENTIALS_FILE)
    stored_user, stored = creds.get(VSPHERE_CHECK_USER_KEY, ""), creds.get(VSPHERE_CHECK_PASSWORD_KEY, "")
    typed = bool(password)
    if not typed and not stored:
        raise Fail("Enter a vCenter account for the check once (a read-only account is enough): the appliance keeps it, "
                   "root-only, for later checks.")
    user = (username or saved["username"]) if typed else stored_user
    values = missing_or_all(s).get("values") or {}
    env = {"PATH": "/usr/bin:/bin", "VSPHERE_PASSWORD": password if typed else stored, "VSPHERE_USER": user,
           "IMAGE_ADMIN_USERNAME": read_env(APPLIANCE_LOGIN_FILE).get("APPLIANCE_LOGIN_USER", ""), "TF_STATE_DIR": TF_STATE_DIR}
    for var, key in (("VSPHERE_SERVER", "server"), ("VSPHERE_DATACENTER", "datacenter"), ("VSPHERE_HOST", "host"),
                     ("VSPHERE_DATASTORE", "datastore"), ("VSPHERE_NETWORK", "network"), ("VSPHERE_FOLDER", "folder")):
        env[var] = values.get(var) or saved[key]
    env["VSPHERE_INSECURE"] = values.get("VSPHERE_INSECURE") or ("true" if saved["insecure"] else "false")
    for var in ("VSPHERE_ISO_WS2022", "VSPHERE_ISO_WS2025", "VSPHERE_ISO_WIN11"):
        env[var] = values.get(var, "")
    need_tools("docker")
    clone = fresh_clone(s, "vsphere")
    if not os.path.exists(os.path.join(clone, "scripts", "vsphere", "Test-Environment.ps1")):
        raise Fail(f"benchmarkle {s['BENCHMARKLE_REF']} has no scripts/vsphere/Test-Environment.ps1 yet.")
    import tempfile
    work = tempfile.mkdtemp(prefix="vsphere-check-", dir=STATE_DIR)
    try:
        cfg_file = os.path.join(work, "research.json")
        with open(cfg_file, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        os.chmod(work, 0o755)
        os.chmod(cfg_file, 0o644)
        args = ["docker", "run", "--rm", "--user", "1001", "-v", f"{clone}:/src:ro", "-v", f"{work}:/research:ro", "-w", "/src"]
        for name in env:
            if name != "PATH":
                args += ["-e", name]
        args += [RUNNER_IMAGE, "pwsh", "-NoProfile", "-NonInteractive", "-File", "scripts/vsphere/Test-Environment.ps1",
                 "-Json", "-Config", "/research/research.json", "-SkipRunnerChecks", "-KnownSecret", "IMAGE_ADMIN_PASSWORD"]
        try:
            r = subprocess.run(args, capture_output=True, text=True, env=env, timeout=240)
        except subprocess.TimeoutExpired:
            raise Fail("The vSphere check took more than 4 minutes: try again, or check that vCenter answers.")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    out = r.stdout.strip()
    try:
        parsed = json.loads(out[out.find("["):] if out.find("[") >= 0 and (out.find("{") < 0 or out.find("[") < out.find("{")) else out[out.find("{"):])
    except ValueError:
        raise Fail(f"The vSphere check didn't answer in JSON: {(r.stderr or out).strip()[-300:]}")
    checks = parsed.get("checks") if isinstance(parsed, dict) else parsed
    if not isinstance(checks, list):
        raise Fail("The vSphere check answered without a list of checks.")
    skip = re.compile(r"^(privileges|admin-username|admin-password|state-dir|tools?(-.*)?|tool-.*|github)$")
    results = []
    for c in checks:
        cid, status = str(c.get("id", "")), str(c.get("status", ""))
        if skip.match(cid) or status not in ("ok", "warn", "fail"):
            continue
        text = f"{c.get('title') or cid}: {c.get('detail') or status}"
        if status != "ok" and c.get("fix"):
            text += f" ({c['fix']})"
        results.append({"level": status, "text": text, "id": cid})
    login = next((c for c in checks if c.get("id") == "login"), {})
    if typed and login.get("status") == "ok":
        upsert_env(CREDENTIALS_FILE, {VSPHERE_CHECK_USER_KEY: user, VSPHERE_CHECK_PASSWORD_KEY: password})
    elif not typed and login.get("status") == "fail":
        raise Fail(f"vCenter refused the saved check account {stored_user} (password changed?): enter the account again, "
                   "and it is saved again.")
    return {"ok": True, "cloud": "vsphere", "account": f"vCenter {env['VSPHERE_SERVER']} as {user}", "results": results, "sizes": {}}


def proxmox_check(cfg):
    """The Research Builder's Proxmox VE check: benchmarkle's scripts/proxmox/Test-Environment.ps1 -Json -Config in the
    runner image, with the environment's PROXMOX_* values and the appliance's read-only token. The setup token's
    privileges, the image admin and the runner's tools are the setup's business and left out."""
    s = settings()
    saved = proxmox_saved(s)
    creds = read_env(CREDENTIALS_FILE)
    token_id, secret = creds.get(PROXMOX_CHECK_TOKEN_ID_KEY, ""), creds.get(PROXMOX_CHECK_TOKEN_KEY, "")
    if not saved["endpoint"] or not secret:
        raise Fail("Set up Proxmox VE first (On-Prem Providers > Proxmox VE): the check uses the read-only token it makes.")
    values = missing_or_all(s).get("values") or {}
    env = {"PATH": "/usr/bin:/bin", "PROXMOX_API_TOKEN_ID": token_id, "PROXMOX_API_TOKEN": secret, "TF_STATE_DIR": TF_STATE_DIR,
           "IMAGE_ADMIN_USERNAME": read_env(APPLIANCE_LOGIN_FILE).get("APPLIANCE_LOGIN_USER", "")}
    for var, key in (("PROXMOX_ENDPOINT", "endpoint"), ("PROXMOX_NODE", "node"), ("PROXMOX_STORAGE", "storage"),
                     ("PROXMOX_ISO_STORAGE", "iso_storage"), ("PROXMOX_BRIDGE", "bridge"), ("PROXMOX_VLAN", "vlan")):
        env[var] = values.get(var) or saved[key]
    env["PROXMOX_INSECURE"] = values.get("PROXMOX_INSECURE") or ("true" if saved["insecure"] else "false")
    for var in ("PROXMOX_ISO_WS2022", "PROXMOX_ISO_WS2025", "PROXMOX_ISO_WIN11", "PROXMOX_VIRTIO_ISO"):
        env[var] = values.get(var, "")
    need_tools("docker")
    clone = fresh_clone(s, "proxmox")
    if not os.path.exists(os.path.join(clone, "scripts", "proxmox", "Test-Environment.ps1")):
        raise Fail(f"benchmarkle {s['BENCHMARKLE_REF']} has no scripts/proxmox/Test-Environment.ps1 yet.")
    import tempfile
    work = tempfile.mkdtemp(prefix="proxmox-check-", dir=STATE_DIR)
    try:
        with open(os.path.join(work, "research.json"), "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        os.chmod(work, 0o755)
        os.chmod(os.path.join(work, "research.json"), 0o644)
        args = ["docker", "run", "--rm", "--user", "1001", "-v", f"{clone}:/src:ro", "-v", f"{work}:/research:ro",
                "-v", f"{TF_STATE_DIR}:{TF_STATE_DIR}", "-w", "/src"]
        for name in env:
            if name != "PATH":
                args += ["-e", name]
        args += [RUNNER_IMAGE, "pwsh", "-NoProfile", "-NonInteractive", "-File", "scripts/proxmox/Test-Environment.ps1",
                 "-Json", "-Config", "/research/research.json", "-KnownSecret", "IMAGE_ADMIN_PASSWORD"]
        try:
            r = subprocess.run(args, capture_output=True, text=True, env=env, timeout=240)
        except subprocess.TimeoutExpired:
            raise Fail("The Proxmox VE check took more than 4 minutes: try again, or check that the nodes answer.")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    out = r.stdout.strip()
    try:
        checks = json.loads(out[out.find("["):])
    except ValueError:
        raise Fail(f"The Proxmox VE check didn't answer in JSON: {(r.stderr or out).strip()[-300:]}")
    skip = re.compile(r"^(privileges|admin-username|admin-password|state-dir|tools?(-.*)?|tool-.*|github)$")
    results = []
    for c in checks if isinstance(checks, list) else []:
        cid, status = str(c.get("id", "")), str(c.get("status", ""))
        if skip.match(cid) or status not in ("ok", "warn", "fail"):
            continue
        text = f"{c.get('title') or cid}: {c.get('detail') or status}"
        if status != "ok" and c.get("fix"):
            text += f" ({c['fix']})"
        results.append({"level": status, "text": text, "id": cid})
    return {"ok": True, "cloud": "proxmox", "account": f"Proxmox VE {env['PROXMOX_ENDPOINT']} as {token_id}", "results": results, "sizes": {}}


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
    if cloud == "nutanix":
        need_available(settings(), "nutanix")
        return nutanix_check(cfg, str(data.get("username") or "").strip(), str(data.get("password") or ""))
    if cloud == "vsphere":
        need_available(settings(), "vsphere")
        return vsphere_check(cfg, str(data.get("username") or "").strip(), str(data.get("password") or ""))
    if cloud == "proxmox":
        need_available(settings(), "proxmox")
        return proxmox_check(cfg)
    raise Fail(f"research.cloud '{cloud}' isn't a platform the appliance can check (azure, aws, gcp, nutanix, vsphere or proxmox).")


def cmd_submit_research(data):
    """Branch, commit and pull request for a research file from the builder; then validate it on the branch."""
    s = settings()
    token = need_token(s)
    repo, login = s["BENCHMARKLE_REPO"], s.get("GITHUB_LOGIN", "")
    cfg, mode = data.get("file"), str(data.get("mode", "new"))
    if not isinstance(cfg, dict) or mode not in ("new", "edit", "update"):
        raise Fail("Nothing to submit.")
    need_ready(s, token, cfg)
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
                check_run(s, token, slug, cloud_of(cfg), path, True, workflow_features(s, token, branch)["self_hosted"])
                run = dispatch_research(s, token, branch, slug, True, False, config=path)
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
    "setup-environment": cmd_setup_environment, "azure-login": cmd_azure_login, "azure-cancel": cmd_azure_cancel,
    "azure-subscriptions": cmd_azure_subscriptions, "azure-setup": cmd_azure_setup,
    "research-list": cmd_research_list, "run-research": cmd_run_research, "runs": cmd_runs,
    "run-progress": cmd_run_progress, "builder-context": cmd_builder_context, "research-file": cmd_research_file,
    "cloud-check": cmd_cloud_check, "azure-check": cmd_cloud_check, "submit-research": cmd_submit_research, "pr-status": cmd_pr_status, "claude-research": cmd_claude_research,
    "claude-progress": cmd_claude_progress, "check-research": cmd_check_research,
    "set-claude-token": cmd_set_claude_token, "clear-claude-token": cmd_clear_claude_token,
    "research-prs": cmd_research_prs,
    "aws-login": cmd_aws_login, "aws-login-code": cmd_aws_login_code, "aws-cancel": cmd_aws_cancel,
    "aws-regions": cmd_aws_regions, "aws-setup": cmd_aws_setup,
    "gcp-login": cmd_gcp_login, "gcp-login-code": cmd_gcp_login_code, "gcp-cancel": cmd_gcp_cancel,
    "cloud-signout": cmd_cloud_signout,
    "gcp-regions": cmd_gcp_regions, "gcp-billing": cmd_gcp_billing, "gcp-setup": cmd_gcp_setup,
    "nutanix-discover": cmd_nutanix_discover, "nutanix-setup": cmd_nutanix_setup, "nutanix-remove": cmd_nutanix_remove,
    "vsphere-discover": cmd_vsphere_discover, "vsphere-setup": cmd_vsphere_setup, "vsphere-remove": cmd_vsphere_remove,
    "proxmox-discover": cmd_proxmox_discover, "proxmox-setup": cmd_proxmox_setup, "proxmox-remove": cmd_proxmox_remove,
    "runner-setup": cmd_runner_setup, "runner-remove": cmd_runner_remove,
    "onprem-keep-shared": cmd_onprem_keep_shared,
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
