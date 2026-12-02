#!/usr/bin/env bash
# Installs the tools the landing page's Testing section uses to work with GO-EUC/benchmarkle:
# PowerShell 7 (Setup.ps1), the Azure CLI (az), the GitHub CLI (gh) and the Google Cloud CLI (gcloud), from the
# Microsoft, GitHub and Google apt repositories, the AWS CLI v2 (aws, AWS's official installer), and the Anthropic Python SDK in its own
# environment (/opt/go-euc/python) for the Research Builder's "Ask Claude". Idempotent: adds the repositories once
# and installs what is missing; "Run Full Appliance Update" re-runs it: its apt upgrade keeps the apt tools current,
# and the AWS CLI is downloaded and updated on every run (aws login needs 2.32 or newer).
#
# The image is built without network access, so this runs on the appliance: during first boot
# (scripts/step1_install_base.sh) and on every full update. A failure doesn't stop the rest of the
# setup: the Testing section reports the missing tools, and the next full update tries again.

set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  exec sudo "$0" "$@"
fi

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

if [[ ! -s "${MS_KEY}" ]]; then
  curl -fsSL --retry 3 https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor -o "${MS_KEY}.tmp"
  mv -f "${MS_KEY}.tmp" "${MS_KEY}"; chmod a+r "${MS_KEY}"
fi
if [[ ! -f /etc/apt/sources.list.d/microsoft-prod.list ]]; then
  echo "deb [arch=${arch} signed-by=${MS_KEY}] https://packages.microsoft.com/ubuntu/${version}/prod ${codename} main" \
    > /etc/apt/sources.list.d/microsoft-prod.list
fi
if [[ ! -f /etc/apt/sources.list.d/azure-cli.list ]]; then
  echo "deb [arch=${arch} signed-by=${MS_KEY}] https://packages.microsoft.com/repos/azure-cli/ ${codename} main" \
    > /etc/apt/sources.list.d/azure-cli.list
fi

if [[ ! -s "${GH_KEY}" ]]; then
  curl -fsSL --retry 3 -o "${GH_KEY}.tmp" https://cli.github.com/packages/githubcli-archive-keyring.gpg
  mv -f "${GH_KEY}.tmp" "${GH_KEY}"; chmod a+r "${GH_KEY}"
fi
if [[ ! -f /etc/apt/sources.list.d/github-cli.list ]]; then
  echo "deb [arch=${arch} signed-by=${GH_KEY}] https://cli.github.com/packages stable main" \
    > /etc/apt/sources.list.d/github-cli.list
fi

if [[ ! -s "${GCLOUD_KEY}" ]]; then
  curl -fsSL --retry 3 https://packages.cloud.google.com/apt/doc/apt-key.gpg | gpg --dearmor -o "${GCLOUD_KEY}.tmp"
  mv -f "${GCLOUD_KEY}.tmp" "${GCLOUD_KEY}"; chmod a+r "${GCLOUD_KEY}"
fi
if [[ ! -f /etc/apt/sources.list.d/google-cloud-sdk.list ]]; then
  echo "deb [signed-by=${GCLOUD_KEY}] https://packages.cloud.google.com/apt cloud-sdk main" \
    > /etc/apt/sources.list.d/google-cloud-sdk.list
fi

missing=()
python3 -c 'import ensurepip' >/dev/null 2>&1 || missing+=(python3-venv)
command -v pwsh >/dev/null 2>&1 || missing+=(powershell)
command -v az >/dev/null 2>&1 || missing+=(azure-cli)
command -v gh >/dev/null 2>&1 || missing+=(gh)
command -v unzip >/dev/null 2>&1 || missing+=(unzip)
command -v gcloud >/dev/null 2>&1 || missing+=(google-cloud-cli)

if [[ "${#missing[@]}" -gt 0 ]]; then
  apt-get update -y -o Dpkg::Use-Pty=0 >/dev/null
  apt-get install -y -o Dpkg::Use-Pty=0 --no-install-recommends "${missing[@]}"
fi

# AWS CLI v2 (not in Ubuntu's or Microsoft's repositories): AWS's installer zip for this architecture, installed or
# updated in place (/usr/local/aws-cli, /usr/local/bin/aws). Every run fetches the current release.
case "$(uname -m)" in
  x86_64) aws_zip=awscli-exe-linux-x86_64.zip ;;
  aarch64) aws_zip=awscli-exe-linux-aarch64.zip ;;
  *) aws_zip="" ;;
esac
if [[ -n "${aws_zip}" ]]; then
  aws_tmp="$(mktemp -d)"
  if curl -fsSL --retry 3 -o "${aws_tmp}/awscliv2.zip" "https://awscli.amazonaws.com/${aws_zip}" \
      && unzip -q "${aws_tmp}/awscliv2.zip" -d "${aws_tmp}" \
      && "${aws_tmp}/aws/install" --update --bin-dir /usr/local/bin --install-dir /usr/local/aws-cli >/dev/null; then
    :
  else
    echo "[test-tools] WARN: could not install or update the AWS CLI (Cloud Providers > AWS is unavailable until the next full update)"
  fi
  rm -rf "${aws_tmp}"
else
  echo "[test-tools] WARN: no AWS CLI build for $(uname -m)"
fi

# Anthropic SDK for the Research Builder, in its own environment (the system Python stays untouched).
# Each run upgrades it within major version 1.
PYENV=/opt/go-euc/python
if [[ ! -x "${PYENV}/bin/python3" ]]; then
  mkdir -p "$(dirname "${PYENV}")"
  python3 -m venv "${PYENV}"
fi
"${PYENV}/bin/pip" install --quiet --disable-pip-version-check --upgrade 'anthropic>=1,<2' \
  || echo "[test-tools] WARN: could not install the Anthropic SDK (the Research Builder's Ask Claude is unavailable)"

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

printf '[test-tools] pwsh %s, az %s, aws %s, gcloud %s, gh %s, anthropic SDK %s\n' \
  "$(pwsh -NoProfile -Command '$PSVersionTable.PSVersion.ToString()' 2>/dev/null || echo missing)" \
  "$(az version --query '"azure-cli"' -o tsv 2>/dev/null || echo missing)" \
  "$(aws --version 2>/dev/null | awk '{sub("aws-cli/", "", $1); print $1}' || echo missing)" \
  "$(CLOUDSDK_CONFIG="${GCLOUD_CONFIG}" gcloud version --format='value("Google Cloud SDK")' 2>/dev/null || echo missing)" \
  "$(gh --version 2>/dev/null | awk 'NR==1 {print $3}' || echo missing)" \
  "$("${PYENV}/bin/python3" -c 'import anthropic; print(anthropic.__version__)' 2>/dev/null || echo missing)"
