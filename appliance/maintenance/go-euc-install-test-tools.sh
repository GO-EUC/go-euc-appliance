#!/usr/bin/env bash
# Installs the tools the landing page's Testing section uses to work with GO-EUC/benchmarkle:
# PowerShell 7 (Setup.ps1), the Azure CLI (az), the GitHub CLI (gh) and the Google Cloud CLI (gcloud), from the
# Microsoft, GitHub and Google apt repositories, the AWS CLI v2 (aws, AWS's official installer), and Claude Code
# (/opt/go-euc/claude) for the Research Builder's "Ask Claude". Idempotent: adds the repositories once
# and installs what is missing; "Run Full Appliance Update" re-runs it: its apt upgrade keeps the apt tools current,
# and the AWS CLI is downloaded and updated on every run (aws login needs 2.32 or newer).
#
# The image is built without network access, so this runs on the appliance: during first boot
# (scripts/step1_install_base.sh) and on every full update. A failure doesn't stop the rest of the
# setup: an action on the landing page that needs a missing tool installs it then (--only), and the next full update
# tries again.

set -uo pipefail  # no -e: one tool or repository that fails must not stop the others

if [[ "${EUID}" -ne 0 ]]; then
  exec sudo "$0" "$@"
fi

# --only <tool>...: only these tools (pwsh az gh gcloud aws claude), and only when missing. The landing page runs this
# when an action needs a tool the appliance doesn't have (go-euc-benchmarkle.py need_tools); the exit code says
# whether they are all there afterwards. Without it: everything, and the AWS CLI and Claude Code are updated too.
ONLY=()
if [[ "${1:-}" == "--only" ]]; then
  shift
  ONLY=("$@")
fi
want() {
  [[ "${#ONLY[@]}" -eq 0 ]] && return 0
  local t
  for t in "${ONLY[@]}"; do [[ "${t}" == "$1" ]] && return 0; done
  return 1
}
have() {
  case "$1" in
    aws) [[ -x /usr/local/bin/aws ]] || command -v aws >/dev/null 2>&1 ;;
    claude) [[ -x /opt/go-euc/claude/bin/claude ]] ;;
    *) command -v "$1" >/dev/null 2>&1 ;;
  esac
}
need() { want "$1" && ! have "$1"; }
warn() { echo "[test-tools] WARN: $*"; }

KEYRINGS=/etc/apt/keyrings
MS_KEY="${KEYRINGS}/microsoft.gpg"
GH_KEY="${KEYRINGS}/githubcli-archive-keyring.gpg"
GCLOUD_KEY=/usr/share/keyrings/cloud.google.gpg
export DEBIAN_FRONTEND=noninteractive

# shellcheck source=/dev/null
. /etc/os-release
codename="${VERSION_CODENAME:-noble}"
version="${VERSION_ID:-24.04}"
arch="$(dpkg --print-architecture)"

install -m 0755 -d "${KEYRINGS}"

# A signing key in binary form. --batch --yes: gpg never asks (a leftover .tmp made it ask for a terminal, which
# stopped the whole script on some appliances).
dearmor_key() {
  local url="$1" dest="$2"
  [[ -s "${dest}" ]] && return 0
  rm -f "${dest}.tmp"
  if curl -fsSL --retry 3 "${url}" | gpg --batch --yes --dearmor -o "${dest}.tmp" && mv -f "${dest}.tmp" "${dest}"; then
    chmod a+r "${dest}"
  else
    rm -f "${dest}.tmp"
    warn "could not download the signing key ${url}"
    return 1
  fi
}
add_list() {  # name, line: an apt source, written once
  [[ -f "/etc/apt/sources.list.d/$1" ]] || echo "$2" > "/etc/apt/sources.list.d/$1"
}

