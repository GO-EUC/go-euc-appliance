#!/usr/bin/env bash

set -euo pipefail

LOG_FILE="/var/log/go-euc-appliance-update.log"
LOCK_FILE="/var/lock/go-euc-appliance-update.lock"
INSTALL_ROOT="/opt/influx-grafana"
STACK_DIR="${INSTALL_ROOT}/stack"
DASHBOARDS_DIR="${STACK_DIR}/grafana/dashboards"
# Fallback when no dashboard URL was baked in at build time: the bundled copy.
DASHBOARDS_URL_DEFAULT="file:///opt/go-euc-installer/Dashboards.zip"
REFRESH_TELEGRAF_SCRIPT="/usr/local/bin/go-euc-refresh-telegraf.sh"
CONTAINER_UPGRADE_SCRIPT="/usr/local/bin/go-euc-upgrade.sh"
TELEGRAF_PUBLISH_SCRIPT="/usr/local/bin/go-euc-publish-telegraf-config.sh"
LOCAL_ACCESS_SCRIPT="/usr/local/bin/go-euc-local-access.sh"
DASHBOARD_URL_CONFIG_FILE="/etc/go-euc/dashboard-url"
STACK_FILE="${STACK_DIR}/docker-compose.yml"
INSTALLER_SCRIPT="/opt/go-euc-installer/scripts/step1_install_base.sh"

if [[ "${EUID}" -ne 0 ]]; then
  echo "[full-update] Please run as root." >&2
  exit 1
fi

mkdir -p "$(dirname "${LOG_FILE}")" "$(dirname "${LOCK_FILE}")"
exec 9>"${LOCK_FILE}"
if ! flock -n 9; then
  echo "[full-update] Another update is already running." >&2
  exit 1
fi

exec > >(tee -a "${LOG_FILE}") 2>&1

ensure_reverse_proxy_stack() {
  local missing="false"

  if [[ ! -f "${STACK_FILE}" ]]; then
    missing="true"
  else
    if ! grep -Eq '^[[:space:]]+nginx:[[:space:]]*$' "${STACK_FILE}"; then
      missing="true"
    fi
    if ! grep -Eq '^[[:space:]]+goeucweb:[[:space:]]*$' "${STACK_FILE}"; then
      missing="true"
    fi
  fi

  if [[ "${missing}" != "true" ]]; then
    return 0
  fi

  echo "[full-update] Legacy compose detected (missing nginx/goeucweb). Running installer migration..."
  if [[ ! -x "${INSTALLER_SCRIPT}" ]]; then
    echo "[full-update] Installer script missing or not executable: ${INSTALLER_SCRIPT}" >&2
    exit 1
  fi

  "${INSTALLER_SCRIPT}"
}

echo "[full-update] ==================================================="
echo "[full-update] Start: $(date -u +"%Y-%m-%dT%H:%M:%SZ")"

echo "[full-update] Applying OS updates..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
# Testing tools (pwsh, az, gh): installs them if first boot couldn't; the upgrade below updates them.
if [[ -x /usr/local/bin/go-euc-install-test-tools.sh ]]; then
  /usr/local/bin/go-euc-install-test-tools.sh || echo "[full-update] WARN: Testing tools (pwsh, az, gh) could not be installed." >&2
fi
apt-get upgrade -y
apt-get autoremove -y

echo "[full-update] Ensuring stack includes nginx reverse proxy services..."
ensure_reverse_proxy_stack

echo "[full-update] Updating the containers (a restore point first; a container that doesn't come back is rolled back)..."
"${CONTAINER_UPGRADE_SCRIPT}" || echo "[full-update] WARN: the container update needs attention: see Maintenance > Containers."

dashboard_url="${DASHBOARDS_URL_DEFAULT}"
if [[ -f "${DASHBOARD_URL_CONFIG_FILE}" ]]; then
  configured_url="$(tr -d '\r\n' < "${DASHBOARD_URL_CONFIG_FILE}" || true)"
  if [[ -n "${configured_url}" ]]; then
    dashboard_url="${configured_url}"
  fi
fi

echo "[full-update] Refreshing dashboard bundle from: ${dashboard_url}"
tmp_zip="$(mktemp /tmp/go-euc-dashboards-XXXXXX.zip)"
curl -fsSL "${dashboard_url}" -o "${tmp_zip}"
mkdir -p "${DASHBOARDS_DIR}"
rm -rf "${DASHBOARDS_DIR}/"*
unzip -oq "${tmp_zip}" -d "${DASHBOARDS_DIR}"
# macOS leftovers in a zip made on a Mac (removed afterwards: unzip's -x warns when a bundle has none).
rm -rf "${DASHBOARDS_DIR}/__MACOSX"
find "${DASHBOARDS_DIR}" -name '._*' -delete
rm -f "${tmp_zip}"
# Grafana (uid 472) must be able to read every file, whatever permissions the zip recorded.
chmod -R a+rX "${DASHBOARDS_DIR}"

echo "[full-update] Normalizing datasource placeholders in dashboard JSON files..."
shopt -s globstar nullglob
for dashboard in "${DASHBOARDS_DIR}"/**/*.json; do
  sed -i \
    -e 's/"\${DS_GO}"/"DS_GO"/g' \
    -e 's/"{DS_GO}"/"DS_GO"/g' \
    -e 's/\${DS_GO}/DS_GO/g' \
    -e 's/{DS_GO}/DS_GO/g' \
    "${dashboard}" || true
done
shopt -u globstar nullglob

# Wrap bare Grafana v2 dashboard specs so file provisioning accepts them.
if [[ -x /usr/local/bin/go-euc-grafana-dashboards.py ]]; then
  /usr/local/bin/go-euc-grafana-dashboards.py "${DASHBOARDS_DIR}" || echo "[full-update] WARN: dashboard normalisation failed."
fi

# Data source query timeout (seconds): the OBUX score panels take over a minute for a 10-run
# test, past Grafana's default of 30 s. Added once to older appliances' provisioning file.
DATASOURCE_FILE="${STACK_DIR}/grafana/provisioning/datasources/influxdb.yml"
if [[ -f "${DATASOURCE_FILE}" ]] && ! grep -q '^      timeout:' "${DATASOURCE_FILE}"; then
  echo "[full-update] Setting the InfluxDB data source timeout to 180 s..."
  sed -i 's/^\(      defaultBucket: .*\)$/\1\n      timeout: 180/' "${DATASOURCE_FILE}" || true
fi

if [[ -f "${STACK_FILE}" ]]; then
  echo "[full-update] Restarting Grafana to reload dashboards..."
  docker compose -f "${STACK_FILE}" restart grafana || true
fi

echo "[full-update] Refreshing latest Telegraf package..."
"${REFRESH_TELEGRAF_SCRIPT}"

if [[ -x "${TELEGRAF_PUBLISH_SCRIPT}" ]]; then
  echo "[full-update] Re-publishing Telegraf configs..."
  "${TELEGRAF_PUBLISH_SCRIPT}" || echo "[full-update] WARN: Telegraf config publish failed."
fi

if [[ -x "${LOCAL_ACCESS_SCRIPT}" ]]; then
  echo "[full-update] Refreshing local-subnet access list for /config.txt..."
  "${LOCAL_ACCESS_SCRIPT}" || echo "[full-update] WARN: local access list refresh failed."
fi

echo "[full-update] Completed: $(date -u +"%Y-%m-%dT%H:%M:%SZ")"
echo "[full-update] ==================================================="