if need pwsh || need az; then
  dearmor_key https://packages.microsoft.com/keys/microsoft.asc "${MS_KEY}" && {
    add_list microsoft-prod.list "deb [arch=${arch} signed-by=${MS_KEY}] https://packages.microsoft.com/ubuntu/${version}/prod ${codename} main"
    add_list azure-cli.list "deb [arch=${arch} signed-by=${MS_KEY}] https://packages.microsoft.com/repos/azure-cli/ ${codename} main"
  }
fi
if need gh; then
  rm -f "${GH_KEY}.tmp"
  if [[ -s "${GH_KEY}" ]] || { curl -fsSL --retry 3 -o "${GH_KEY}.tmp" https://cli.github.com/packages/githubcli-archive-keyring.gpg \
       && mv -f "${GH_KEY}.tmp" "${GH_KEY}" && chmod a+r "${GH_KEY}"; }; then
    add_list github-cli.list "deb [arch=${arch} signed-by=${GH_KEY}] https://cli.github.com/packages stable main"
  else
    rm -f "${GH_KEY}.tmp"
    warn "could not download GitHub's signing key"
  fi
fi
if need gcloud; then
  dearmor_key https://packages.cloud.google.com/apt/doc/apt-key.gpg "${GCLOUD_KEY}" \
    && add_list google-cloud-sdk.list "deb [signed-by=${GCLOUD_KEY}] https://packages.cloud.google.com/apt cloud-sdk main"
fi

packages=()
need pwsh && packages+=(powershell)
need az && packages+=(azure-cli)
need gh && packages+=(gh)
need gcloud && packages+=(google-cloud-cli)
{ want aws && ! command -v unzip >/dev/null 2>&1; } && packages+=(unzip)
if [[ "${#packages[@]}" -gt 0 ]]; then
  # A repository that can't be reached makes apt-get update fail, but the others are still read.
  apt-get update -y -o Dpkg::Use-Pty=0 >/dev/null || warn "apt-get update reported errors (one repository unreachable?)"
  if ! apt-get install -y -o Dpkg::Use-Pty=0 --no-install-recommends "${packages[@]}"; then
    for pkg in "${packages[@]}"; do  # one at a time, so one that fails doesn't keep the others out
      apt-get install -y -o Dpkg::Use-Pty=0 --no-install-recommends "${pkg}" || warn "could not install ${pkg}"
    done
  fi
fi

# AWS CLI v2 (not in Ubuntu's or Microsoft's repositories): AWS's installer zip for this architecture, installed or
# updated in place (/usr/local/aws-cli, /usr/local/bin/aws). A full run fetches the current release every time.
case "$(uname -m)" in
  x86_64) aws_zip=awscli-exe-linux-x86_64.zip ;;
  aarch64) aws_zip=awscli-exe-linux-aarch64.zip ;;
  *) aws_zip="" ;;
esac
if { [[ "${#ONLY[@]}" -eq 0 ]] || need aws; } && [[ -n "${aws_zip}" ]]; then
  aws_tmp="$(mktemp -d)"
  if curl -fsSL --retry 3 -o "${aws_tmp}/awscliv2.zip" "https://awscli.amazonaws.com/${aws_zip}" \
      && unzip -q "${aws_tmp}/awscliv2.zip" -d "${aws_tmp}" \
      && "${aws_tmp}/aws/install" --update --bin-dir /usr/local/bin --install-dir /usr/local/aws-cli >/dev/null; then
    :
  else
    warn "could not install or update the AWS CLI (Cloud Providers > AWS is unavailable until it is)"
  fi
  rm -rf "${aws_tmp}"
elif want aws && [[ -z "${aws_zip}" ]]; then
  warn "no AWS CLI build for $(uname -m)"
fi

if [[ "${#ONLY[@]}" -eq 0 ]]; then
  # Earlier releases kept the Anthropic Python SDK in its own environment for Ask Claude with an API key: Claude Code
  # on the member's Claude seat replaced it.
  rm -rf /opt/go-euc/python
fi

# Claude Code for the Research Builder's agent (go-euc-claude-agent.py), with Anthropic's own installer (it checks the
# download's checksum), unmodified. Installed into a throwaway HOME, then the one binary is kept in /opt/go-euc/claude/bin,
# which the agent's containers mount read-only. A full run brings the newest release; nothing updates it in between.
CLAUDE_DIR=/opt/go-euc/claude
if [[ "${#ONLY[@]}" -eq 0 ]] || need claude; then
  claude_home="$(mktemp -d)"
  if curl -fsSL --retry 3 https://claude.ai/install.sh -o "${claude_home}/install.sh" \
     && HOME="${claude_home}" CLAUDE_INSTALL_ALLOW_SUDO=1 DISABLE_AUTOUPDATER=1 bash "${claude_home}/install.sh" latest >/dev/null 2>&1 \
     && claude_bin="$(readlink -f "${claude_home}/.local/bin/claude")" && [[ -x "${claude_bin}" ]]; then
    install -d -m 0755 "${CLAUDE_DIR}/bin"
    install -m 0755 "${claude_bin}" "${CLAUDE_DIR}/bin/claude.new"
    mv -f "${CLAUDE_DIR}/bin/claude.new" "${CLAUDE_DIR}/bin/claude"
  else
    warn "could not install or update Claude Code (Ask Claude is unavailable until it is)"
  fi
  rm -rf "${claude_home}"
fi

# az: no interactive login experience or telemetry prompts on a server.
AZURE_CONFIG_DIR=/var/lib/go-euc/azure
install -d -m 0700 "${AZURE_CONFIG_DIR}"
AZURE_CONFIG_DIR="${AZURE_CONFIG_DIR}" az config set core.login_experience_v2=off core.collect_telemetry=false core.only_show_errors=true >/dev/null 2>&1 || true
# aws: its config, credentials and sign-in cache stay root-only here (go-euc-benchmarkle.py points the CLI at it).
install -d -m 0700 /var/lib/go-euc/aws
# gcloud: the same for its configuration and sign-in (CLOUDSDK_CONFIG); no usage reporting or update checks.
GCLOUD_CONFIG=/var/lib/go-euc/gcloud
install -d -m 0700 "${GCLOUD_CONFIG}"
CLOUDSDK_CONFIG="${GCLOUD_CONFIG}" gcloud config set core/disable_usage_reporting true >/dev/null 2>&1 || true
CLOUDSDK_CONFIG="${GCLOUD_CONFIG}" gcloud config set component_manager/disable_update_check true >/dev/null 2>&1 || true

printf '[test-tools] pwsh %s, az %s, aws %s, gcloud %s, gh %s, Claude Code %s\n' \
  "$(pwsh -NoProfile -Command '$PSVersionTable.PSVersion.ToString()' 2>/dev/null || echo missing)" \
  "$(az version --query '"azure-cli"' -o tsv 2>/dev/null || echo missing)" \
  "$(aws --version 2>/dev/null | awk '{sub("aws-cli/", "", $1); print $1}' || echo missing)" \
  "$(CLOUDSDK_CONFIG="${GCLOUD_CONFIG}" gcloud version --format='value("Google Cloud SDK")' 2>/dev/null || echo missing)" \
  "$(gh --version 2>/dev/null | awk 'NR==1 {print $3}' || echo missing)" \
  "$(HOME=/tmp DISABLE_AUTOUPDATER=1 "${CLAUDE_DIR}/bin/claude" --version 2>/dev/null | awk '{print $1}' || echo missing)"

if [[ "${#ONLY[@]}" -gt 0 ]]; then
  missing=()
  for tool in "${ONLY[@]}"; do have "${tool}" || missing+=("${tool}"); done
  if [[ "${#missing[@]}" -gt 0 ]]; then
    echo "[test-tools] still missing: ${missing[*]}"
    exit 1
  fi
fi
exit 0
